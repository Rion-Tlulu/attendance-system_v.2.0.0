"""A03：社員の雇用情報（部署・入社日・退社日）の編集。"""

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, render
from django.views.decorators.cache import never_cache

from attendance.models import WorkSession
from attendance.validation import finalized_months_changed_by_dates
from auditlog.models import AuditLog
from config.db_errors import SAVE_FAILURE_ERRORS, UNCONFIRMED_SAVE_MESSAGE, log_save_failure
from corrections.models import CorrectionRequest

from .access import business_admin_required, is_active_business_admin
from .forms import EmploymentInfoForm
from .models import EmploymentInfo
from .navigation import return_to_list

Employee = get_user_model()


def snapshot(record):
    """監査履歴用の変更前後の値"""

    if record is None:
        return {}

    return {
        "department": record.department,
        "hire_date": (record.hire_date.isoformat() if record.hire_date else None),
        "leave_date": (record.leave_date.isoformat() if record.leave_date else None),
    }


def _get_record(employee):
    """社員の雇用情報。まだ登録がなければ、保存前の新しいレコードを返す。"""

    record = EmploymentInfo.objects.filter(employee=employee).first()
    return record or EmploymentInfo(employee=employee, department=employee.department)


def _work_outside_employment(employee, hire_date, leave_date):
    """新しい在籍期間の外に、有効な勤務が残るかどうか。"""

    outside = Q()
    if hire_date:
        outside |= Q(work_date__lt=hire_date)
    if leave_date:
        outside |= Q(work_date__gt=leave_date)
    return (
        WorkSession.objects.filter(outside, employee=employee, clock_in_at__isnull=False)
        .exclude(status=WorkSession.Status.NO_RECORD)
        .exists()
    )


def _date_change_errors(employee, old_dates, new_dates):
    """入社日・退社日を変更できない理由の一覧。old_dates と new_dates は（入社日, 退社日）。"""

    if old_dates == new_dates:
        return []

    errors = []

    if CorrectionRequest.objects.filter(
        employee=employee, status=CorrectionRequest.Status.PENDING
    ).exists():
        errors.append("審査中の申請を処理してから在籍日を変更してください。")

    if _work_outside_employment(employee, *new_dates):
        errors.append("在籍期間外に有効な勤務が残ります。勤怠を訂正してください。")

    # U05：在籍対象の日が変わる確定済みの月は、確定版を上書きせず先に解除を求める。
    locked_months = finalized_months_changed_by_dates(employee, old_dates, new_dates)
    if locked_months:
        labels = "、".join(f"{month.year}年{month.month}月" for month in locked_months)
        errors.append(
            f"在籍日の変更が月次確定済みの {labels} に影響します。"
            "月次詳細で理由を入力して確定を解除してから変更し、照合・再確定してください。"
        )

    return errors


def _save_employment(request, employee_id):
    """雇用情報を1トランザクションで保存する。（社員, フォーム）を返す。

    保存できない場合は、理由をフォームのエラーに入れる。
    """

    with transaction.atomic():
        actor = Employee.objects.select_for_update().get(pk=request.user.pk)
        if not is_active_business_admin(actor):
            raise PermissionDenied("この管理機能を利用する権限がありません。")

        employee = get_object_or_404(
            Employee.objects.select_for_update(), pk=employee_id, is_staff=False, is_superuser=False
        )
        record = _get_record(employee)

        # フォームの検証で record に新しい値が入るため、変更前の値を先に控える。
        before = snapshot(record if record.pk else None)
        old_dates = (record.hire_date, record.leave_date)

        form = EmploymentInfoForm(request.POST, instance=record)
        if form.is_valid():
            new_dates = (record.hire_date, record.leave_date)
            for error in _date_change_errors(employee, old_dates, new_dates):
                form.add_error(None, error)
        if form.errors:
            return employee, form

        # 雇用情報と社員側の保持値を同じトランザクションで更新する。
        updated = form.save()

        AuditLog.objects.create(
            actor=actor,
            target_employee=employee,
            action=AuditLog.Action.EMPLOYEE_UPDATE,
            target_model="EmploymentInfo",
            target_id=str(updated.pk),
            before_data=before,
            after_data=snapshot(updated),
            reason=form.cleaned_data.get("change_reason") or "社員の雇用情報の更新",
            details={},
        )
    return employee, form


@never_cache
@business_admin_required
def employment_edit(request, employee_id):
    """社員の雇用情報を閲覧・編集する。"""

    employee = get_object_or_404(Employee, pk=employee_id, is_staff=False, is_superuser=False)

    if request.method == "POST":
        try:
            employee, form = _save_employment(request, employee_id)
        except SAVE_FAILURE_ERRORS:
            # 保存は取り消されている。結果を確認できない旨を示し、入力値を残して再表示する。
            log_save_failure("employment_edit", employee_id=employee_id)
            form = EmploymentInfoForm(request.POST, instance=_get_record(employee))
            form.add_error(None, UNCONFIRMED_SAVE_MESSAGE)
        else:
            if not form.errors:
                messages.success(request, "雇用情報を保存しました")
                return return_to_list(request, "a03", "management:employees")
    else:
        form = EmploymentInfoForm(instance=_get_record(employee))

    return render(request, "management/employment_edit.html", {"employee": employee, "form": form})
