import calendar

from datetime import date

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from attendance.forms import is_supported_month
from attendance.models import (
    BreakInterval,
    MonthlyClosing,
    WorkSession,
)
from attendance.reporting import build_monthly_report
from attendance.validation import employed_during_month, is_employed_on, month_integrity_issues, overlapping_sessions
from attendance.incomplete import sync_incomplete_occurrences
from attendance.snapshots import build_closing_snapshot
from auditlog.models import AuditLog
from corrections.models import CorrectionRequest
from corrections.services import (
    CorrectionError,
    correction_work_days,
    current_values,
    pending_for_month,
    proposal_work_day,
    validate_proposal,
)

from notifications.services import notify_correction_reviewed, notify_month_changed
from .export_batches import invalidate_batches_for_closing
from .reconciliation import reconciliation_matches


class AdminActionError(Exception):
    """管理者操作で業務ルールを満たさない場合。"""


def _manager(manager_id):
    """操作管理者の権限をDB上で再確認する。"""

    Employee = get_user_model()

    manager = Employee.objects.select_for_update().get(pk=manager_id)

    if not manager.is_active or not manager.is_business_admin:
        raise AdminActionError("この操作を行う管理者権限がありません。")

    return manager


def _employee_locked(employee_id):
    """対象社員の行を取得する。"""

    Employee = get_user_model()

    employee = Employee.objects.select_for_update().filter(
        pk=employee_id, is_staff=False, is_superuser=False,
    ).first()
    if employee is None:
        raise AdminActionError("対象の社員を確認できません。")
    return employee


def _audit(
    *,
    actor,
    employee,
    action,
    model,
    record_id,
    before,
    after,
    reason,
    details=None,
):
    AuditLog.objects.create(
        actor=actor,
        target_employee=employee,
        action=action,
        target_model=model,
        target_id=str(record_id),
        before_data=before,
        after_data=after,
        reason=reason,
        details=details or {},
    )


def _as_datetime(value):
    if value is None:
        return None

    parsed = parse_datetime(value)

    if parsed is None or timezone.is_naive(parsed):
        raise AdminActionError("修正案の日時形式が不正です。")

    return parsed


# ==========================================
# 修正申請の承認・差戻し
# ==========================================


def _check_reviewable(manager, employee, correction):
    """審査中で、対象社員・申請者以外の管理者が処理できる申請かを確認する（03・07章）。"""

    if manager.pk in (employee.pk, correction.requested_by_id):
        raise AdminActionError("対象社員または申請者は審査できません。")

    if correction.status != CorrectionRequest.Status.PENDING:
        raise AdminActionError("審査中の申請だけ処理できます。")

    if correction.is_proxy:
        author = correction.requested_by
        if employee.is_active or not author.is_active or not author.is_business_admin:
            raise AdminActionError("代理申請の対象または申請者の状態が変わりました。")

    if _month_is_finalized(employee, correction.work_date):
        raise AdminActionError("確定済みの勤務月は変更できません。")


def _month_is_finalized(employee, work_date):
    return MonthlyClosing.objects.filter(
        employee=employee,
        target_month=work_date.replace(day=1),
        status=MonthlyClosing.Status.FINALIZED,
    ).exists()


def _check_destination(employee, correction, target_day):
    """勤務日の移動先に反映できるかを確認し、移動先の勤務（なければ None）を返す（07章）。"""

    if _month_is_finalized(employee, target_day):
        raise AdminActionError("移動先の勤務月は確定済みです。")

    destination = WorkSession.objects.select_for_update().filter(
        employee=employee, work_date=target_day,
    ).first()
    if destination and destination.status != WorkSession.Status.NO_RECORD:
        raise AdminActionError("移動先に有効な勤務があります。")

    others = CorrectionRequest.objects.filter(
        employee=employee, status=CorrectionRequest.Status.PENDING,
    ).exclude(pk=correction.pk)
    if any(target_day in correction_work_days(item.work_date, item.proposal) for item in others):
        raise AdminActionError("移動先に別の審査中申請があります。")

    return destination


def _set_effective_values(session, start, end, breaks):
    """勤務の有効値と休憩を修正案に置き換える。原打刻（ClockEvent）は変更しない。"""

    session.clock_in_at = start
    session.clock_out_at = end
    if start is None:
        session.status = WorkSession.Status.NO_RECORD
    elif end is None:
        session.status = WorkSession.Status.WORKING
    else:
        session.status = WorkSession.Status.COMPLETED
    if session.status != WorkSession.Status.WORKING:
        session.incomplete_notified_version = None
    session.moved_to = None
    session.version += 1
    session.save()

    BreakInterval.objects.filter(work_session=session).delete()
    for item in breaks:
        BreakInterval.objects.create(
            work_session=session,
            started_at=_as_datetime(item["started_at"]),
            ended_at=_as_datetime(item["ended_at"]),
        )


def _apply_approval(employee, session, correction):
    """修正案を再検証して有効値へ反映する。（元の勤務, 反映先の勤務）を返す（07章 F06）。"""

    if (session is None) != (correction.original_version is None) or (
        session is not None and session.version != correction.original_version
    ):
        raise AdminActionError("申請後に勤務記録が変更されています。内容を確認し直してください。")

    # 申請時とは別に、承認時にも再検証する
    try:
        proposal = validate_proposal(correction.proposal, correction.work_date)
    except CorrectionError as exc:
        raise AdminActionError(str(exc)) from exc

    start = _as_datetime(proposal["clock_in_at"])
    end = _as_datetime(proposal["clock_out_at"])
    target_day = proposal_work_day(proposal, correction.work_date)
    moves = target_day != correction.work_date
    destination = _check_destination(employee, correction, target_day) if moves else None

    if start is not None:
        if not is_employed_on(employee, target_day):
            raise AdminActionError("在籍期間外の勤務は承認できません。")
        if overlapping_sessions(
            employee, start, end, exclude_session_id=session.pk if session else None,
        ):
            raise AdminActionError("別の勤務と時間が重複しています。")

    # 別の進行中勤務がある場合に、新たな進行中勤務を作らない
    if start is not None and end is None and WorkSession.objects.filter(
        employee=employee,
        status__in=[WorkSession.Status.WORKING, WorkSession.Status.ON_BREAK],
    ).exclude(pk=session.pk if session else None).exists():
        raise AdminActionError("別の進行中勤務があるため承認できません。")

    if session is None:
        session = WorkSession.objects.create(
            employee=employee, work_date=correction.work_date,
            status=WorkSession.Status.NO_RECORD,
        )

    if not moves:
        _set_effective_values(session, start, end, proposal["breaks"])
        sync_incomplete_occurrences(session)
        return session, session

    # 元の日から有効値を外してから、移動先へまとめて反映する。
    # 先に外さないと、進行中の勤務が一時的に2件になり DB の制約に反する。
    _set_effective_values(session, None, None, [])
    if destination is None:
        destination = WorkSession(employee=employee, work_date=target_day, version=0)
    _set_effective_values(destination, start, end, proposal["breaks"])
    session.moved_to = destination
    session.save(update_fields=["moved_to", "updated_at"])

    sync_incomplete_occurrences(session)
    sync_incomplete_occurrences(destination)
    return session, destination


@transaction.atomic
def review_correction(
    *,
    manager_id,
    correction_id,
    action,
    return_reason="",
):
    """審査中申請を承認または差し戻す。"""

    if action not in ("approve", "return"):
        raise AdminActionError("審査操作が不正です。")

    manager = _manager(manager_id)
    reference = CorrectionRequest.objects.get(pk=correction_id)

    # 打刻・申請と同じ順序（対象社員 → 勤務 → 申請）でロックする
    employee = _employee_locked(reference.employee_id)
    sessions = WorkSession.objects.select_for_update()
    session = (
        sessions.get(pk=reference.work_session_id)
        if reference.work_session_id
        else sessions.filter(employee=employee, work_date=reference.work_date).first()
    )
    correction = CorrectionRequest.objects.select_for_update().get(pk=correction_id)

    _check_reviewable(manager, employee, correction)

    before = {
        "status": session.status if session else WorkSession.Status.NO_RECORD,
        "version": session.version if session else None,
        "effective_values": current_values(session),
    }
    target_day = correction.work_date
    effective_session = session

    if action == "return":
        # 差戻しは現行値を変えないため、勤務の版が変わっていても行える（07章）。
        # 拒否すると、停止中の社員の申請を誰も終わらせられず、月次確定が止まる。
        reason = return_reason.strip()
        if not 1 <= len(reason) <= 500:
            raise AdminActionError("差戻し理由は1〜500文字で入力してください。")
        correction.status = CorrectionRequest.Status.RETURNED
        correction.return_reason = reason
        audit_action = AuditLog.Action.CORRECTION_RETURN

    else:
        session, effective_session = _apply_approval(employee, session, correction)
        target_day = effective_session.work_date
        correction.status = CorrectionRequest.Status.APPROVED
        correction.return_reason = ""
        audit_action = AuditLog.Action.CORRECTION_APPROVE
        reason = correction.reason

    correction.reviewed_at = timezone.now()
    correction.reviewed_by = manager
    correction.save()

    after = {
        "review_status": correction.status,
        "status": session.status if session else WorkSession.Status.NO_RECORD,
        "version": session.version if session else None,
        "effective_values": current_values(session),
        "target_work_date": target_day.isoformat(),
    }
    if effective_session is not session:
        after["destination_values"] = current_values(effective_session)

    _audit(
        actor=manager,
        employee=employee,
        action=audit_action,
        model="CorrectionRequest",
        record_id=correction.pk,
        before=before,
        after=after,
        reason=reason,
        details={
            "work_date": correction.work_date.isoformat(),
            "correction_id": correction.pk,
        },
    )

    notify_correction_reviewed(correction)

    return correction


# ==========================================
# 月次確定の共通検証
# ==========================================


def validate_target_month(year, month):
    """URL の年・月を対象月（1日）に変換する。扱えない年月は AdminActionError。"""

    try:
        target = date(year, month, 1)
    except (ValueError, OverflowError) as exc:
        raise AdminActionError("対象年月が不正です。") from exc

    if not is_supported_month(target):
        # 翌月を計算できない年月（9999年12月）は 500 にせず不正な年月として扱う。
        raise AdminActionError("対象年月が不正です。")

    return target


def _month_has_finished(target_month):
    last_day = calendar.monthrange(
        target_month.year,
        target_month.month,
    )[1]

    return target_month.replace(day=last_day) < timezone.localdate()


# ==========================================
# 月次確定
# ==========================================


@transaction.atomic
def finalize_month(
    *,
    manager_id,
    employee_id,
    target_month,
    checked_no_record,
    expected_reconciliation=None,
):
    """対象社員の月次勤怠を確定する。"""

    manager = _manager(manager_id)

    if manager.pk == employee_id:
        raise AdminActionError("自分自身の月次勤怠は確定できません。")

    if not _month_has_finished(target_month):
        raise AdminActionError("対象月の終了後に確定してください。")

    if not checked_no_record:
        raise AdminActionError("別管理資料との照合確認が必要です。")

    employee = _employee_locked(employee_id)

    if expected_reconciliation is not None and not reconciliation_matches(
        employee, target_month, expected_reconciliation
    ):
        raise AdminActionError("照合後に勤務情報が変更されました。最新の内容を再照合してください。")

    if not employed_during_month(employee, target_month):
        raise AdminActionError("対象月に在籍日がありません。")

    # 勤務レコードをロック
    list(
        WorkSession.objects.select_for_update()
        .filter(
            employee=employee,
            work_date__year=target_month.year,
            work_date__month=target_month.month,
        )
        .values_list("pk", flat=True)
    )

    closing = (
        MonthlyClosing.objects.select_for_update()
        .filter(
            employee=employee,
            target_month=target_month,
        )
        .first()
    )

    if closing is not None and closing.status == MonthlyClosing.Status.FINALIZED:
        raise AdminActionError("この月はすでに確定済みです。")

    report = build_monthly_report(
        employee,
        target_month,
    )

    if report.incomplete_count:
        raise AdminActionError("未完了の勤務があるため確定できません。")

    if report.pending_count:
        raise AdminActionError("審査中の修正申請があるため確定できません。")
    if pending_for_month(employee, target_month):
        raise AdminActionError("関係する勤務日の修正申請が審査中です。")

    issues = month_integrity_issues(employee, target_month)
    if issues:
        first_day, first_reason = issues[0]
        raise AdminActionError(
            f"勤務の不整合が{len(issues)}件あります。最初の対象: {first_day}（{first_reason}）。"
        )

    no_record_count = sum(row.record_key == "no_record" for row in report.rows)

    before_status = closing.status if closing else "未作成"

    if closing is None:
        closing = MonthlyClosing.objects.create(
            employee=employee,
            target_month=target_month,
            status=MonthlyClosing.Status.FINALIZED,
            finalized_by=manager,
            finalized_at=timezone.now(),
        )

    else:
        closing.status = MonthlyClosing.Status.FINALIZED
        closing.finalized_by = manager
        closing.finalized_at = timezone.now()
        closing.version += 1
        closing.save()

    closing.reconciled_by = manager
    closing.reconciled_at = closing.finalized_at
    closing.integrity_check_result = {
        "data_version": closing.version,
        "checked_at": closing.finalized_at.isoformat(),
        "issue_count": 0,
        "checked_no_record": True,
    }
    closing.snapshot = build_closing_snapshot(employee, target_month, report, closing)
    closing.save(update_fields=[
        "reconciled_by", "reconciled_at", "integrity_check_result", "snapshot",
    ])

    notify_month_changed(closing)

    _audit(
        actor=manager,
        employee=employee,
        action=AuditLog.Action.MONTH_FINALIZE,
        model="MonthlyClosing",
        record_id=closing.pk,
        before={"status": before_status},
        after={
            "status": closing.status,
            "work_seconds": report.total_work_seconds,
            "break_seconds": report.total_break_seconds,
        },
        reason="別管理資料と照合して月次確定",
        details={
            "target_month": target_month.isoformat(),
            "no_record_count": no_record_count,
            "checked_no_record": True,
        },
    )

    return closing


# ==========================================
# 月次確定解除
# ==========================================


@transaction.atomic
def reopen_month(
    *,
    manager_id,
    employee_id,
    target_month,
    reason,
):
    """確定済み月を未確定へ戻す。"""

    manager = _manager(manager_id)

    if manager.pk == employee_id:
        raise AdminActionError("自分自身の月次確定は解除できません。")

    reason = reason.strip()

    if not 1 <= len(reason) <= 500:
        raise AdminActionError("確定解除理由は1〜500文字で入力してください。")

    employee = _employee_locked(employee_id)

    closing = (
        MonthlyClosing.objects.select_for_update()
        .filter(
            employee=employee,
            target_month=target_month,
        )
        .first()
    )

    if closing is None or closing.status != MonthlyClosing.Status.FINALIZED:
        raise AdminActionError("対象の月は確定済みではありません。")

    previous_status = closing.status
    previous_snapshot = closing.snapshot
    previous_integrity_result = closing.integrity_check_result
    open_status = MonthlyClosing.Status.OPEN

    closing.status = open_status
    closing.finalized_by = None
    closing.finalized_at = None
    closing.unlocked_at = timezone.now()
    closing.unlock_reason = reason
    closing.version += 1
    closing.snapshot = {}
    closing.integrity_check_result = {}
    closing.save()
    invalidate_batches_for_closing(closing)

    notify_month_changed(closing)

    _audit(
        actor=manager,
        employee=employee,
        action=AuditLog.Action.MONTH_REOPEN,
        model="MonthlyClosing",
        record_id=closing.pk,
        before={
            "status": previous_status,
            "snapshot": previous_snapshot,
            "integrity_check_result": previous_integrity_result,
        },
        after={"status": open_status},
        reason=reason,
        details={
            "target_month": target_month.isoformat(),
        },
    )

    return closing
