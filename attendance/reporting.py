import calendar
from dataclasses import dataclass, field, replace
from datetime import date, datetime

from django.db.models import Prefetch
from django.utils import timezone

from corrections.models import CorrectionRequest

from .models import BreakInterval, ClockEvent, MonthlyClosing, WorkSession
from .validation import is_employed_on

WEEKDAYS = ("月", "火", "水", "木", "金", "土", "日")


# ----------------------------------------
# 表示の共通処理
# ----------------------------------------


def format_duration(seconds):
    """秒を○時間○分に変換する。"""
    minutes = int(seconds) // 60
    hours, remainder = divmod(minutes, 60)
    return f"{hours}時間{remainder:02d}分"


def format_day(day):
    """日付を10/27（火）の形式にする。"""
    return f"{day.month}/{day.day}（{WEEKDAYS[day.weekday()]}）"


def format_datetime(value):
    """日時を日本時間の文字列に変換する。"""
    if value is None:
        return "未記録"

    return timezone.localtime(value).strftime("%Y/%m/%d %H:%M")


def format_clock(value, work_day):
    """日付またぎの場合は月日も表示する。"""
    if value is None:
        return "—"

    local = timezone.localtime(value)

    if local.date() != work_day:
        return local.strftime("%m/%d %H:%M")

    return local.strftime("%H:%M")


# ----------------------------------------
# 勤務時間計算
# ----------------------------------------


@dataclass
class DurationResult:
    complete: bool
    work_seconds: int | None = None
    break_seconds: int | None = None


def calculate_duration(session, breaks):
    """実働・休憩時間を秒単位で計算する。"""

    if session is None:
        return DurationResult(False)

    if session.status != WorkSession.Status.COMPLETED:
        return DurationResult(False)

    start = session.clock_in_at
    end = session.clock_out_at

    if start is None or end is None or end < start:
        return DurationResult(False)

    # 勤務日が出勤した日の日本日付であること
    if timezone.localtime(start).date() != session.work_date:
        return DurationResult(False)

    total_break = 0
    previous_end = start

    for item in sorted(breaks, key=lambda value: value.started_at):
        if item.ended_at is None:
            return DurationResult(False)

        if item.started_at < previous_end:
            return DurationResult(False)

        if item.ended_at <= item.started_at:
            return DurationResult(False)

        if item.ended_at > end:
            return DurationResult(False)

        total_break += int((item.ended_at - item.started_at).total_seconds())

        previous_end = item.ended_at

    work_seconds = int((end - start).total_seconds()) - total_break

    if work_seconds < 0:
        return DurationResult(False)

    return DurationResult(complete=True, work_seconds=work_seconds, break_seconds=total_break)


def get_breaks(session):
    """勤務に関連する休憩を取得する。"""
    if session is None:
        return []

    if hasattr(session, "report_breaks"):
        return session.report_breaks

    return list(session.break_intervals.order_by("started_at", "pk"))


def get_corrections(session, employee=None, work_day=None):
    """勤務に関連する申請履歴を取得する。"""
    if employee is not None and work_day is not None:
        return list(
            CorrectionRequest.objects.filter(employee=employee, work_date=work_day).order_by(
                "-created_at", "-pk"
            )
        )
    if session is None:
        return []

    if hasattr(session, "report_corrections"):
        return session.report_corrections

    return list(session.correction_requests.order_by("-created_at", "-pk"))


def get_work_queryset(employee):
    """本人の勤務と関連情報をまとめて取得する。"""

    return WorkSession.objects.filter(employee=employee).prefetch_related(
        Prefetch(
            "break_intervals",
            queryset=BreakInterval.objects.order_by("started_at", "pk"),
            to_attr="report_breaks",
        ),
        Prefetch(
            "correction_requests",
            queryset=CorrectionRequest.objects.order_by("-created_at", "-pk"),
            to_attr="report_corrections",
        ),
    )


# ----------------------------------------
# 日別の表示情報
# ----------------------------------------


@dataclass
class DailyRow:
    day: date
    day_label: str

    clock_in: str
    clock_out: str
    work_display: str
    break_display: str

    work_seconds: int | None
    break_seconds: int | None

    record_key: str
    record_label: str

    correction_key: str
    correction_label: str

    closing_key: str
    closing_label: str

    has_pending: bool

    # 最新の修正申請（A04 から申請の詳細と差戻し理由を開くため）
    correction_id: int | None = None


OUT_OF_EMPLOYMENT_KEY = "out_of_employment"
OUT_OF_EMPLOYMENT_LABEL = "在籍対象外"


def mark_out_of_employment(row):
    """在籍期間外で記録がない日を「在籍対象外」として表示する行に置き換える。"""

    return replace(
        row,
        clock_in="—",
        clock_out="—",
        work_display="—",
        break_display="—",
        work_seconds=None,
        break_seconds=None,
        record_key=OUT_OF_EMPLOYMENT_KEY,
        record_label=OUT_OF_EMPLOYMENT_LABEL,
    )


def build_daily_row(day, session, is_finalized=False, corrections=None):
    """1日分の勤怠表示データを生成する。"""

    breaks = get_breaks(session)
    corrections = get_corrections(session) if corrections is None else corrections

    duration = calculate_duration(session, breaks)

    if session is None:
        no_record = True
    else:
        no_record = (
            session.status == WorkSession.Status.NO_RECORD
            and session.clock_in_at is None
            and session.clock_out_at is None
            and not breaks
        )

    if no_record:
        record_key = "no_record"
        record_label = "記録なし"

    elif duration.complete:
        record_key = "recorded"
        record_label = "記録済み"

    else:
        record_key = "incomplete"
        record_label = "未完了"

    latest = corrections[0] if corrections else None

    if latest:
        correction_key = latest.status
        correction_label = latest.get_status_display()
    else:
        correction_key = "none"
        correction_label = "なし"

    has_pending = any(item.status == CorrectionRequest.Status.PENDING for item in corrections)

    if duration.complete:
        work_display = format_duration(duration.work_seconds)
        break_display = format_duration(duration.break_seconds)
    else:
        work_display = "—"
        break_display = "—"

    return DailyRow(
        day=day,
        day_label=format_day(day),
        clock_in=(format_clock(session.clock_in_at, day) if session else "—"),
        clock_out=(format_clock(session.clock_out_at, day) if session else "—"),
        work_display=work_display,
        break_display=break_display,
        work_seconds=(duration.work_seconds if duration.complete else None),
        break_seconds=(duration.break_seconds if duration.complete else None),
        record_key=record_key,
        record_label=record_label,
        correction_key=correction_key,
        correction_label=correction_label,
        closing_key=("finalized" if is_finalized else "open"),
        closing_label=("確定済み" if is_finalized else "未確定"),
        has_pending=has_pending,
        correction_id=latest.pk if latest else None,
    )


# ----------------------------------------
# 月次集計
# ----------------------------------------


@dataclass
class MonthlyReport:
    month: date
    month_label: str
    month_query: str

    rows: list[DailyRow]

    total_work_seconds: int
    total_break_seconds: int

    work_display: str
    break_display: str

    incomplete_count: int
    pending_count: int

    is_finalized: bool
    closing_label: str

    previous_month: str | None
    next_month: str | None


def adjacent_month(month, offset):
    """前月・翌月をYYYY-MMで返す。"""

    index = month.year * 12 + month.month - 1 + offset

    year, zero_month = divmod(index, 12)

    if not 1 <= year <= 9999:
        return None

    return f"{year:04d}-{zero_month + 1:02d}"


def _corrections_by_day(employee, first_day, last_day):
    """期間内の修正申請を {勤務日: [新しい順の申請]} で返す。"""

    result = {}
    corrections = CorrectionRequest.objects.filter(
        employee=employee, work_date__range=(first_day, last_day)
    ).order_by("-created_at", "-pk")
    for correction in corrections:
        result.setdefault(correction.work_date, []).append(correction)
    return result


def _frozen_row(row, data):
    """1日分の表示内容を、確定した時点の値（data）に置き換える。"""

    if data is None:
        # 確定版は在籍期間内の日だけを持つ。それ以外の日は在籍対象外として表示する。
        return mark_out_of_employment(row)

    def clock(field):
        value = datetime.fromisoformat(data[field]) if data[field] else None
        return format_clock(value, row.day)

    def duration(seconds):
        return "—" if seconds is None else format_duration(seconds)

    return replace(
        row,
        clock_in=clock("clock_in_at"),
        clock_out=clock("clock_out_at"),
        work_seconds=data["work_seconds"],
        break_seconds=data["break_seconds"],
        work_display=duration(data["work_seconds"]),
        break_display=duration(data["break_seconds"]),
        record_key="no_record" if data["work_seconds"] is None else "recorded",
        record_label=data["record_state"],
    )


def build_monthly_report(employee, target_month):
    """対象月全体の勤怠集計を作成する。

    確定済みの月は、現在の勤務データではなく、確定した時点の記録（スナップショット）を使う。
    """

    first_day = target_month.replace(day=1)
    day_count = calendar.monthrange(first_day.year, first_day.month)[1]
    last_day = first_day.replace(day=day_count)

    # 日ごとに SQL を実行しないよう、1か月分をまとめて読む。
    sessions = {
        session.work_date: session
        for session in get_work_queryset(employee).filter(work_date__range=(first_day, last_day))
    }
    corrections = _corrections_by_day(employee, first_day, last_day)

    closing = MonthlyClosing.objects.filter(employee=employee, target_month=first_day).first()
    is_finalized = closing is not None and closing.status == MonthlyClosing.Status.FINALIZED

    # 04章：選んだ月の1日から月末まで、日付の昇順で1日1行
    rows = []
    for number in range(1, day_count + 1):
        day = first_day.replace(day=number)
        row = build_daily_row(
            day, sessions.get(day), is_finalized, corrections=corrections.get(day, [])
        )
        # 04章：「記録なし」と「在籍対象外」を区別する。
        # 期間外の旧勤務は訂正用に参照できるよう、記録がある日はそのまま表示する。
        if row.record_key == "no_record" and not is_employed_on(employee, day):
            row = mark_out_of_employment(row)
        rows.append(row)

    if is_finalized and closing.snapshot:
        snapshot = closing.snapshot
        daily = {item["day"]: item for item in snapshot["daily"]}
        rows = [_frozen_row(row, daily.get(row.day.isoformat())) for row in rows]
        work_seconds = snapshot["work_seconds"]
        break_seconds = snapshot["break_seconds"]
        incomplete_count = snapshot["incomplete_count"]
        pending_count = 0
    else:
        recorded = [row for row in rows if row.record_key == "recorded"]
        work_seconds = sum(row.work_seconds for row in recorded)
        break_seconds = sum(row.break_seconds for row in recorded)
        incomplete_count = sum(row.record_key == "incomplete" for row in rows)
        pending_count = sum(row.has_pending for row in rows)

    return MonthlyReport(
        month=first_day,
        month_label=f"{first_day.year}年{first_day.month}月",
        month_query=first_day.strftime("%Y-%m"),
        rows=rows,
        total_work_seconds=work_seconds,
        total_break_seconds=break_seconds,
        # 完了した勤務がない月の合計は「—」ではなく0時間と表示する。
        work_display=format_duration(work_seconds),
        break_display=format_duration(break_seconds),
        incomplete_count=incomplete_count,
        pending_count=pending_count,
        is_finalized=is_finalized,
        closing_label="確定済み" if is_finalized else "未確定",
        previous_month=adjacent_month(first_day, -1),
        next_month=adjacent_month(first_day, 1),
    )


def get_daily_session(employee, work_day):
    """本人の指定日の勤務を取得する。"""

    return get_work_queryset(employee).filter(work_date=work_day).first()


# ----------------------------------------
# 複数社員の完了・未完了（A01）
# ----------------------------------------


@dataclass
class WorkDayCounts:
    completed: int = 0
    incomplete_days: list[date] = field(default_factory=list)


def count_work_days(employee_ids, first_day, next_first_day):
    """社員別に、有効な完了勤務の日数と未完了の勤務日を返す（{社員ID: WorkDayCounts}）。

    退勤済みでも日時の逆転や休憩の重複がある勤務は未完了とする（06章）。
    月次詳細（A04）と同じ calculate_duration で判定し、一覧と詳細の件数をそろえる。
    """

    # 全社員・1か月分を読むため、判定に使う列だけを取得する（一覧の表示を遅くしない）。
    sessions = (
        WorkSession.objects.filter(
            employee_id__in=employee_ids, work_date__gte=first_day, work_date__lt=next_first_day
        )
        .exclude(status=WorkSession.Status.NO_RECORD)
        .order_by("work_date")
        .values_list(
            "pk", "employee_id", "work_date", "status", "clock_in_at", "clock_out_at", named=True
        )
    )
    breaks = {}
    for item in (
        BreakInterval.objects.filter(
            work_session__employee_id__in=employee_ids,
            work_session__work_date__gte=first_day,
            work_session__work_date__lt=next_first_day,
        )
        .order_by()
        .values_list("work_session_id", "started_at", "ended_at", named=True)
    ):
        breaks.setdefault(item.work_session_id, []).append(item)

    result = {}
    for session in sessions:
        counts = result.setdefault(session.employee_id, WorkDayCounts())
        if calculate_duration(session, breaks.get(session.pk, [])).complete:
            counts.completed += 1
        else:
            counts.incomplete_days.append(session.work_date)
    return result


# ----------------------------------------
# 原打刻と現在の有効値
# ----------------------------------------


@dataclass
class ComparisonRow:
    label: str
    original: str
    effective: str


def build_comparison_rows(session, breaks, events):
    """原打刻と現在の有効値を比較する。"""

    raw_in = []
    raw_out = []
    raw_break_starts = []
    raw_break_ends = []

    for event in events:
        if event.kind == ClockEvent.Kind.CLOCK_IN:
            raw_in.append(event.recorded_at)

        elif event.kind == ClockEvent.Kind.CLOCK_OUT:
            raw_out.append(event.recorded_at)

        elif event.kind == ClockEvent.Kind.BREAK_START:
            raw_break_starts.append(event.recorded_at)

        elif event.kind == ClockEvent.Kind.BREAK_END:
            raw_break_ends.append(event.recorded_at)

    def first(items):
        return items[0] if items else None

    rows = [
        ComparisonRow(
            label="出勤",
            original=format_datetime(first(raw_in)),
            effective=format_datetime(session.clock_in_at if session else None),
        )
    ]

    count = max(len(raw_break_starts), len(raw_break_ends), len(breaks))

    for index in range(count):
        current = breaks[index] if index < len(breaks) else None

        raw_start = raw_break_starts[index] if index < len(raw_break_starts) else None
        raw_end = raw_break_ends[index] if index < len(raw_break_ends) else None

        rows.append(
            ComparisonRow(
                f"休憩{index + 1}開始",
                format_datetime(raw_start),
                format_datetime(current.started_at if current else None),
            )
        )

        rows.append(
            ComparisonRow(
                f"休憩{index + 1}終了",
                format_datetime(raw_end),
                format_datetime(current.ended_at if current else None),
            )
        )

    rows.append(
        ComparisonRow(
            label="退勤",
            original=format_datetime(first(raw_out)),
            effective=format_datetime(session.clock_out_at if session else None),
        )
    )

    return rows
