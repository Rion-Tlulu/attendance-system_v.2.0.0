"""AI勤怠分析の集計（要件定義書 28章）。

勤怠の計算は Django だけで行う。AI には計算させず、ここで作った値を画面とAIの両方で使う。
社員・月ごとに、確定中は現行の確定版、それ以外は現在の有効値を使う（申請中の修正案は含めない）。
"""

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from fractions import Fraction

from django.contrib.auth import get_user_model
from django.utils import timezone
from django.utils.crypto import salted_hmac

from attendance.models import BreakInterval, MonthlyClosing, WorkSession
from attendance.reporting import adjacent_month, calculate_duration
from attendance.validation import employed_during_month
from management.export_batches import frozen_dates

SCOPE_SELF = "self"
SCOPE_ALL = "all"
SCOPE_INDIVIDUAL = "individual"


# ----------------------------------------
# 表示の共通処理
# ----------------------------------------


def duration_text(seconds):
    """秒を「1,350時間」「7時間30分」の形にする。分未満は表示するときだけ切り捨てる。"""

    if 0 < seconds < 60:
        return "1分未満"
    hours, minutes = divmod(int(seconds) // 60, 60)
    if not minutes:
        return f"{hours:,}時間"
    if not hours:
        return f"{minutes}分"
    return f"{hours:,}時間{minutes}分"


def direction(current, previous):
    if current > previous:
        return "up"
    if current < previous:
        return "down"
    return "same"


# ----------------------------------------
# 1か月分の集計
# ----------------------------------------


@dataclass
class MonthTotals:
    month: date
    people: int = 0
    finalized_people: int = 0
    work_seconds: int = 0
    break_seconds: int = 0
    completed_days: int = 0
    incomplete_count: int = 0
    incomplete_people: int = 0
    # 集計に使った版。分析の前後で変わっていないことを確かめる。
    versions: list = field(default_factory=list)

    @property
    def label(self):
        return f"{self.month.month}月"

    @property
    def average_seconds(self):
        """1日平均（実働秒合計÷完了勤務の延べ日数）。分母が0なら None。"""

        if not self.completed_days:
            return None
        return Fraction(self.work_seconds, self.completed_days)

    @property
    def unfinalized_people(self):
        return self.people - self.finalized_people

    @property
    def is_finalized(self):
        return bool(self.people) and not self.unfinalized_people

    @property
    def has_records(self):
        return bool(self.completed_days or self.incomplete_count)


def _next_month(month):
    return date(month.year + month.month // 12, month.month % 12 + 1, 1)


def _add_finalized(totals, employee, closing):
    snapshot = closing.snapshot or {}
    totals.finalized_people += 1
    totals.work_seconds += snapshot.get("work_seconds", 0)
    totals.break_seconds += snapshot.get("break_seconds", 0)
    totals.completed_days += snapshot.get("recorded_days", 0)
    incomplete = snapshot.get("incomplete_count", 0)
    totals.incomplete_count += incomplete
    totals.incomplete_people += bool(incomplete)
    totals.versions.append(["closing", employee.pk, closing.pk, closing.version])


def _add_effective(totals, employee, closing, sessions, breaks):
    """現在の有効値を加える。完了・未完了の基準は月次詳細（A04）と同じ。"""

    totals.versions.append(["effective", employee.pk, closing.version if closing else 0])
    incomplete = 0
    for session in sessions:
        totals.versions.append(
            [session.pk, session.version, session.status, session.updated_at.isoformat()]
        )
        if session.status == WorkSession.Status.NO_RECORD:
            continue
        duration = calculate_duration(session, breaks.get(session.pk, []))
        if duration.complete:
            totals.completed_days += 1
            totals.work_seconds += duration.work_seconds
            totals.break_seconds += duration.break_seconds
        else:
            incomplete += 1
    totals.incomplete_count += incomplete
    totals.incomplete_people += bool(incomplete)


def _is_target(employee, month, closing):
    """対象月に在籍日があるか。確定中は確定版、それ以外は現在の在籍日で判定する。"""

    if closing is None or closing.status != MonthlyClosing.Status.FINALIZED:
        return employed_during_month(employee, month)
    hire_date, leave_date = frozen_dates(closing.snapshot or {})
    return (hire_date is None or hire_date < _next_month(month)) and (
        leave_date is None or leave_date >= month
    )


def month_totals(employees, month):
    """employees（在籍情報を読み込んだ社員）の1か月分を合計する。社員ごとの SQL は実行しない。"""

    totals = MonthTotals(month=month)
    period = {"work_date__gte": month, "work_date__lt": _next_month(month)}
    ids = [employee.pk for employee in employees]

    closings = {
        closing.employee_id: closing
        for closing in MonthlyClosing.objects.filter(employee_id__in=ids, target_month=month)
    }
    sessions = {}
    for session in WorkSession.objects.filter(employee_id__in=ids, **period).order_by("pk"):
        sessions.setdefault(session.employee_id, []).append(session)
    breaks = {}
    for item in BreakInterval.objects.filter(
        work_session__employee_id__in=ids,
        **{f"work_session__{name}": value for name, value in period.items()},
    ):
        breaks.setdefault(item.work_session_id, []).append(item)

    for employee in employees:
        closing = closings.get(employee.pk)
        if not _is_target(employee, month, closing):
            continue
        totals.people += 1
        if closing is not None and closing.status == MonthlyClosing.Status.FINALIZED:
            _add_finalized(totals, employee, closing)
        else:
            _add_effective(totals, employee, closing, sessions.get(employee.pk, []), breaks)
    return totals


# ----------------------------------------
# 選択月と前月の比較
# ----------------------------------------


@dataclass
class SummaryRow:
    key: str
    label: str
    current: str
    previous: str
    difference: str
    # 前月との増減（up / down / same）。比べられない場合は None。
    direction: str | None = None


@dataclass
class Summary:
    scope: str
    current: MonthTotals
    previous: MonthTotals | None
    in_progress: bool
    generated_at: datetime
    rows: list[SummaryRow]
    token: str

    @property
    def shows_difference(self):
        """前月差の列を出すか。当月は途中経過のため出さない。"""

        return not self.in_progress

    @property
    def lacks_comparison(self):
        """前月に比べられる記録がなく、差を1つも示せない場合。"""

        return self.shows_difference and not any(row.direction for row in self.rows)

    @property
    def blocked_reason(self):
        """AI を呼び出さない理由。呼び出せる場合は空文字。"""

        if not self.current.people:
            if self.scope == SCOPE_ALL:
                return f"{self.current.label}に在籍日がある社員がいません。"
            return f"{self.current.label}に在籍日がないため、分析する勤怠がありません。"
        if not self.current.has_records:
            return f"{self.current.label}の勤務記録がないため、分析できません。"
        if not self.current.completed_days:
            return (
                f"{self.current.label}は完了した勤務がありません。"
                f"{incomplete_text(self.current, self.scope)}。"
                "継続中の勤務が含まれるか、明細で確認してください。"
            )
        return ""


def incomplete_text(totals, scope):
    if scope == SCOPE_ALL:
        return f"{totals.incomplete_people}人に計{totals.incomplete_count}件の未完了があります"
    return f"未完了の勤務が{totals.incomplete_count}件あります"


def _duration_difference(difference):
    if not difference:
        return "変化なし"
    if abs(difference) < 60:
        return "1分未満"
    return duration_text(abs(difference)) + ("増" if difference > 0 else "減")


def _count_difference(difference, unit):
    if not difference:
        return "変化なし"
    return f"{abs(difference):,}{unit}" + ("増" if difference > 0 else "減")


def _build_rows(scope, current, previous, *, comparable):
    """集計表の行。前月差は、比べられる値が両月にあるときだけ示す。"""

    is_all = scope == SCOPE_ALL
    has_people = bool(previous and previous.people)
    both_people = comparable and has_people and bool(current.people)
    both_completed = comparable and has_people and bool(
        current.completed_days and previous.completed_days
    )
    both_records = comparable and has_people and current.has_records and previous.has_records

    def row(key, label, value, show, compare, difference_text):
        now = value(current) if current.people or key == "people" else None
        before = value(previous) if has_people or (previous and key == "people") else None
        text, trend = "—", None
        if compare and now is not None and before is not None:
            text = difference_text(now - before)
            trend = direction(now, before)
        return SummaryRow(
            key, label, show(current, now), show(previous, before), text, trend
        )

    def show_count(unit):
        return lambda _totals, value: "—" if value is None else f"{value:,}{unit}"

    def show_duration(_totals, value):
        return "—" if value is None else duration_text(value)

    def show_average(totals, value):
        if totals is None or not totals.people:
            return "—"
        return "算出不可" if value is None else duration_text(value)

    def show_incomplete(totals, value):
        if value is None:
            return "—"
        return f"{value:,}件（{totals.incomplete_people:,}人）" if is_all else f"{value:,}件"

    rows = []
    if is_all:
        rows.append(row(
            "people", "対象人数", lambda t: t.people, show_count("人"), both_people,
            lambda value: _count_difference(value, "人"),
        ))
    rows += [
        row("work", "実働合計", lambda t: t.work_seconds, show_duration, both_completed,
            _duration_difference),
        row("days", "延べ勤務日数" if is_all else "勤務日数", lambda t: t.completed_days,
            show_count("日"), both_completed, lambda value: _count_difference(value, "日")),
        row("average", "1日平均", lambda t: t.average_seconds, show_average, both_completed,
            _duration_difference),
        row("break", "休憩合計", lambda t: t.break_seconds, show_duration, both_completed,
            _duration_difference),
        row("incomplete", "未完了", lambda t: t.incomplete_count, show_incomplete, both_records,
            lambda value: _count_difference(value, "件")),
    ]
    return rows


def summarize(scope, current, previous, *, in_progress, generated_at, target_id=None):
    """2か月分の合計から、表示と分析に使う集計を作る。"""

    return Summary(
        scope=scope,
        current=current,
        previous=previous,
        in_progress=in_progress,
        generated_at=generated_at,
        rows=_build_rows(scope, current, previous, comparable=not in_progress),
        token=_token(scope, target_id, current, previous),
    )


def _token(scope, target_id, current, previous):
    """集計に使った対象・月・版を表す値。元の値は読み取れないようにする。"""

    parts = [scope, target_id]
    for totals in (current, previous):
        parts.append(
            [totals.month.isoformat(), totals.people, totals.versions] if totals else None
        )
    return salted_hmac(
        "analysis.summary", json.dumps(parts), algorithm="sha256"
    ).hexdigest()


def analysis_employees():
    """全社員の対象になり得る社員。停止中・退職済みを含め、技術管理用アカウントは除く。"""

    return (
        get_user_model().objects.filter(is_staff=False, is_superuser=False)
        .select_related("employment_info").order_by("employee_number")
    )


def build_summary(scope, month, *, employee=None):
    """選択月と直前の月を比べた集計を作る。employee は本人・社員別の対象者。"""

    month = month.replace(day=1)
    employees = list(analysis_employees()) if scope == SCOPE_ALL else [employee]
    generated_at = timezone.now()
    in_progress = month >= timezone.localdate(generated_at).replace(day=1)

    previous_query = adjacent_month(month, -1)
    current = month_totals(employees, month)
    previous = None
    if previous_query:
        previous = month_totals(employees, date.fromisoformat(f"{previous_query}-01"))

    return summarize(
        scope, current, previous, in_progress=in_progress, generated_at=generated_at,
        target_id=employee.pk if employee else None,
    )
