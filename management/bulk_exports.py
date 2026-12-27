"""
管理者用・確定済み勤怠の一括CSV出力（A04・F08）。

この画面では対象月と社員範囲を確認し、条件を満たす場合だけ「出力ID」を発行する。
CSV ファイルそのものは export_batches.py が、月次確定時に保存した確定版
（MonthlyClosing.snapshot）から作成する。現行の勤怠データから CSV を作らないこと
（08章：CSV は現行確定版を参照する）。

対象範囲:
- 全社員
- 部署別
- 社員指定

未確定・未検査・不整合・番号重複の社員が含まれる場合は、範囲全体の発行を拒否する。
"""

from datetime import date

from django import forms
from django.contrib.auth import get_user_model
from django.db import transaction
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from attendance.validation import employed_during_month
from config.db_errors import SAVE_FAILURE_ERRORS, UNCONFIRMED_SAVE_MESSAGE, log_save_failure
from django.utils import timezone

from .access import business_admin_required
from .export_batches import (
    create_export_batch,
    export_closings,
    export_confirmation,
    export_issues,
    export_roster,
    lock_export_actor,
)
from .models import EmploymentInfo

Employee = get_user_model()

# 一度の出力で扱う最大社員数
MAX_EXPORT_EMPLOYEES = 500


# ============================================
# 1. 出力条件フォーム
# ============================================


class BulkExportForm(forms.Form):
    month = forms.RegexField(
        label="対象月",
        regex=r"^\d{4}-(0[1-9]|1[0-2])$",
        widget=forms.TextInput(attrs={"type": "month"}),
    )

    scope = forms.ChoiceField(
        label="対象社員",
        choices=[("all", "全社員"), ("department", "部署別"), ("employee", "社員を指定")],
        widget=forms.RadioSelect,
    )

    department = forms.ChoiceField(label="部署", required=False)

    employee_number = forms.CharField(label="社員番号", max_length=30, required=False)

    output_format = forms.ChoiceField(
        label="出力形式",
        choices=[("daily", "日次明細CSV"), ("monthly", "月次集計CSV")],
        widget=forms.RadioSelect,
        required=False,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # 実際に登録されている部署から選択肢を生成
        departments = (
            EmploymentInfo.objects.exclude(department="")
            .order_by("department")
            .values_list("department", flat=True)
            .distinct()
        )

        self.fields["department"].choices = [
            ("", "部署を選択してください"),
            *[(department, department) for department in departments],
        ]

    def clean_month(self):
        value = self.cleaned_data["month"]

        try:
            date.fromisoformat(value + "-01")
        except ValueError as exc:
            raise forms.ValidationError("正しい対象月を入力してください。") from exc

        return value

    def clean(self):
        cleaned_data = super().clean()

        scope = cleaned_data.get("scope")

        if scope == "department":
            if not cleaned_data.get("department"):
                self.add_error("department", "対象部署を選択してください。")

        if scope == "employee":
            employee_number = (cleaned_data.get("employee_number") or "").strip()

            if not employee_number:
                self.add_error("employee_number", "社員番号を入力してください。")

        return cleaned_data


# ============================================
# 2. 対象社員の取得
# ============================================


def select_employees(data, *, lock=False):
    """
    フォーム条件に合う社員を取得する。

    退職・利用停止した社員の過去の勤怠も
    出力対象になり得るため、
    is_active=Trueで限定しない。
    """

    queryset = Employee.objects.select_related("employment_info").filter(
        is_staff=False, is_superuser=False
    )

    scope = data["scope"]

    if scope == "department":
        queryset = queryset.filter(employment_info__department=data["department"])

    elif scope == "employee":
        employee_number = data["employee_number"].strip()

        queryset = queryset.filter(employee_number=employee_number)

    # 在籍月で絞り込む前に件数制限すると、先頭の対象外社員によって
    # 後続の対象社員が欠落するため、ここでは全候補を返す。
    if lock:
        queryset = queryset.select_for_update(of=("self",))
    return list(queryset.order_by("pk"))


# ============================================
# 4. エラー時のフォーム表示
# ============================================


def render_export_form(request, form, *, summary=None, status=200):
    """
    同じテンプレートに戻して入力内容を保持する。
    """

    context = {"form": form}

    if summary is not None:
        context["summary"] = summary

    return render(request, "management/bulk_export.html", context, status=status)


# ============================================
# 5. 出力ID発行ビュー
# ============================================


@never_cache
@business_admin_required
@require_http_methods(["GET", "POST"])
def bulk_export(request):
    """
    管理者用の一括CSV出力画面。

    GET:
        出力条件フォームを表示。

    POST / preview:
        対象社員と確定状況を確認。

    POST / create:
        確認した社員と確定版が現在も一致する場合に出力IDを発行する。
    """

    if request.method == "GET":
        return render_export_form(
            request,
            BulkExportForm(
                initial={
                    "month": request.GET.get("month") or timezone.localdate().strftime("%Y-%m"),
                    "scope": request.GET.get("scope") or "all",
                    "employee_number": request.GET.get("employee_number") or "",
                }
            ),
        )

    try:
        return process_bulk_export(request)
    except SAVE_FAILURE_ERRORS:
        # 出力IDの発行はロールバック済み。成功と表示せず、再操作を案内する。
        log_save_failure("bulk_export")
        form = BulkExportForm(request.POST)
        form.is_valid()
        form.add_error(None, UNCONFIRMED_SAVE_MESSAGE)
        return render_export_form(request, form, status=503)


@transaction.atomic
def process_bulk_export(request):
    """
    出力判定からCSV作成・監査記録までを
    トランザクション内で実施する。
    """

    form = BulkExportForm(request.POST)

    if not form.is_valid():
        return render_export_form(request, form, status=400)

    data = form.cleaned_data

    target_month = date.fromisoformat(data["month"] + "-01")

    mode = request.POST.get("mode")
    if mode not in {"preview", "create", "download"}:
        form.add_error(None, "操作を選択してください。")
        return render_export_form(request, form, status=400)

    creating = mode != "preview"
    actor = lock_export_actor(request.user.pk) if creating else request.user
    candidates = select_employees(data, lock=creating)
    closings_by_employee = export_closings(candidates, target_month, lock=creating)
    employees = [
        employee
        for employee in candidates
        if employee.pk in closings_by_employee or employed_during_month(employee, target_month)
    ]

    # 対象社員が存在するか
    if not employees:
        form.add_error(None, "対象社員が見つかりません。")

    # 出力対象件数の上限
    elif len(employees) > MAX_EXPORT_EMPLOYEES:
        form.add_error(None, "対象社員が500人を超えています。対象範囲を絞ってください。")

    if form.errors:
        return render_export_form(request, form, status=400)

    closings = {
        employee.pk: closings_by_employee[employee.pk]
        for employee in employees
        if employee.pk in closings_by_employee
    }
    roster = export_roster(employees, closings)
    issues = export_issues(employees, closings, target_month)
    summary = {
        "month": target_month,
        "total_count": len(employees),
        "finalized_count": len(closings),
        "unfinalized_count": len(employees) - len(closings),
        "roster": [{**row, "issue": issues.get(row["employee_id"], "")} for row in roster],
        "confirmation": export_confirmation(actor.pk, target_month, roster) if not issues else "",
    }

    if mode == "preview":
        return render_export_form(request, form, summary=summary)

    if issues:
        form.add_error(None, "出力できない対象社員がいます。対象一覧で理由を確認してください。")
        return render_export_form(request, form, summary=summary, status=400)

    try:
        batch = create_export_batch(
            actor, employees, target_month, confirmation=request.POST.get("confirmation", "")
        )
    except ValueError as exc:
        form.add_error(None, str(exc))
        return render_export_form(request, form, summary=summary, status=400)
    return redirect("management:batch_detail", output_id=batch.output_id)
