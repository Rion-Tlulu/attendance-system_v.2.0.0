from dataclasses import dataclass
from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from auditlog.models import AuditLog

from .models import (
    BreakInterval,
    ClockEvent,
    MonthlyClosing,
    WorkSession,
)
from .validation import is_employed_on, overlapping_sessions
from .incomplete import sync_incomplete_occurrences


class ClockActionError(Exception):
    """打刻の業務ルールに違反した場合のエラー。"""


@dataclass
class ClockResult:
    event: ClockEvent
    session: WorkSession
    already_recorded: bool = False


def _month_start(work_date: date) -> date:
    """勤務日から対象月の1日を取得する。"""

    return work_date.replace(day=1)


def _is_finalized(employee, work_date: date) -> bool:
    """対象月が確定済みか確認する。"""

    return MonthlyClosing.objects.filter(
        employee=employee,
        target_month=_month_start(work_date),
        status=MonthlyClosing.Status.FINALIZED,
    ).exists()


def _check_not_pending(employee, work_date: date):
    """07章：審査中の修正申請が関係する勤務日（移動元・移動先）は打刻を止める。"""

    from corrections.services import pending_for_day

    if pending_for_day(employee, work_date):
        raise ClockActionError("関係する勤務日の修正申請が審査中のため、打刻できません。")


def _recorded_result(employee, kind, operation_id, request_snapshot):
    """同じ操作 ID の再送なら元の結果を返す。内容が違う再送は拒否する（06章）。"""

    event = (
        ClockEvent.objects.select_related("work_session")
        .filter(operation_id=operation_id)
        .first()
    )
    if event is None:
        return None
    if (
        event.work_session.employee_id != employee.id
        or event.kind != kind
        or event.request_snapshot != request_snapshot
    ):
        raise ClockActionError("この操作IDは使用できません。")
    return ClockResult(event=event, session=event.work_session, already_recorded=True)


def _check_screen_is_current(employee, kind, session, today, expected):
    """打刻画面を開いた後に日付や勤務が変わっていれば、保存せずに開き直しを求める（06章）。"""

    work_date, session_id, version = expected

    if kind == ClockEvent.Kind.CLOCK_IN:
        if work_date != today:
            raise ClockActionError("古い出勤画面です。画面を開き直してください。")
        current = session or WorkSession.objects.filter(
            employee=employee, work_date=today
        ).first()
    else:
        current = session

    if (
        (current.pk if current else None) != session_id
        or (current.version if current else None) != version
        or (current.work_date if current else today) != work_date
    ):
        raise ClockActionError("勤務情報が更新されました。画面を開き直してください。")


def _clock_in(employee, now, today):
    """当日の勤務を開始して返す。"""

    if _is_finalized(employee, today):
        raise ClockActionError("確定済みの月には打刻できません。")

    _check_not_pending(employee, today)

    if not is_employed_on(employee, today):
        raise ClockActionError("在籍期間外の日には出勤できません。")

    if overlapping_sessions(employee, now, None):
        raise ClockActionError("別の勤務と時間が重複しています。")

    session = WorkSession.objects.select_for_update().filter(
        employee=employee, work_date=today,
    ).first()

    if session is None:
        return WorkSession.objects.create(
            employee=employee, work_date=today, clock_in_at=now,
            status=WorkSession.Status.WORKING,
        )

    # 使い回せるのは、原打刻も勤務値もない仮レコードだけ
    reusable = (
        session.status == WorkSession.Status.NO_RECORD
        and session.clock_in_at is None
        and session.clock_out_at is None
        and not ClockEvent.objects.filter(work_session=session).exists()
        and not BreakInterval.objects.filter(work_session=session).exists()
    )
    if not reusable:
        raise ClockActionError("この勤務日の記録は既に存在します。")

    session.clock_in_at = now
    session.status = WorkSession.Status.WORKING
    session.version += 1
    session.save(update_fields=["clock_in_at", "status", "version", "updated_at"])
    return session


def _start_break(session, now):
    if session.status != WorkSession.Status.WORKING:
        raise ClockActionError("休憩開始は勤務中のみ可能です。")

    if now <= session.clock_in_at:
        raise ClockActionError("休憩開始日時が出勤日時以前です。")

    last_break = (
        BreakInterval.objects.filter(work_session=session).order_by("-started_at").first()
    )
    if last_break is not None and (last_break.ended_at is None or now <= last_break.ended_at):
        raise ClockActionError("休憩時間が重複しています。")

    BreakInterval.objects.create(work_session=session, started_at=now)
    session.status = WorkSession.Status.ON_BREAK


def _end_break(session, now):
    if session.status != WorkSession.Status.ON_BREAK:
        raise ClockActionError("休憩中ではありません。")

    current_break = BreakInterval.objects.select_for_update().filter(
        work_session=session, ended_at__isnull=True,
    ).first()

    if current_break is None:
        raise ClockActionError("終了していない休憩が見つかりません。")

    if now <= current_break.started_at:
        raise ClockActionError("休憩終了日時が開始日時以前です。")

    current_break.ended_at = now
    current_break.save(update_fields=["ended_at"])
    session.status = WorkSession.Status.WORKING


def _clock_out(session, now):
    if session.status != WorkSession.Status.WORKING:
        raise ClockActionError("休憩終了後に退勤してください。")

    if now <= session.clock_in_at:
        raise ClockActionError("退勤日時が出勤日時以前です。")

    previous_end = session.clock_in_at
    for interval in BreakInterval.objects.filter(work_session=session).order_by("started_at"):
        if interval.ended_at is None:
            raise ClockActionError("終了していない休憩があります。")
        if (
            interval.started_at < previous_end
            or interval.ended_at <= interval.started_at
            or interval.ended_at > now
        ):
            raise ClockActionError("休憩日時に矛盾があります。")
        previous_end = interval.ended_at

    session.clock_out_at = now
    session.status = WorkSession.Status.COMPLETED
    session.incomplete_notified_version = None


_SESSION_ACTIONS = {
    ClockEvent.Kind.BREAK_START: _start_break,
    ClockEvent.Kind.BREAK_END: _end_break,
    ClockEvent.Kind.CLOCK_OUT: _clock_out,
}


@transaction.atomic
def record_clock_action(
    *,
    employee_id: int,
    kind: str,
    operation_id,
    expected_work_date=None,
    expected_session_id=None,
    expected_version=None,
    source=None,
) -> ClockResult:
    """4種類の打刻を安全に保存する。

    勤務・原打刻・未完了の発生状態・操作履歴を、1つのトランザクションで保存する。
    source は打刻元（F14-05）：{"method": "qr", "device_id": 端末ID or None}。省略時は通常打刻。
    """
    source = source or {}

    # 同じ社員の操作は SQLite の IMMEDIATE トランザクションで直列化される。
    employee = get_user_model().objects.select_for_update().get(pk=employee_id)

    if not employee.is_active:
        raise ClockActionError("利用できないアカウントです。")

    if kind not in ClockEvent.Kind.values:
        raise ClockActionError("不正な打刻種別です。")

    request_snapshot = (
        {
            "work_date": expected_work_date.isoformat(),
            "session_id": expected_session_id,
            "version": expected_version,
        }
        if expected_work_date is not None else {}
    )

    recorded = _recorded_result(employee, kind, operation_id, request_snapshot)
    if recorded is not None:
        return recorded

    # 記録時刻はサーバーから取得する
    now = timezone.now().replace(microsecond=0)
    today = timezone.localtime(now).date()

    # 進行中の勤務（前日以前から続くものを含む）
    session = WorkSession.objects.select_for_update().filter(
        employee=employee,
        status__in=[WorkSession.Status.WORKING, WorkSession.Status.ON_BREAK],
    ).first()

    if expected_work_date is not None:
        _check_screen_is_current(
            employee, kind, session, today,
            (expected_work_date, expected_session_id, expected_version),
        )

    before_data = {}

    if kind == ClockEvent.Kind.CLOCK_IN:
        if session is not None:
            raise ClockActionError("進行中の勤務があります。出勤を重複して記録できません。")
        session = _clock_in(employee, now, today)

    else:
        if session is None:
            raise ClockActionError("操作できる勤務がありません。")
        if _is_finalized(employee, session.work_date):
            raise ClockActionError("確定済みの勤務は変更できません。")
        _check_not_pending(employee, session.work_date)

        before_data = {"status": session.status, "version": session.version}
        _SESSION_ACTIONS[kind](session, now)
        session.version += 1
        session.save(update_fields=[
            "clock_out_at", "status", "incomplete_notified_version", "version", "updated_at",
        ])

    # 原打刻を追加する（後から変更しない）
    event = ClockEvent.objects.create(
        work_session=session,
        kind=kind,
        recorded_at=now,
        operation_id=operation_id,
        request_snapshot=request_snapshot,
        method=source.get("method", ClockEvent.Method.NORMAL),
        device_id=source.get("device_id"),
        device_registered=bool(source.get("device_id")),
    )

    sync_incomplete_occurrences(session, now=now)

    AuditLog.objects.create(
        actor=employee,
        target_employee=employee,
        action=AuditLog.Action.CLOCK,
        target_model="WorkSession",
        target_id=str(session.pk),
        before_data=before_data,
        after_data={
            "kind": kind,
            "status": session.status,
            "version": session.version,
            "recorded_at": now.isoformat(),
        },
        details={
            "operation_id": str(operation_id),
            "method": event.method,
            "device_registered": event.device_registered,
            "device_id": event.device_id,
        },
    )

    return ClockResult(event=event, session=session)


# ----------------------------------------------------------------------
# QR 打刻（22章）：種別はサーバーが勤務状態から判定する
# ----------------------------------------------------------------------

# 出退勤の成功後、この秒数以内の QR 打刻を拒否する（誤退勤防止の初期値。F14-02）。
QR_DUPLICATE_WINDOW_SECONDS = 60


class QrClockRejected(ClockActionError):
    """QR 打刻の判定で打刻しない（休憩中・退勤済み・60秒以内など）。"""


def determine_qr_kind(employee, today):
    """22章の判定表。打刻する種別を返す。打刻しない場合は QrClockRejected。"""

    session = WorkSession.objects.filter(
        employee=employee,
        status__in=[WorkSession.Status.WORKING, WorkSession.Status.ON_BREAK],
    ).first()
    if session is not None:
        if session.status == WorkSession.Status.ON_BREAK:
            raise QrClockRejected(
                "休憩中のため打刻しませんでした。通常ログインして「休憩終了」を記録してください。"
            )
        # 勤務中・退勤未記録（前日から継続中なら元の勤務日に記録される）
        return ClockEvent.Kind.CLOCK_OUT
    today_session = WorkSession.objects.filter(employee=employee, work_date=today).first()
    if today_session is not None and not (
        today_session.status == WorkSession.Status.NO_RECORD and today_session.clock_in_at is None
    ):
        raise QrClockRejected("本日の退勤は記録済みです。打刻しませんでした。")
    return ClockEvent.Kind.CLOCK_IN


@transaction.atomic
def record_qr_clock_action(*, employee_id, operation_id, device_id=None) -> ClockResult:
    """QR 社員証の読取で出勤・退勤を判定して保存する。

    判定と保存は同じトランザクション（SQLite の IMMEDIATE で社員ごとに直列化）で行う。
    先に確定した打刻で状態が変わった後に、後続要求を逆の種別へ読み替えない：
    60 秒以内の出退勤があれば拒否する。
    """

    employee = get_user_model().objects.select_for_update().get(pk=employee_id)

    # 同じ操作 ID の再送は、元の結果を返す（種別の再判定はしない）。
    replay = ClockEvent.objects.select_related("work_session").filter(operation_id=operation_id).first()
    if replay is not None:
        if replay.work_session.employee_id != employee.pk or replay.method != ClockEvent.Method.QR:
            raise ClockActionError("この操作IDは使用できません。")
        return ClockResult(event=replay, session=replay.work_session, already_recorded=True)

    now = timezone.now()
    recent = ClockEvent.objects.filter(
        work_session__employee=employee,
        kind__in=[ClockEvent.Kind.CLOCK_IN, ClockEvent.Kind.CLOCK_OUT],
        recorded_at__gt=now - timedelta(seconds=QR_DUPLICATE_WINDOW_SECONDS),
    ).order_by("-recorded_at").first()
    if recent is not None:
        raise QrClockRejected(
            f"直前（{QR_DUPLICATE_WINDOW_SECONDS}秒以内）に{recent.get_kind_display()}を記録済みのため、"
            "打刻しませんでした。すぐに退勤する場合は通常ログインで記録してください。"
        )

    today = timezone.localtime(now).date()
    kind = determine_qr_kind(employee, today)
    return record_clock_action(
        employee_id=employee.pk,
        kind=kind,
        operation_id=operation_id,
        source={"method": ClockEvent.Method.QR, "device_id": device_id},
    )
