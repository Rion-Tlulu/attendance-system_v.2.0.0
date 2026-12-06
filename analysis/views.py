"""E04 自分の勤怠分析・A10 分析一覧・A11 分析詳細・A12 AI 分析履歴・A13 AI 機能設定（23章）。

E04 は attendance 名前空間、A10〜A13 は management 名前空間の URL に登録する
（画面上部の表示・左メニューを社員画面／管理者画面で切り替えるため）。
"""

from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from auditlog.models import AuditLog
from management.access import business_admin_required
from qrcards import clocking
from qrcards.devices import is_operations_staff

from . import ai, periods
from .forms import AnalysisReferenceForm
from .metrics import build_analysis, format_value
from .models import AiSettings, AnalysisReference, AnalysisRun

Employee = get_user_model()


def _analysis_context(request, employee, audience, *, include_references=False):
    period, period_error = periods.from_request(request.GET)
    analysis = build_analysis(employee, period, audience=audience, include_references=include_references)
    allowed, ai_reason = ai.can_generate(request.user, employee, audience)
    config = ai.effective_config()
    run = ai.latest_run(employee, analysis, audience) if config["enabled"] else None
    return {
        "employee": employee,
        "analysis": analysis,
        "period": period,
        "period_error": period_error,
        "period_choices": periods.PERIOD_CHOICES,
        "period_query": urlencode(period.query()),
        "chart": analysis.chart("analysis-chart") if analysis.has_records else None,
        "analysis_work_total": format_value(analysis.work_seconds, "seconds"),
        "ai_config": config,
        "ai_allowed": allowed,
        "ai_reason": ai_reason,
        "ai_run": run,
        "ai_stale": bool(config["enabled"] and ai.stale_result_exists(employee, analysis, audience)),
        "ai_fields": ai.RESULT_FIELDS,
        "verification": not ai.is_production(),
        "data_mode": settings.AI_DATA_MODE,
    }


def _generate(request, employee, audience, redirect_url):
    period, error = periods.from_request(request.POST)
    if error:
        messages.error(request, error)
        return redirect(redirect_url)
    analysis = build_analysis(employee, period, audience=audience)
    try:
        run = ai.generate(request.user, employee, analysis, audience)
    except ai.AiUnavailable as exc:
        messages.error(request, str(exc))
    else:
        if run.status == AnalysisRun.Status.SUCCEEDED:
            messages.success(request, "AI 要約を表示しました。")
        elif run.status == AnalysisRun.Status.PENDING:
            messages.info(request, "同じ内容の AI 分析を処理中です。しばらくしてから画面を更新してください。")
        else:
            messages.error(
                request,
                f"AI 要約を生成できませんでした（{run.get_status_display()}）。集計と定型要約は引き続き確認できます。",
            )
    return redirect(f"{redirect_url}?{urlencode(period.query())}#ai-summary")


# ---------------------------------------------------------------------------
# E04 自分の勤怠分析
# ---------------------------------------------------------------------------


@never_cache
@login_required
@require_GET
def my_analysis(request):
    """ログイン中の社員本人だけを対象にする（URL で他の社員を指定できない）。"""
    context = _analysis_context(request, request.user, AnalysisRun.Audience.EMPLOYEE)
    return render(request, "analysis/employee_analysis.html", context)


@never_cache
@login_required
@require_POST
def my_analysis_generate(request):
    return _generate(request, request.user, AnalysisRun.Audience.EMPLOYEE, reverse("attendance:analysis"))


# ---------------------------------------------------------------------------
# A10 分析一覧
# ---------------------------------------------------------------------------

LIST_STATUS = {"all": "すべて", "active": "利用中", "inactive": "停止中"}
GENERATION_STATUS = {"all": "すべて", "generated": "AI 要約あり", "none": "AI 要約なし"}


@never_cache
@business_admin_required
@require_GET
def analysis_list(request):
    period, period_error = periods.from_request(request.GET)
    keyword = request.GET.get("q", "").strip()[:100]
    department = request.GET.get("department", "").strip()[:100]
    status = request.GET.get("status", "all")
    status = status if status in LIST_STATUS else "all"
    generation = request.GET.get("generation", "all")
    generation = generation if generation in GENERATION_STATUS else "all"

    employees = Employee.objects.filter(is_staff=False, is_superuser=False).select_related("employment_info")
    if keyword:
        employees = employees.filter(
            Q(employee_number__icontains=keyword) | Q(last_name__icontains=keyword)
            | Q(first_name__icontains=keyword)
        )
    if department:
        employees = employees.filter(employment_info__department=department)
    if status == "active":
        employees = employees.filter(is_active=True)
    elif status == "inactive":
        employees = employees.filter(is_active=False)
    generated_ids = set(
        AnalysisRun.objects.filter(
            period_start=period.start, period_end=period.end, status=AnalysisRun.Status.SUCCEEDED,
            result_deleted_at__isnull=True,
        ).values_list("employee_id", flat=True)
    )
    if generation == "generated":
        employees = employees.filter(pk__in=generated_ids)
    elif generation == "none":
        employees = employees.exclude(pk__in=generated_ids)

    page = Paginator(employees.order_by("employee_number", "pk"), 10).get_page(request.GET.get("page"))
    rows = []
    for employee in page.object_list:
        analysis = build_analysis(employee, period, audience=AnalysisRun.Audience.ADMIN)
        rows.append({
            "employee": employee,
            "analysis": analysis,
            "work": format_value(analysis.work_seconds, "seconds"),
            "generated": employee.pk in generated_ids,
            "url": reverse("management:analysis_detail", args=[employee.pk]) + "?" + urlencode(period.query()),
        })
    departments = sorted(
        {name for name in Employee.objects.filter(is_staff=False, is_superuser=False)
         .values_list("employment_info__department", flat=True) if name}
    )
    query = {key: value for key, value in {
        **period.query(), "q": keyword, "department": department, "status": status, "generation": generation,
    }.items() if value}
    request.session["a10_return_query"] = urlencode({**query, "page": page.number})
    return render(request, "analysis/analysis_list.html", {
        "rows": rows,
        "page": page,
        "period": period,
        "period_error": period_error,
        "period_choices": periods.PERIOD_CHOICES,
        "keyword": keyword,
        "department": department,
        "departments": departments,
        "status": status,
        "statuses": LIST_STATUS,
        "generation": generation,
        "generations": GENERATION_STATUS,
        "page_query": urlencode(query),
        "ai_config": ai.effective_config(),
        "verification": not ai.is_production(),
    })


# ---------------------------------------------------------------------------
# A11 分析詳細
# ---------------------------------------------------------------------------


def _admin_target(employee_id):
    # 停止中の社員も在籍期間の参照を許可する。技術管理用アカウントは対象外。
    return get_object_or_404(
        Employee.objects.filter(is_staff=False, is_superuser=False).select_related("employment_info"),
        pk=employee_id,
    )


@never_cache
@business_admin_required
@require_GET
def analysis_detail(request, employee_id):
    employee = _admin_target(employee_id)
    context = _analysis_context(request, employee, AnalysisRun.Audience.ADMIN, include_references=True)
    context["return_query"] = request.session.get("a10_return_query", "")
    month = context["period"].start
    context["month_url"] = reverse("management:employee_month", args=[employee.pk, month.year, month.month])
    return render(request, "analysis/analysis_detail.html", context)


@never_cache
@business_admin_required
@require_POST
def analysis_generate(request, employee_id):
    employee = _admin_target(employee_id)
    return _generate(
        request, employee, AnalysisRun.Audience.ADMIN,
        reverse("management:analysis_detail", args=[employee.pk]),
    )


# ---------------------------------------------------------------------------
# 分析用参照情報（A11 から開く）
# ---------------------------------------------------------------------------


def _reference_snapshot(item):
    if item is None:
        return {}
    return {
        "work_date": item.work_date.isoformat(), "is_scheduled": item.is_scheduled,
        "scheduled_start": item.scheduled_start.isoformat() if item.scheduled_start else None,
        "scheduled_end": item.scheduled_end.isoformat() if item.scheduled_end else None,
        "scheduled_work_seconds": item.scheduled_work_seconds,
        "confirmed_absence": item.confirmed_absence, "exempted": item.exempted,
        "approved_overtime_seconds": item.approved_overtime_seconds, "basis": item.basis,
        "version": item.version,
    }


@never_cache
@business_admin_required
@require_http_methods(["GET", "POST"])
def analysis_references(request, employee_id):
    employee = _admin_target(employee_id)
    period, _ = periods.from_request(request.GET)
    form = AnalysisReferenceForm(request.POST or None, employee=employee)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        with transaction.atomic():
            current = AnalysisReference.objects.select_for_update().filter(
                employee=employee, work_date=data["work_date"],
            ).first()
            before = _reference_snapshot(current)
            item = current or AnalysisReference(employee=employee, work_date=data["work_date"], version=0)
            item.is_scheduled = data["is_scheduled"]
            item.scheduled_start = data["scheduled_start"]
            item.scheduled_end = data["scheduled_end"]
            item.scheduled_work_seconds = data["scheduled_hours"]
            item.confirmed_absence = data["confirmed_absence"]
            item.exempted = data["exempted"]
            item.approved_overtime_seconds = data["approved_overtime_hours"]
            item.basis = data["basis"]
            item.reason = data["reason"]
            item.version += 1
            item.confirmed_by = request.user
            item.confirmed_at = timezone.now()
            item.save()
            AuditLog.objects.create(
                actor=request.user, target_employee=employee,
                action=AuditLog.Action.ANALYSIS_REFERENCE, target_model="AnalysisReference",
                target_id=str(item.pk), before_data=before, after_data=_reference_snapshot(item),
                reason=data["reason"],
            )
        messages.success(request, f"{data['work_date']:%Y/%m/%d} の分析用参照情報を保存しました（版 {item.version}）。")
        return redirect(
            reverse("management:analysis_references", args=[employee.pk]) + "?" + urlencode(period.query())
        )
    references = AnalysisReference.objects.filter(
        employee=employee, work_date__range=(period.start, period.end),
    ).select_related("confirmed_by")
    return render(request, "analysis/references.html", {
        "employee": employee, "form": form, "references": references, "period": period,
        "period_query": urlencode(period.query()),
    }, status=400 if form.errors else 200)


# ---------------------------------------------------------------------------
# A12 AI 分析履歴
# ---------------------------------------------------------------------------


@never_cache
@business_admin_required
@require_GET
def analysis_history(request):
    if ai.is_production():
        return render(request, "analysis/history.html", {"production": True})
    ai.purge_expired_results()
    ai.expire_stale_runs()
    runs = AnalysisRun.objects.select_related("employee", "actor")
    employee_id = request.GET.get("employee", "")
    status = request.GET.get("status", "")
    if employee_id.isdigit():
        runs = runs.filter(employee_id=int(employee_id))
    if status in AnalysisRun.Status.values:
        runs = runs.filter(status=status)
    page = Paginator(runs.order_by("-accepted_at", "-pk"), 20).get_page(request.GET.get("page"))
    # 同じ社員・期間・公開範囲で最新の試行と参照版が違う結果は「過去の結果」と表示する。
    latest = {}
    for run in AnalysisRun.objects.order_by("accepted_at", "pk").only(
        "employee_id", "period_start", "period_end", "audience", "fingerprint",
    ):
        latest[(run.employee_id, run.period_start, run.period_end, run.audience)] = run.fingerprint
    rows = []
    for run in page.object_list:
        key = (run.employee_id, run.period_start, run.period_end, run.audience)
        # 失効・権限喪失後（対象社員の停止）は本文を再表示しない。
        visible = run.employee.is_active and run.result_deleted_at is None
        rows.append({"run": run, "past": latest.get(key) != run.fingerprint, "visible": visible})
    return render(request, "analysis/history.html", {
        "production": False,
        "rows": rows,
        "page": page,
        "employees": Employee.objects.filter(analysis_runs__isnull=False).distinct().order_by("employee_number"),
        "employee_id": employee_id,
        "status": status,
        "statuses": AnalysisRun.Status.choices,
        "retention_days": settings.AI_RESULT_RETENTION_DAYS,
        "ai_fields": ai.RESULT_FIELDS,
    })


# ---------------------------------------------------------------------------
# A13 AI 機能設定
# ---------------------------------------------------------------------------


def _reauthenticate(request):
    keys = [f"reauth:{request.user.pk}"]
    if clocking.is_locked(keys):
        return "パスワードの確認に続けて失敗したため、しばらく操作できません。"
    if not request.user.check_password(request.POST.get("password", "")):
        clocking.register_failure(keys)
        return "パスワードが正しくありません。"
    clocking.reset_failures(keys)
    return ""


@never_cache
@business_admin_required
@require_http_methods(["GET", "POST"])
def analysis_settings(request):
    config = ai.effective_config()
    operations = is_operations_staff(request.user)
    if request.method == "POST":
        if ai.is_production() or not config["env_allows"]:
            raise PermissionDenied("この環境では AI 機能の設定・接続テストはできません。")
        if not operations:
            raise PermissionDenied("AI 機能の設定は運用担当だけが変更できます。")
        error = _reauthenticate(request)
        reason = request.POST.get("reason", "").strip()
        if not error and not reason:
            error = "理由を入力してください。"
        if error:
            messages.error(request, error)
            return redirect("management:analysis_settings")
        if request.POST.get("action") == "test":
            try:
                ok = ai.connection_test(request.user)
            except ai.AiUnavailable as exc:
                messages.error(request, str(exc))
            else:
                (messages.success if ok else messages.error)(
                    request, "接続テストに成功しました。" if ok else "接続テストに失敗しました。",
                )
            return redirect("management:analysis_settings")
        stored = AiSettings.current()
        before = {"enabled": stored.enabled, "model_name": stored.model_name, "daily_limit": stored.daily_limit}
        model = request.POST.get("model_name", "")
        if model not in settings.GEMINI_ALLOWED_MODELS:
            messages.error(request, "許可されたモデルを選んでください。")
            return redirect("management:analysis_settings")
        try:
            limit = int(request.POST.get("daily_limit", ""))
        except ValueError:
            limit = 0
        if not 1 <= limit <= config["env_limit"]:
            messages.error(request, f"日次上限は 1〜{config['env_limit']} 回で指定してください。")
            return redirect("management:analysis_settings")
        stored.enabled = request.POST.get("enabled") == "on"
        stored.model_name = model
        stored.daily_limit = limit
        stored.save()
        AuditLog.objects.create(
            actor=request.user, action=AuditLog.Action.AI_SETTINGS, target_model="AiSettings", target_id="1",
            before_data=before,
            after_data={"enabled": stored.enabled, "model_name": stored.model_name, "daily_limit": stored.daily_limit},
            reason=reason[:500],
        )
        messages.success(request, "AI 機能設定を変更しました。")
        return redirect("management:analysis_settings")
    return render(request, "analysis/settings.html", {
        "config": config,
        "usage": ai.usage(),
        "operations": operations,
        "production": ai.is_production(),
        "allowed_models": settings.GEMINI_ALLOWED_MODELS,
        "data_mode": settings.AI_DATA_MODE,
    })
