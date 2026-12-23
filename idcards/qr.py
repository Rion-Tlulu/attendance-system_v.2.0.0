"""QR 打刻（C04）の判定と記録（要件定義書 24・25章）。

判定の順序は、再送の照合 → 社員証 → 利用状態 → 認証制限 → 在籍・継続勤務 →
対象日の確定・審査状態 → 直近の打刻。対象者・打刻種別・記録時刻はサーバーが決める。
応答に氏名を含めるのは打刻を記録できたときの挨拶（名字）だけとし、
社員番号・勤務開始時刻は含めない。
"""

import hashlib
import secrets
from datetime import timedelta

from axes.handlers.proxy import AxesProxyHandler
from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from attendance.models import ClockEvent, MonthlyClosing, WorkSession
from attendance.services import ClockActionError, record_clock_action
from attendance.validation import is_employed_on
from auditlog.models import AuditLog
from corrections.services import pending_for_day

from . import keys
from .models import IDCard, QrOperation, QrReader, QrRequest
from .services import card_status, current_employee, purge_readers

CONFIRM_SECONDS = 120
COOLDOWN = timedelta(seconds=60)
UNKNOWN_WINDOW = timedelta(seconds=60)
UNKNOWN_LIMIT = 5
BLOCK_PERIOD = timedelta(seconds=60)

ACTIONS = ("read", "extend", "confirm", "cancel")


def new_reader_token():
    return secrets.token_urlsafe(32)


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _reply(result, title, message="", *, status=200, **extra):
    return status, {"result": result, "title": title, "message": message, **extra}


def _card_unusable():
    return _reply("rejected", "この社員証では打刻できません", "通常ログインで打刻してください。")


def _closed():
    return _reply(
        "rejected", "QR打刻は受け付けていません", "通常ログインで打刻してください。", status=503,
    )


@transaction.atomic
def start(reader_token):
    """読取を始める。サーバーが操作 ID を発行する。"""

    now = timezone.now()
    purge_readers(now=now)
    reader, _ = QrReader.objects.get_or_create(
        token_hash=_hash(reader_token), defaults={"last_used_at": now},
    )
    reader.last_used_at = now
    reader.save(update_fields=["last_used_at"])
    # 前の確認候補は再開しない。
    reader.operations.filter(status=QrOperation.Status.CANDIDATE).update(
        status=QrOperation.Status.CANCELLED,
    )
    reader.operations.filter(status=QrOperation.Status.OPEN).update(
        status=QrOperation.Status.CANCELLED,
    )
    return QrOperation.objects.create(reader=reader, created_at=now).operation_id


@sensitive_variables()
@transaction.atomic
def handle(request, *, reader_token, action, operation_id, request_id, token=""):
    """読取・延長・確定・中止の1要求を処理し、(HTTP 状態, 本文) を返す。"""

    operation = (
        QrOperation.objects.select_for_update().select_related("reader")
        .filter(operation_id=operation_id, reader__token_hash=_hash(reader_token or ""))
        .first()
    )
    if operation is None:
        return _reply(
            "rejected", "読み取りをやり直してください", "打刻は記録されていません。", status=409,
        )

    digest = _hash(token) if token else ""
    previous = operation.requests.filter(request_id=request_id).first()
    if previous is not None:
        if previous.action != action or previous.payload_digest != digest:
            return _reply("rejected", "この操作は受け付けられません", "読み取りをやり直してください。", status=409)
        body = dict(previous.response)
        if body.get("result") == "confirm":
            if operation.status != QrOperation.Status.CANDIDATE:
                return _finished()
            body["seconds"] = max(0, int((operation.expires_at - timezone.now()).total_seconds()))
        return previous.status_code, body

    handler = {"read": _read, "extend": _extend, "confirm": _confirm, "cancel": _cancel}[action]
    if action == "read":
        status, body = handler(request, operation, token)
    else:
        status, body = handler(request, operation)

    QrRequest.objects.create(
        operation=operation, request_id=request_id, action=action,
        payload_digest=digest, status_code=status, response=body,
    )
    return status, body


def _finished():
    return _reply(
        "rejected", "この読み取りは終了しています", "次の打刻を開始してください。", status=409,
    )


def _finish(operation, status):
    operation.status = status
    operation.save(update_fields=["status", "card", "work_session", "session_version", "expires_at"])


def _reject(operation, reply, *, status=QrOperation.Status.REJECTED):
    """打刻しない結果を確定する。社員証を特定できた場合は操作履歴に残す。"""

    _finish(operation, status)
    card = operation.card
    if card is not None:
        AuditLog.objects.create(
            actor=None,
            target_employee_id=card.employee_id,
            action=AuditLog.Action.CLOCK,
            target_model="IDCard",
            target_id=str(card.pk),
            before_data={},
            after_data={},
            reason=reply[1]["title"],
            details={
                "route": ClockEvent.Route.QR,
                "result": "記録しない",
                "operation_id": str(operation.operation_id),
                "issue_id": card.issue_id,
            },
        )
    return reply


def _register_unknown(reader, now):
    """形式が正しい未登録の値だけを数え、5回続いたら60秒停止する。"""

    since = (now - UNKNOWN_WINDOW).timestamp()
    times = [value for value in reader.unknown_times if value > since]
    times.append(now.timestamp())
    if len(times) >= UNKNOWN_LIMIT:
        reader.blocked_until = now + BLOCK_PERIOD
        times = []
    reader.unknown_times = times
    reader.save(update_fields=["unknown_times", "blocked_until"])


def _check_employee(request, employee, card, now):
    """社員証と利用状態・認証制限を確認し、打刻できない場合は応答を返す。"""

    status = card_status(employee, now=now)
    if not status.is_valid or status.card.pk != card.pk:
        return _card_unusable()
    if not employee.is_active or employee.must_change_password or employee.is_staff or employee.is_superuser:
        return _card_unusable()
    if AxesProxyHandler.is_locked(request, credentials={"username": employee.employee_number}):
        return _reply(
            "rejected", "一時的に打刻できません",
            "ログインが一時的にロックされています。時間をおいてやり直してください。",
        )
    return None


def _check_work_day(employee, work_date, now):
    """対象日の確定・審査状態と、直近の打刻を確認する。"""

    finalized = MonthlyClosing.objects.filter(
        employee=employee, target_month=work_date.replace(day=1),
        status=MonthlyClosing.Status.FINALIZED,
    ).exists()
    if finalized or pending_for_day(employee, work_date):
        return _reply(
            "rejected", "この勤務日は打刻できません",
            "打刻は記録されていません。通常ログインして「自分の勤怠」で状態を確認してください。",
        )
    last = (
        ClockEvent.objects.filter(work_session__employee=employee)
        .order_by("-recorded_at").values_list("recorded_at", flat=True).first()
    )
    if last is not None and now.replace(microsecond=0) - last <= COOLDOWN:
        return _reply(
            "rejected", "打刻は記録されていません", "打刻ホームで記録を確認してください。",
        )
    return None


def _active_session(employee):
    return WorkSession.objects.select_for_update().filter(
        employee=employee,
        status__in=[WorkSession.Status.WORKING, WorkSession.Status.ON_BREAK],
    ).first()


def _greeting(kind, moment):
    """打刻できたときの挨拶。出勤は時間帯に合わせる。"""

    if kind == ClockEvent.Kind.CLOCK_OUT:
        return "お疲れさまでした。本日もありがとうございました。"
    if 4 <= moment.hour < 11:
        opening = "おはようございます。"
    elif 11 <= moment.hour < 18:
        opening = "こんにちは。"
    else:
        opening = "こんばんは。"
    return f"{opening}本日もよろしくお願いいたします。"


def _record(operation, employee, kind, **expected):
    """打刻を保存して成功の応答を返す。業務ルール違反は応答にして返す。"""

    try:
        result = record_clock_action(
            employee_id=employee.pk, kind=kind, operation_id=operation.operation_id,
            route=ClockEvent.Route.QR, id_card=operation.card, **expected,
        )
    except ClockActionError as exc:
        return _reject(operation, _reply("rejected", "打刻は記録されていません", str(exc)))
    operation.work_session = result.session
    _finish(operation, QrOperation.Status.RECORDED)
    label = "出勤" if kind == ClockEvent.Kind.CLOCK_IN else "退勤"
    moment = timezone.localtime(result.event.recorded_at)
    name = employee.last_name or employee.first_name
    call = f"{name}さん。" if name else ""
    return _reply(
        "recorded", f"{call}{label}を打刻しました。",
        f"{call}{_greeting(kind, moment)}",
        time=moment.strftime("%H:%M"),
    )


def _confirm_reply(operation, now):
    previous_day = operation.work_session.work_date < timezone.localtime(now).date()
    return _reply(
        "confirm", "退勤を記録しますか？",
        "前日以前の勤務を終了します。" if previous_day else "",
        seconds=CONFIRM_SECONDS,
    )


@sensitive_variables()
def _read(request, operation, token):
    if operation.status != QrOperation.Status.OPEN:
        return _finished()
    if not keys.reception_is_open():
        return _closed()
    now = timezone.now()
    reader = operation.reader
    if reader.blocked_until is not None:
        if now < reader.blocked_until:
            return _reply(
                "rejected", "読み取りを一時停止しています",
                "1分ほど待ってからやり直すか、通常ログインを利用してください。", status=429,
            )
        reader.blocked_until = None
        reader.unknown_times = []
        reader.save(update_fields=["blocked_until", "unknown_times"])

    if not keys.is_well_formed(token):
        return _reply("rejected", "この社員証では打刻できません", "社員証のQRを読み取ってください。", status=400)
    try:
        key = keys.load_key()
    except keys.KeyUnavailable:
        return _card_unusable()
    card = IDCard.objects.filter(token_digest=keys.token_digest(token, key)).first()
    if card is None:
        _register_unknown(reader, now)
        return _reject(operation, _card_unusable())

    employee = current_employee(card.employee_id)
    operation.card = card
    reply = _check_employee(request, employee, card, now)
    if reply is None:
        # 照合に成功したら、未登録値の回数を数え直す。
        reader.unknown_times = []
        reader.save(update_fields=["unknown_times"])
    if reply is not None:
        return _reject(operation, reply)

    session = _active_session(employee)
    if session is not None:
        if session.status == WorkSession.Status.ON_BREAK:
            return _reject(operation, _reply(
                "break", "休憩中です", "打刻は記録されていません。通常ログインで休憩を終了してください。",
            ))
        reply = _check_work_day(employee, session.work_date, now)
        if reply is not None:
            return _reject(operation, reply)
        operation.work_session = session
        operation.session_version = session.version
        operation.expires_at = now + timedelta(seconds=CONFIRM_SECONDS)
        _finish(operation, QrOperation.Status.CANDIDATE)
        return _confirm_reply(operation, now)

    today = timezone.localtime(now).date()
    if not is_employed_on(employee, today):
        return _reject(operation, _reply(
            "rejected", "在籍期間外のため打刻できません", "打刻は記録されていません。",
        ))
    if WorkSession.objects.filter(employee=employee, work_date=today, clock_in_at__isnull=False).exists():
        return _reject(operation, _reply(
            "rejected", "本日の勤務は終了しています", "打刻は記録されていません。",
        ))
    reply = _check_work_day(employee, today, now)
    if reply is not None:
        return _reject(operation, reply)
    return _record(operation, employee, ClockEvent.Kind.CLOCK_IN)


def _verify_candidate(request, operation, now):
    """延長・確定の直前に、候補と24章の条件をもう一度確認する。"""

    if operation.status != QrOperation.Status.CANDIDATE:
        return _finished()
    if now >= operation.expires_at:
        return _reject(operation, _reply(
            "rejected", "確認の期限が切れました",
            "退勤は記録されていません。読み取りからやり直してください。", status=409,
        ), status=QrOperation.Status.EXPIRED)
    if not keys.reception_is_open():
        return _reject(operation, _closed())
    employee = current_employee(operation.card.employee_id)
    reply = _check_employee(request, employee, operation.card, now)
    if reply is not None:
        return _reject(operation, reply)
    session = _active_session(employee)
    if (
        session is None
        or session.pk != operation.work_session_id
        or session.version != operation.session_version
        or session.status != WorkSession.Status.WORKING
    ):
        return _reject(operation, _reply(
            "rejected", "勤務の状態が変わりました",
            "退勤は記録されていません。通常ログインして打刻ホームで記録を確認してください。", status=409,
        ))
    reply = _check_work_day(employee, session.work_date, now)
    if reply is not None:
        return _reject(operation, reply)
    return None


def _extend(request, operation):
    now = timezone.now()
    reply = _verify_candidate(request, operation, now)
    if reply is not None:
        return reply
    operation.expires_at = now + timedelta(seconds=CONFIRM_SECONDS)
    operation.save(update_fields=["expires_at"])
    return _confirm_reply(operation, now)


def _confirm(request, operation):
    reply = _verify_candidate(request, operation, timezone.now())
    if reply is not None:
        return reply
    session = operation.work_session
    return _record(
        operation, current_employee(session.employee_id), ClockEvent.Kind.CLOCK_OUT,
        expected_work_date=session.work_date,
        expected_session_id=session.pk,
        expected_version=operation.session_version,
    )


def _cancel(request, operation):
    if operation.status in (QrOperation.Status.OPEN, QrOperation.Status.CANDIDATE):
        _finish(operation, QrOperation.Status.CANCELLED)
    if operation.status == QrOperation.Status.RECORDED:
        return _finished()
    return _reply("cancelled", "読み取りを中止しました", "打刻は記録されていません。")
