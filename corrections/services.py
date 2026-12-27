from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from attendance.models import BreakInterval, MonthlyClosing, WorkSession
from attendance.validation import is_employed_on, overlapping_sessions
from auditlog.models import AuditLog
from corrections.models import CorrectionRequest
from notifications.services import notify_correction_submitted


class CorrectionError(Exception):
    """修正申請の業務ルール違反。"""


def _parse_datetime(value):
    if value is None:
        return None

    if not isinstance(value, str):
        raise CorrectionError("日時のデータ形式が不正です。")

    parsed = parse_datetime(value)

    if parsed is None or timezone.is_naive(parsed):
        raise CorrectionError("日時のデータ形式が不正です。")

    return parsed


def _iso(value):
    """秒まで保持した日本時間のISO形式。"""

    if value is None:
        return None

    return timezone.localtime(value).isoformat(timespec="seconds")


def make_proposal(form, break_formset, current=None):
    """検証済みフォームを修正案JSONへ変換する。

    current（current_values の結果）を渡すと、操作が「変更しない」の対象は
    入力欄の値ではなく現在の有効値をそのまま使う（画面 07）。
    """

    current = current or {}
    current_breaks = current.get("breaks") or []
    breaks = []

    for index, entry in enumerate(break_formset.forms):
        data = entry.cleaned_data

        if not data or data.get("DELETE"):
            continue

        if current and data.get("op") == "keep" and index < len(current_breaks):
            breaks.append(dict(current_breaks[index]))
            continue

        start = data.get("started_at")
        end = data.get("ended_at")

        if start is None and end is None:
            continue

        breaks.append({"started_at": _iso(start), "ended_at": _iso(end)})

    values = {}

    for name in ("clock_in", "clock_out"):
        field = f"{name}_at"

        if current and form.cleaned_data.get(f"{name}_op") == "keep":
            values[field] = current.get(field)
        else:
            values[field] = _iso(form.cleaned_data[field])

    return {
        "clock_in_at": values["clock_in_at"],
        "clock_out_at": values["clock_out_at"],
        "breaks": breaks,
    }


def _parse_breaks(items, work_start, work_end):
    """休憩の一覧を検証し、（開始, 終了）を時刻の早い順に並べて返す。"""

    if not isinstance(items, list) or len(items) > 20:
        raise CorrectionError("休憩の登録件数が不正です。")

    breaks = []
    for item in items:
        if not isinstance(item, dict) or set(item) != {"started_at", "ended_at"}:
            raise CorrectionError("休憩情報の形式が不正です。")

        start = _parse_datetime(item["started_at"])
        end = _parse_datetime(item["ended_at"])

        if start is None or end is None:
            raise CorrectionError("休憩の開始・終了は両方必要です。")
        if work_start is None:
            raise CorrectionError("休憩の登録には出勤日時が必要です。")
        if end <= start:
            raise CorrectionError("休憩終了は開始より後にしてください。")
        breaks.append((start, end))

    breaks.sort()

    # 出勤 → 休憩1 → 休憩2 → … → 退勤 の順に並び、重ならないことを確認する。
    previous_end = work_start
    for start, end in breaks:
        if start < previous_end:
            raise CorrectionError("休憩時間が重複しています。")
        if work_end is not None and end > work_end:
            raise CorrectionError("休憩は退勤日時以前にしてください。")
        previous_end = end

    return breaks


def validate_proposal(proposal, work_day, now=None):
    """修正案全体の日時と休憩の整合性を検証し、形式をそろえた修正案を返す。"""

    now = now or timezone.now()

    if not isinstance(proposal, dict):
        raise CorrectionError("修正案の形式が不正です。")

    if set(proposal) != {"clock_in_at", "clock_out_at", "breaks"}:
        raise CorrectionError("修正案に不正な項目があります。")

    start = _parse_datetime(proposal["clock_in_at"])
    end = _parse_datetime(proposal["clock_out_at"])

    if end is not None and start is None:
        raise CorrectionError("退勤を設定するには出勤日時が必要です。")

    if start is not None and end is not None and end < start:
        raise CorrectionError("退勤日時は出勤日時以降にしてください。")

    breaks = _parse_breaks(proposal["breaks"], start, end)

    all_times = [start, end]
    for break_start, break_end in breaks:
        all_times += [break_start, break_end]
    if any(value is not None and value > now for value in all_times):
        raise CorrectionError("未来の日時は申請できません。")

    return {
        "clock_in_at": _iso(start),
        "clock_out_at": _iso(end),
        "breaks": [
            {"started_at": _iso(break_start), "ended_at": _iso(break_end)}
            for break_start, break_end in breaks
        ],
    }


def proposal_work_day(proposal, original_day):
    start = _parse_datetime(proposal["clock_in_at"])
    return timezone.localtime(start).date() if start is not None else original_day


def pending_for_day(employee, work_day):
    for correction in CorrectionRequest.objects.filter(
        employee=employee, status=CorrectionRequest.Status.PENDING
    ):
        try:
            target_day = proposal_work_day(correction.proposal, correction.work_date)
        except (KeyError, CorrectionError):
            target_day = correction.work_date
        if work_day in (correction.work_date, target_day):
            return True
    return False


def correction_work_days(work_date, proposal):
    """申請が関係する勤務日（移動元と移動先）。移動しない申請は1日。"""

    try:
        target_day = proposal_work_day(proposal, work_date)
    except (KeyError, TypeError, CorrectionError):
        target_day = work_date
    return {work_date, target_day}


def _same_month(day, target_month):
    return day.year == target_month.year and day.month == target_month.month


def pending_corrections_by_employee(employee_ids, target_month):
    """対象月の勤務日が関係する審査中申請を社員別に返す。

    07章：月をまたぐ勤務日の移動申請は両月に数える（月次確定の停止条件と同じ判定）。
    戻り値は {社員ID: [申請ID, ...]}（申請日時の新しい順）。
    """

    result = {}
    rows = (
        CorrectionRequest.objects.filter(
            employee_id__in=employee_ids, status=CorrectionRequest.Status.PENDING
        )
        .order_by("-created_at", "-pk")
        .values_list("pk", "employee_id", "work_date", "proposal")
    )
    for pk, employee_id, work_date, proposal in rows:
        if any(_same_month(day, target_month) for day in correction_work_days(work_date, proposal)):
            result.setdefault(employee_id, []).append(pk)
    return result


def correction_ids_touching_month(queryset, target_month):
    """queryset のうち、移動元・移動先のいずれかが対象月にある申請ID。"""

    return [
        pk
        for pk, work_date, proposal in queryset.values_list("pk", "work_date", "proposal")
        if any(_same_month(day, target_month) for day in correction_work_days(work_date, proposal))
    ]


def pending_for_month(employee, target_month):
    return bool(pending_corrections_by_employee([employee.pk], target_month))


def current_values(session):
    """現在の有効値を修正案と同じ形式で取得。"""

    if session is None:
        return {"clock_in_at": None, "clock_out_at": None, "breaks": []}

    breaks = BreakInterval.objects.filter(work_session=session).order_by("started_at", "pk")

    return {
        "clock_in_at": _iso(session.clock_in_at),
        "clock_out_at": _iso(session.clock_out_at),
        "breaks": [
            {"started_at": _iso(item.started_at), "ended_at": _iso(item.ended_at)}
            for item in breaks
        ],
    }


def submitted_values(correction):
    """申請を提出した時点の有効値（A02 の「申請時の値」）。

    承認・訂正後も当時の値と比べられるよう、提出時の操作履歴から取得する。
    履歴のない旧データは None を返す。
    """

    return (
        AuditLog.objects.filter(
            action=AuditLog.Action.CORRECTION_SUBMIT,
            target_model="CorrectionRequest",
            target_id=str(correction.pk),
        )
        .values_list("before_data", flat=True)
        .first()
        or None
    )


def is_month_finalized(employee, work_day):
    """対象勤務月が確定済みか確認。"""

    return MonthlyClosing.objects.filter(
        employee=employee,
        target_month=work_day.replace(day=1),
        status=MonthlyClosing.Status.FINALIZED,
    ).exists()


def _check_proxy_request(actor, employee, proxy_reason, evidence):
    """代理申請は、有効な業務管理者が停止中の社員について行う場合だけ受け付ける。"""

    if (
        employee.is_active
        or employee.is_staff
        or employee.is_superuser
        or not actor.is_active
        or not actor.is_business_admin
    ):
        raise CorrectionError("停止中社員の代理申請権限がありません。")

    if not 1 <= len(proxy_reason) <= 1000 or not 1 <= len(evidence) <= 1000:
        raise CorrectionError(
            "本人申請ができない理由と確認資料を各1000文字以内で入力してください。"
        )


def _check_proposed_work(employee, session, work_day, proposal):
    """修正後の勤務が、確定済みの月・別の勤務・在籍期間と矛盾しないかを確認する。"""

    start = _parse_datetime(proposal["clock_in_at"])
    end = _parse_datetime(proposal["clock_out_at"])
    target_day = proposal_work_day(proposal, work_day)

    if target_day != work_day:
        if is_month_finalized(employee, target_day):
            raise CorrectionError("移動先の勤務月は確定済みです。")
        destination = WorkSession.objects.filter(employee=employee, work_date=target_day).first()
        if destination and destination.status != WorkSession.Status.NO_RECORD:
            raise CorrectionError("移動先に有効な勤務があります。")

    if start is not None:
        if not is_employed_on(employee, target_day):
            raise CorrectionError("在籍期間外の勤務は申請できません。")
        if overlapping_sessions(
            employee, start, end, exclude_session_id=session.pk if session else None
        ):
            raise CorrectionError("別の勤務と時間が重複しています。")

    if pending_for_day(employee, work_day) or pending_for_day(employee, target_day):
        raise CorrectionError("関係する勤務日に審査中の申請があります。")


@transaction.atomic
def submit_correction(
    *,
    employee_id,
    work_day,
    expected_version,
    proposal,
    reason,
    actor_id=None,
    proxy_reason="",
    evidence="",
):
    """原記録を変更せずに修正申請を登録する。

    actor_id を指定すると、その管理者による代理申請になる。
    """

    # ---- 申請できる人かどうか ----

    # 打刻処理と同じく、最初に対象社員をロックする。
    employees = get_user_model().objects.select_for_update()
    employee = employees.get(pk=employee_id)
    actor = employee if actor_id is None else employees.get(pk=actor_id)

    is_proxy = actor.pk != employee.pk
    if is_proxy:
        proxy_reason = proxy_reason.strip()
        evidence = evidence.strip()
        _check_proxy_request(actor, employee, proxy_reason, evidence)
    else:
        proxy_reason = evidence = ""
        if not employee.is_active:
            raise CorrectionError("無効なアカウントです。")

    # ---- 申請できる勤務日かどうか ----

    if work_day > timezone.localdate():
        raise CorrectionError("未来の勤務日は申請できません。")

    if is_month_finalized(employee, work_day):
        raise CorrectionError("確定済みの勤務月は修正申請できません。")

    session = (
        WorkSession.objects.select_for_update()
        .filter(employee=employee, work_date=work_day)
        .first()
    )
    if (session.version if session else 0) != expected_version:
        raise CorrectionError("勤務記録が変更されました。内容を確認し直してください。")

    requests_for_day = CorrectionRequest.objects.filter(employee=employee, work_date=work_day)
    if session and requests_for_day.filter(status=CorrectionRequest.Status.PENDING).exists():
        raise CorrectionError("この勤務には審査中の申請があります。")

    # ---- 申請の内容が正しいかどうか ----

    proposal = validate_proposal(proposal, work_day)
    _check_proposed_work(employee, session, work_day, proposal)

    before = current_values(session)
    if proposal == before:
        raise CorrectionError("現在の勤務記録から変更がありません。")

    reason = reason.strip()
    if not 1 <= len(reason) <= 500:
        raise CorrectionError("申請理由は1〜500文字で入力してください。")

    # ---- 保存・操作履歴・通知 ----

    original_version = session.version if session else None
    # 差戻し・取下げの後の再申請は、直前の申請と関連付ける。
    previous_request = (
        requests_for_day.filter(
            status__in=[CorrectionRequest.Status.RETURNED, CorrectionRequest.Status.WITHDRAWN]
        )
        .order_by("-created_at", "-pk")
        .first()
    )

    correction = CorrectionRequest.objects.create(
        work_session=session,
        employee=employee,
        work_date=work_day,
        related_request=previous_request,
        requested_by=actor,
        original_version=original_version,
        proposal=proposal,
        reason=reason,
        is_proxy=is_proxy,
        proxy_reason=proxy_reason,
        evidence=evidence,
        status=CorrectionRequest.Status.PENDING,
    )

    AuditLog.objects.create(
        actor=actor,
        target_employee=employee,
        action=AuditLog.Action.CORRECTION_SUBMIT,
        target_model="CorrectionRequest",
        target_id=str(correction.pk),
        before_data=before,
        after_data={"status": CorrectionRequest.Status.PENDING, "proposal": proposal},
        reason=reason,
        details={
            "work_date": work_day.isoformat(),
            "original_version": original_version,
            "related_request_id": previous_request.pk if previous_request else None,
            "target_work_date": proposal_work_day(proposal, work_day).isoformat(),
            "is_proxy": is_proxy,
            "proxy_reason": proxy_reason,
            "evidence": evidence,
        },
    )

    notify_correction_submitted(correction)

    return correction


def _check_withdrawable(actor, employee, correction, reason):
    """取り下げてよい申請・操作者かどうかを確認する（07章）。"""

    if correction.status != CorrectionRequest.Status.PENDING:
        raise CorrectionError("審査中の申請だけ取り下げできます。")

    if not correction.is_proxy:
        if actor.pk != employee.pk or correction.requested_by_id != actor.pk:
            raise CorrectionError("本人の申請だけを取り下げられます。")
    else:
        if not actor.is_business_admin or actor.pk == employee.pk:
            raise CorrectionError("代理申請の取下げ権限がありません。")
        author = correction.requested_by
        if author.is_active and author.is_business_admin:
            if actor.pk != author.pk:
                raise CorrectionError("有効な申請者本人だけが取り下げられます。")
        elif actor.pk == author.pk:
            raise CorrectionError("管理権限が失効しています。")
        elif not 1 <= len(reason) <= 500:
            raise CorrectionError("代理申請者が失効した場合は取下げ理由が必要です。")

    if is_month_finalized(employee, correction.work_date):
        raise CorrectionError("確定済みの月は変更できません。")


@transaction.atomic
def withdraw_correction(*, employee_id, request_id, reason=""):
    """審査中の申請を取り下げる（07章）。

    通常申請は利用中の本人、代理申請は有効な管理者である作成者が取り下げる。
    代理申請者が失効している場合だけ、対象社員・作成者以外の有効な管理者が理由付きで取り下げられる。
    """

    Employee = get_user_model()

    actor = Employee.objects.select_for_update().get(pk=employee_id)

    if not actor.is_active:
        raise CorrectionError("無効なアカウントです。")

    correction = CorrectionRequest.objects.filter(pk=request_id).first()

    if correction is None:
        raise CorrectionError("対象の申請が見つかりません。")

    employee = Employee.objects.select_for_update().get(pk=correction.employee_id)

    # ロック順序を打刻・申請処理と揃える
    if correction.work_session_id:
        WorkSession.objects.select_for_update().get(pk=correction.work_session_id)

    correction = CorrectionRequest.objects.select_for_update().get(pk=correction.pk)

    reason = reason.strip()
    _check_withdrawable(actor, employee, correction, reason)

    correction.status = CorrectionRequest.Status.WITHDRAWN
    correction.withdrawn_at = timezone.now()
    correction.withdrawn_by = actor
    correction.withdraw_reason = reason if correction.is_proxy else ""

    correction.save(
        update_fields=["status", "withdrawn_at", "withdrawn_by", "withdraw_reason", "updated_at"]
    )

    AuditLog.objects.create(
        actor=actor,
        target_employee=employee,
        action=AuditLog.Action.CORRECTION_WITHDRAW,
        target_model="CorrectionRequest",
        target_id=str(correction.pk),
        before_data={"status": CorrectionRequest.Status.PENDING},
        after_data={"status": CorrectionRequest.Status.WITHDRAWN},
        reason=reason or ("代理申請の取下げ" if correction.is_proxy else "本人による取下げ"),
        details={"work_date": correction.work_date.isoformat()},
    )

    return correction
