"""AI勤怠分析：一覧（A10）・社員別詳細（A11）・履歴（A12）・機能設定（A13）。"""

from urllib.parse import urlencode

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from analysis import gemini, runs
from analysis.aggregate import analyze, collect
from analysis.forms import ReferenceForm, read_period
from analysis.models import AiQuotaSlot, AnalysisReference, AnalysisRun
from analysis.presentation import context
from analysis.references import build_metrics, save_references
from attendance.reporting import format_duration
from qrclock.services import is_operator
from config.db_errors import SAVE_FAILURE_ERRORS, UNCONFIRMED_SAVE_MESSAGE, log_save_failure

from .access import business_admin_required
from .operations import OperationForm, require_operator

Employee = get_user_model()
STATES = {"provisional": "暫定", "finalized": "確定版", "none": "記録なし"}


def environment():
    """画面の見出しに出す環境の表示。"""
    verification = runs.configuration().verification
    if verification:
        label = "検証環境・架空データ"
    else:
        label = "本番環境" if settings.AI_PRODUCTION else "Gemini 無効"
    return {"verification": verification, "label": label}


def _employees():
    return Employee.objects.select_related("employment_info").filter(is_staff=False, is_superuser=False)


# ----------------------------------------
# A10 一覧
# ----------------------------------------


@never_cache
@business_admin_required
@require_GET
def analysis_list(request):
    form, start, end = read_period(request.GET)
    filters = {name: request.GET.get(name, "").strip()[:100] for name in ("q", "department", "active", "state")}
    employees = list(_employees().order_by("employee_number"))
    departments = sorted({str(item.department) for item in employees if item.department})

    query = filters["q"].replace(" ", "").replace("　", "").casefold()
    employees = [
        item for item in employees
        if (not query or query in f"{item.employee_number} {item.last_name}{item.first_name}".casefold())
        and (not filters["department"] or str(item.department) == filters["department"])
        and (filters["active"] not in {"active", "inactive"}
             or item.is_active == (filters["active"] == "active"))
    ]
    collected = collect(employees, start, end)
    rows = []
    for employee in employees:
        months = collected[employee.pk]
        if not any(month.has_record for month in months):
            state = "none"
        else:
            state = "finalized" if all(month.finalized for month in months) else "provisional"
        if filters["state"] in STATES and filters["state"] != state:
            continue
        rows.append({
            "employee": employee, "state": state, "state_label": STATES[state],
            "record_days": sum(month.record_days for month in months),
            "work": format_duration(sum(month.work_seconds for month in months)),
            "incomplete": sum(month.incomplete_count for month in months),
        })
    page = Paginator(rows, 25).get_page(request.GET.get("page"))
    conditions = {key: value for key, value in filters.items() if value}
    period = _period_query(form, start, end)
    request.session["a10_return_query"] = urlencode({**conditions, **period, "page": page.number})
    return render(request, "management/analysis_list.html", {
        "form": form, "start": start, "end": end, "filters": filters, "departments": departments,
        "states": STATES, "page_obj": page, "environment": environment(),
        "page_query": urlencode({**conditions, **period}), "period_query": urlencode(period),
    }, status=400 if form.errors else 200)


def _period_query(form, start, end):
    """詳細やページ切替に引き継ぐ期間。入力に誤りがある場合は、表示中の既定の期間を使う。"""
    if form.is_bound and form.is_valid():
        key = form.cleaned_data["period"]
        if key == "custom":
            return {"period": key, "start": start.isoformat(), "end": end.isoformat()}
        return {"period": key}
    return {"period": "last_month"}


# ----------------------------------------
# A11 社員別詳細
# ----------------------------------------


def _run_context(request, analysis):
    """検証環境の AI 要約欄。権限のない管理者には生成結果を返さない。"""
    if not runs.configuration().verification:
        return None
    allowed = runs.can_request(request.user)
    run = runs.latest_run(analysis) if allowed else None
    older = run is None and allowed and AnalysisRun.objects.filter(
        employee=analysis.employee, period_start=analysis.start, period_end=analysis.end,
        status=AnalysisRun.Status.SUCCEEDED,
    ).exists()
    data = {
        "run": run, "older": older, "result": [],
        "refusal": runs.refusal_reason(request.user, analysis.employee, check_quota=run is None),
    }
    if run and run.status == AnalysisRun.Status.SUCCEEDED:
        data["result"] = [(label, run.result.get(name, "")) for name, label in gemini.FIELDS.items()]
    elif run and run.status != AnalysisRun.Status.RUNNING:
        data["error"] = runs.error_message(run)
    return data


@never_cache
@business_admin_required
@require_GET
def analysis_detail(request, employee_id):
    employee = get_object_or_404(_employees(), pk=employee_id)
    form, start, end = read_period(request.GET)
    analysis = analyze(employee, start, end)
    return render(request, "management/analysis_detail.html", {
        "form": form, "start": start, "end": end, "employee": employee,
        "environment": environment(), "period_query": urlencode(_period_query(form, start, end)),
        "metrics": build_metrics(analysis), "ai": _run_context(request, analysis),
        **context(analysis),
    }, status=400 if form.errors else 200)


@never_cache
@business_admin_required
@require_POST
def analysis_run(request, employee_id):
    """「AIで分析」。条件はサーバーで確認し、満たさない場合は外部へ送信しない。"""
    if not runs.configuration().verification:
        raise PermissionDenied("本番では Gemini を利用できません。")
    employee = get_object_or_404(_employees(), pk=employee_id)
    form, start, end = read_period(request.POST)
    if not form.is_valid():
        messages.error(request, "対象期間を確認してください。")
        return redirect("management:analysis_detail", employee_id=employee.pk)
    try:
        run = runs.execute(
            user=request.user, analysis=analyze(employee, start, end),
            refresh=lambda: analyze(Employee.objects.get(pk=employee.pk), start, end),
        )
    except runs.AnalysisRefused as exc:
        messages.error(request, str(exc))
    except SAVE_FAILURE_ERRORS:
        log_save_failure("ai_analysis", actor_id=request.user.pk, employee_id=employee.pk)
        messages.error(request, "分析の結果を保存できませんでした。画面を開き直して確認してください。")
    else:
        if run.status == AnalysisRun.Status.SUCCEEDED:
            messages.success(request, "Gemini による AI 要約を表示しています。")
    query = urlencode(_period_query(form, start, end))
    return redirect(f"{reverse('management:analysis_detail', args=[employee.pk])}?{query}#ai-summary")


@never_cache
@business_admin_required
@require_http_methods(["GET", "POST"])
def analysis_reference(request, employee_id):
    """分析用参照情報の登録・見直し。勤怠記録・月次確定・CSV には影響しない。"""
    employee = get_object_or_404(_employees(), pk=employee_id)
    period_form, start, end = read_period(request.GET)
    form = ReferenceForm(
        request.POST or None, employee=employee,
        initial={"start": start.isoformat(), "end": end.isoformat()},
    )
    if request.method == "POST" and form.is_valid():
        try:
            count = save_references(employee=employee, actor=request.user, data=form.cleaned_data)
        except SAVE_FAILURE_ERRORS:
            log_save_failure("analysis_reference", actor_id=request.user.pk, employee_id=employee.pk)
            form.add_error(None, UNCONFIRMED_SAVE_MESSAGE)
        else:
            messages.success(request, f"分析用参照情報を{count}日分登録しました。")
            return redirect(request.get_full_path())
    return render(request, "management/analysis_reference.html", {
        "form": form, "employee": employee, "start": start, "end": end,
        "period_query": urlencode(_period_query(period_form, start, end)),
        "references": AnalysisReference.objects.select_related("confirmed_by").filter(
            employee=employee, work_date__range=(start, end),
        ),
    })


# ----------------------------------------
# A12 履歴
# ----------------------------------------


@never_cache
@business_admin_required
@require_GET
def analysis_history(request):
    data = {"environment": environment(), "allowed": runs.can_request(request.user)}
    if data["environment"]["verification"] and data["allowed"]:
        runs.expire_runs()
        filters = {name: request.GET.get(name, "").strip()[:100] for name in ("q", "start", "end", "status")}
        items = AnalysisRun.objects.select_related("employee", "requested_by")
        if filters["q"]:
            items = items.filter(employee__employee_number__icontains=filters["q"]) | items.filter(
                employee__last_name__icontains=filters["q"],
            ) | items.filter(employee__first_name__icontains=filters["q"])
        period = HistoryPeriodForm(request.GET)
        if period.is_valid():
            if period.cleaned_data["start"]:
                items = items.filter(period_end__gte=period.cleaned_data["start"])
            if period.cleaned_data["end"]:
                items = items.filter(period_start__lte=period.cleaned_data["end"])
        if filters["status"] in AnalysisRun.Status.values:
            items = items.filter(status=filters["status"])
        page = Paginator(items, 25).get_page(request.GET.get("page"))
        for run in page:
            # 現在の集計と条件が違う結果は、過去の結果と明示する。
            current = runs.run_key(analyze(run.employee, run.period_start, run.period_end), run.model)
            run.is_current = current == run.fingerprint
            run.detail_query = urlencode({
                "period": "custom", "start": run.period_start.isoformat(), "end": run.period_end.isoformat(),
            })
        data.update(
            filters=filters, page_obj=page, statuses=AnalysisRun.Status.choices, period_errors=period.errors,
            page_query=urlencode({key: value for key, value in filters.items() if value}),
        )
    return render(request, "management/analysis_history.html", data)


class HistoryPeriodForm(forms.Form):
    start = forms.DateField(required=False)
    end = forms.DateField(required=False)


# ----------------------------------------
# A13 設定
# ----------------------------------------


class SettingForm(OperationForm):
    field_order = ["enabled", "model", "daily_limit", "reason", "current_password"]

    enabled = forms.BooleanField(label="AI分析を有効にする", required=False)
    model = forms.ChoiceField(label="モデル")
    daily_limit = forms.IntegerField(label="日次上限（回）", min_value=1)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["model"].choices = [(name, name) for name in settings.GEMINI_MODEL_ALLOWLIST]

    def clean_daily_limit(self):
        value = self.cleaned_data["daily_limit"]
        if value > settings.AI_DAILY_LIMIT:
            raise forms.ValidationError(f"サーバー設定の上限（{settings.AI_DAILY_LIMIT}回）以下にしてください。")
        return value


@never_cache
@business_admin_required
@require_GET
def ai_settings(request):
    config = runs.configuration()
    sent, held = runs.quota_used()
    latest = AiQuotaSlot.objects.exclude(state=AiQuotaSlot.State.RESERVED).first()
    refusal = runs.refusal_reason(request.user)
    return render(request, "management/ai_settings.html", {
        "environment": environment(), "config": config, "sent": sent, "held": held,
        "latest": latest, "refusal": refusal,
        "latest_error": runs.ERROR_MESSAGES.get(latest.error, runs.DEFAULT_ERROR)
        if latest and latest.error else "",
        "can_operate": config.verification and is_operator(request.user),
        "sdk_installed": gemini.is_installed(),
    })


@sensitive_post_parameters("current_password")
@never_cache
@business_admin_required
@require_http_methods(["GET", "POST"])
def ai_setting_action(request, action):
    """設定の変更（edit）と接続テスト（test）。運用権限と再認証が必要。"""
    config = runs.configuration()
    if not config.verification:
        raise PermissionDenied("本番では Gemini の設定変更と接続テストを利用できません。")
    require_operator(request.user)
    testing = action == "test"
    if testing:
        form = OperationForm(request.POST or None, request=request)
    else:
        form = SettingForm(request.POST or None, request=request, initial={
            "enabled": config.enabled, "model": config.model,
            "daily_limit": min(config.limit or settings.AI_DAILY_LIMIT, settings.AI_DAILY_LIMIT),
        })
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            if testing:
                error = runs.run_connection_test(user=request.user, reason=data["reason"])
                if error:
                    messages.error(request, runs.ERROR_MESSAGES.get(error, "接続テストに失敗しました。"))
                else:
                    messages.success(request, "接続テストに成功しました。")
            else:
                runs.save_setting(
                    user=request.user, reason=data["reason"], enabled=data["enabled"],
                    model=data["model"], daily_limit=data["daily_limit"],
                )
                messages.success(request, "AI機能の設定を変更しました。")
            return redirect("management:ai_settings")
        except runs.AnalysisRefused as exc:
            form.add_error(None, str(exc))
    return render(request, "management/ai_setting_form.html", {
        "form": form, "title": "接続テスト" if testing else "AI機能設定の変更",
        "submit_label": "接続テストを実行する" if testing else "変更する", "testing": testing,
    })
