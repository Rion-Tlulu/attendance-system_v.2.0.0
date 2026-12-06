"""社員別勤怠分析の集計（23章「画面と集計ルール」「分析指標と算出方法」）。

- 確定済み月は現行の確定版、未確定月は現行の有効値を使う（attendance.reporting.build_monthly_report）。
  未確定月の値は「暫定」と表示する。
- 有効な完了勤務だけを秒で合計する。「記録なし」「完了勤務なし」「完了勤務の実働 0 時間」を区別する。
- 未完了は 06 章の共通判定（attendance.validation.month_integrity_issues と E02・A04 の未完了行）を使い、
  勤務全体では勤務日ごとに 1 件、理由別は該当する理由ごとに各 1 件と数える。
- 登録・在籍期間と重なる日だけを集計する。期間を跨ぐ勤務は出勤日（勤務日）の期間に計上する。
- 法定時間外・割増賃金の判定、人事評価、健康等の推測は行わない。
"""

import hashlib
import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from django.urls import reverse
from django.utils import timezone

from attendance.models import BreakInterval, MonthlyClosing, WorkSession
from attendance.reporting import build_monthly_report, format_duration
from attendance.validation import employment_dates, is_employed_on, month_integrity_issues
from management.export_batches import frozen_dates

from .models import AnalysisReference
from .periods import Period, add_months, iter_months, month_end

# 理由の表示名（06 章の判定結果を、要件の語に合わせる）
REASON_LABELS = {
    "退勤未記録": "退勤未記録",
    "休憩終了未記録": "休憩終了未記録",
    "出退勤の日時": "日時の逆転",
    "他の勤務との時間重複": "時間の重複",
    "休憩の日時": "休憩の日時",
    "出勤未記録": "出勤未記録",
}
REASON_ORDER = ["退勤未記録", "休憩終了未記録", "日時の逆転", "時間の重複", "休憩の日時", "出勤未記録", "記録途中"]

COMPARE_FIELDS = [
    ("attendance_days", "出勤記録日数", "日"),
    ("completed_days", "完了勤務日数", "日"),
    ("work_seconds", "実働", "seconds"),
    ("break_seconds", "休憩", "seconds"),
    ("incomplete_count", "未完了勤務", "件"),
]


def format_value(value, unit):
    if value is None:
        return "算出不可"
    if unit == "seconds":
        return format_duration(value)
    return f"{value}{unit}"


def format_diff(value, unit):
    if value is None:
        return "—"
    sign = "+" if value > 0 else ("−" if value < 0 else "±")
    magnitude = abs(value)
    if unit == "seconds":
        return f"{sign}{format_duration(magnitude)}"
    return f"{sign}{magnitude}{unit}"


@dataclass
class ReviewDay:
    day: object
    reasons: list
    url: str
    continuing: bool = False

    @property
    def reason_label(self):
        label = "・".join(self.reasons)
        if self.continuing:
            label += "（継続勤務の可能性）"
        return label


@dataclass
class MonthResult:
    month: object
    start: object
    end: object
    finalized: bool
    version: int | None
    ended: bool
    full_month: bool
    has_records: bool = False
    attendance_days: int = 0
    completed_days: int = 0
    work_seconds: int = 0
    break_seconds: int = 0
    incomplete_count: int = 0
    reasons: Counter = field(default_factory=Counter)
    review_days: list = field(default_factory=list)
    daily: list = field(default_factory=list)
    employed_days: int = 0

    @property
    def label(self):
        return f"{self.month.year}年{self.month.month}月"

    @property
    def short_label(self):
        return f"{self.month.month}月"

    @property
    def reference_label(self):
        return f"確定版 v{self.version}" if self.finalized else "暫定（未確定の現行値）"

    def value(self, name):
        return getattr(self, name)


@dataclass
class Comparison:
    month: MonthResult
    previous: MonthResult | None
    reason: str = ""

    @property
    def available(self):
        return self.previous is not None and not self.reason

    def rows(self):
        result = []
        for name, label, unit in COMPARE_FIELDS:
            current = self.month.value(name)
            previous = self.previous.value(name) if self.previous else None
            diff = (current - previous) if self.available else None
            result.append({
                "label": label,
                "current": format_value(current, unit),
                "previous": format_value(previous, unit) if self.previous else "—",
                "diff": format_diff(diff, unit) if self.available else "—",
                "diff_value": diff,
                "key": name,
            })
        return result


@dataclass
class AnalysisResult:
    employee: object
    period: Period
    audience: str
    months: list
    comparisons: list
    attendance_days: int
    completed_days: int
    work_seconds: int
    break_seconds: int
    incomplete_count: int
    reasons: list
    review_days: list
    provisional: bool
    has_records: bool
    employed_range: tuple
    outside_note: str
    references: dict | None = None
    summary_lines: list = field(default_factory=list)
    fingerprint: str = ""

    @property
    def avg_work_seconds(self):
        if not self.completed_days:
            return None
        return self.work_seconds // self.completed_days

    @property
    def single_comparison(self):
        return self.comparisons[0] if len(self.comparisons) == 1 else None

    @property
    def reference_label(self):
        return " ／ ".join(f"{month.label}：{month.reference_label}" for month in self.months)

    def table_rows(self):
        """数値表（実働・休憩・出勤記録日数・打刻漏れ）。"""
        return [
            {"label": "出勤記録日数", "value": f"{self.attendance_days}日"},
            {"label": "完了勤務日数", "value": f"{self.completed_days}日"},
            {"label": "実働", "value": format_duration(self.work_seconds)},
            {"label": "休憩", "value": format_duration(self.break_seconds)},
            {"label": "実働の平均（完了勤務 1 日あたり）",
             "value": format_duration(self.avg_work_seconds) if self.avg_work_seconds is not None else "算出不可"},
            {"label": "未完了勤務", "value": f"{self.incomplete_count}件"},
        ]

    def chart(self, dom_id):
        rows = []
        for month in self.months:
            for item in month.daily:
                seconds = item["work_seconds"]
                rows.append({
                    "date": item["day"].isoformat(),
                    "label": f"{item['day'].month}/{item['day'].day}",
                    "status": item["status"],
                    "seconds": seconds,
                    "value": seconds / 3600 if seconds is not None else None,
                    "display": format_duration(seconds) if seconds is not None else "—",
                })
        return {
            "dom_id": dom_id,
            "data_id": f"{dom_id}-data",
            "kind": "work_hours",
            "title": "日別実働時間",
            "month": self.period.range_label,
            "unit": "時間",
            "value_header": "実働時間",
            "rows": rows,
        }

    def ai_payload(self):
        """Gemini に送る集計値（許可リスト）。氏名・社員番号・内部ID・部署・個別日時・理由文は含めない。"""
        months = []
        for month in self.months:
            months.append({
                "month_index": len(months) + 1,
                "provisional": not month.finalized,
                "full_month": month.full_month,
                "attendance_days": month.attendance_days,
                "completed_days": month.completed_days,
                "work_seconds": month.work_seconds,
                "break_seconds": month.break_seconds,
                "incomplete_count": month.incomplete_count,
                "incomplete_by_reason": {reason: count for reason, count in month.reasons.items()},
            })
        comparisons = []
        for comparison in self.comparisons:
            if comparison.available:
                comparisons.append({
                    item["key"]: item["diff_value"] for item in comparison.rows()
                })
        return {
            "period_days": self.period.days,
            "attendance_days": self.attendance_days,
            "completed_days": self.completed_days,
            "work_seconds": self.work_seconds,
            "break_seconds": self.break_seconds,
            "average_work_seconds": self.avg_work_seconds,
            "incomplete_count": self.incomplete_count,
            "incomplete_by_reason": dict(self.reasons),
            "review_day_count": len(self.review_days),
            "provisional": self.provisional,
            "months": months,
            "previous_month_differences": comparisons,
            "missing_reference_info": not bool(self.references and self.references.get("count")),
        }


# ---------------------------------------------------------------------------
# 月ごとの集計
# ---------------------------------------------------------------------------


def _closing(employee, month):
    closing = MonthlyClosing.objects.filter(employee=employee, target_month=month).first()
    if closing and closing.status == MonthlyClosing.Status.FINALIZED and closing.snapshot:
        return closing
    return None


def _review_url(employee, day, audience):
    if audience == "employee":
        return reverse("attendance:daily", args=[day.year, day.month, day.day])
    return (
        reverse("management:employee_month", args=[employee.pk, day.year, day.month])
        + f"#day-{day.isoformat()}"
    )


def _issue_reasons(employee, month, dates):
    """勤務日ごとの未完了理由（06 章の共通判定）。在籍期間外は理由に含めない（集計対象外）。"""
    by_day = {}
    for day, reason in month_integrity_issues(employee, month, dates=dates):
        if reason == "在籍期間外":
            continue
        by_day.setdefault(day, [])
        label = REASON_LABELS.get(reason, reason)
        if label not in by_day[day]:
            by_day[day].append(label)
    # 06 章の判定は退勤未記録の勤務で休憩を確認しないため、休憩終了の未記録を別に数える。
    for day in BreakInterval.objects.filter(
        work_session__employee=employee,
        work_session__work_date__year=month.year,
        work_session__work_date__month=month.month,
        ended_at__isnull=True,
    ).exclude(work_session__status=WorkSession.Status.NO_RECORD).values_list("work_session__work_date", flat=True):
        reasons = by_day.setdefault(day, [])
        if "休憩終了未記録" not in reasons:
            reasons.append("休憩終了未記録")
            if "休憩の日時" in reasons:
                reasons.remove("休憩の日時")
    return by_day


def build_month(employee, month, *, start, end, audience, today=None):
    """1 か月分（start〜end に限定）の集計。"""
    today = today or timezone.localdate()
    closing = _closing(employee, month)
    finalized = closing is not None
    dates = frozen_dates(closing.snapshot) if finalized else employment_dates(employee)
    report = build_monthly_report(employee, month)
    result = MonthResult(
        month=month, start=start, end=end, finalized=finalized,
        version=closing.version if finalized else None,
        ended=month_end(month) < today,
        full_month=(start == month and end == month_end(month)),
    )
    issue_reasons = {} if finalized else _issue_reasons(employee, month, dates)
    sessions = {}
    if not finalized:
        sessions = {
            item.work_date: item for item in WorkSession.objects.filter(
                employee=employee, work_date__range=(start, end),
            ).only("work_date", "status", "clock_in_at")
        }
    for row in report.rows:
        if row.day < start or row.day > end or not is_employed_on(employee, row.day, dates=dates):
            continue
        result.employed_days += 1
        if row.record_key in ("recorded", "incomplete"):
            result.has_records = True
        has_clock_in = row.clock_in not in ("—", "")
        if has_clock_in:
            result.attendance_days += 1
        status = "記録なし"
        work_seconds = None
        if row.record_key == "recorded" and row.work_seconds is not None:
            result.completed_days += 1
            result.work_seconds += row.work_seconds
            result.break_seconds += row.break_seconds or 0
            work_seconds = row.work_seconds
            status = "完了"
        elif row.record_key == "incomplete":
            status = "未完了"
        reasons = list(issue_reasons.get(row.day, []))
        if row.record_key == "incomplete" or reasons:
            session = sessions.get(row.day)
            continuing = bool(
                session is not None
                and session.status in (WorkSession.Status.WORKING, WorkSession.Status.ON_BREAK)
                and row.day >= today - timedelta(days=1)
            )
            if not reasons:
                reasons = ["記録途中"]
            result.incomplete_count += 1
            for reason in reasons:
                result.reasons[reason] += 1
            result.review_days.append(ReviewDay(
                day=row.day, reasons=reasons, url=_review_url(employee, row.day, audience),
                continuing=continuing,
            ))
            status = "未完了"
        result.daily.append({"day": row.day, "work_seconds": work_seconds, "status": status})
    return result


def _comparison(month_result, previous_result, *, custom):
    if not month_result.ended:
        return Comparison(month_result, None, "対象月が終了していないため、前月比較を省略しました。")
    if custom and not month_result.full_month:
        return Comparison(month_result, None, "月の一部だけを含む任意期間のため、前月比較を省略しました。")
    if previous_result is None or not previous_result.has_records:
        return Comparison(month_result, previous_result, "前月の記録がないため、前月比較を省略しました。")
    if not month_result.completed_days or not previous_result.completed_days:
        return Comparison(month_result, previous_result, "完了勤務のない月があるため、前月比較を省略しました。")
    return Comparison(month_result, previous_result)


# ---------------------------------------------------------------------------
# 参照情報（所定情報）に基づく参考値（A11 のみ）
# ---------------------------------------------------------------------------


def _session_times(employee, months_by_key, period):
    """勤務日ごとの (出勤日時, 退勤日時, 実働秒)。確定済み月は確定版の値を使う。"""
    times = {}
    for month in months_by_key.values():
        closing = _closing(employee, month.month)
        if closing is not None:
            for item in closing.snapshot.get("daily", []):
                day = date.fromisoformat(item["day"])
                if period.start <= day <= period.end:
                    times[day] = (
                        datetime.fromisoformat(item["clock_in_at"]) if item.get("clock_in_at") else None,
                        datetime.fromisoformat(item["clock_out_at"]) if item.get("clock_out_at") else None,
                        item.get("work_seconds"),
                    )
        else:
            completed = {entry["day"]: entry["work_seconds"] for entry in month.daily}
            for session in WorkSession.objects.filter(
                employee=employee, work_date__range=(month.start, month.end),
            ).only("work_date", "clock_in_at", "clock_out_at"):
                times[session.work_date] = (session.clock_in_at, session.clock_out_at, completed.get(session.work_date))
    return times


def build_reference_metrics(employee, period, months):
    references = list(
        AnalysisReference.objects.filter(employee=employee, work_date__range=(period.start, period.end))
    )
    if not references:
        return {"count": 0}
    by_key = {month.month: month for month in months}
    times = _session_times(employee, by_key, period)
    scheduled = [item for item in references if item.is_scheduled]
    attended = [item for item in scheduled if times.get(item.work_date, (None,))[0] is not None]
    late = early = absence = 0
    over_seconds = 0
    overtime = 0
    timed = 0
    for item in references:
        clock_in, clock_out, work_seconds = times.get(item.work_date, (None, None, None))
        if item.confirmed_absence:
            absence += 1
        if item.approved_overtime_seconds:
            overtime += item.approved_overtime_seconds
        if not item.is_scheduled or item.exempted:
            continue
        if item.scheduled_start and clock_in is not None:
            timed += 1
            if timezone.localtime(clock_in).time() > item.scheduled_start:
                late += 1
        if item.scheduled_end and clock_out is not None and work_seconds is not None:
            if timezone.localtime(clock_out).time() < item.scheduled_end:
                early += 1
        if item.scheduled_work_seconds and work_seconds is not None:
            over_seconds += max(0, work_seconds - item.scheduled_work_seconds)
    return {
        "count": len(references),
        "scheduled_days": len(scheduled),
        "attendance_rate": (
            round(len(attended) / len(scheduled) * 100, 1) if scheduled else None
        ),
        "late_candidates": late if timed else None,
        "early_candidates": early if timed else None,
        "confirmed_absence": absence,
        "approved_overtime": format_duration(overtime),
        "over_scheduled": format_duration(over_seconds),
        "latest_version": max(item.version for item in references),
    }


# ---------------------------------------------------------------------------
# 期間全体
# ---------------------------------------------------------------------------


def _summary_lines(result):
    """Django の定型要約（本番の表示。AI を使わない）。"""
    if not result.has_records:
        return []
    lines = [
        f"出勤記録 {result.attendance_days}日、完了勤務 {result.completed_days}日、"
        f"実働 {format_duration(result.work_seconds)}、休憩 {format_duration(result.break_seconds)}。"
    ]
    if result.completed_days == 0:
        lines.append("完了した勤務はありません。")
    elif result.work_seconds == 0:
        lines.append("完了勤務の実働は 0 時間です。")
    if result.incomplete_count:
        detail = "、".join(f"{reason}{count}件" for reason, count in result.reasons)
        lines.append(f"未完了勤務が{result.incomplete_count}件あります（うち{detail}）。要確認日から明細を確認してください。")
    else:
        lines.append("未完了勤務はありません。")
    comparison = result.single_comparison
    if comparison is not None:
        if comparison.available:
            diff = comparison.month.work_seconds - comparison.previous.work_seconds
            if diff == 0:
                lines.append("実働は前月と同じです。")
            else:
                lines.append(f"前月より実働が{format_duration(abs(diff))}{'増加' if diff > 0 else '減少'}。")
        else:
            lines.append(comparison.reason)
    if result.provisional:
        lines.append("未確定の月を含むため、暫定の値です。")
    return lines


def _fingerprint(result):
    data = {
        "employee": result.employee.pk,
        "audience": result.audience,
        "period": [result.period.start.isoformat(), result.period.end.isoformat()],
        "months": [
            {
                "month": month.month.isoformat(), "finalized": month.finalized, "version": month.version,
                "values": [month.attendance_days, month.completed_days, month.work_seconds,
                           month.break_seconds, month.incomplete_count],
                "review": [[item.day.isoformat(), item.reasons, item.continuing] for item in month.review_days],
            }
            for month in result.months
        ],
        "comparisons": [
            [item["key"], item["diff_value"]] for comparison in result.comparisons for item in comparison.rows()
        ],
        "references": result.references,
    }
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def build_analysis(employee, period, *, audience="employee", include_references=False, today=None):
    """社員 1 人・1 期間の分析結果。audience は employee（E04）または admin（A11）。"""
    today = today or timezone.localdate()
    hire_date, leave_date = employment_dates(employee)
    months = []
    for month in iter_months(period.start, period.end):
        start = max(month, period.start)
        end = min(month_end(month), period.end)
        months.append(build_month(employee, month, start=start, end=end, audience=audience, today=today))

    custom = period.kind == "custom"
    comparisons = []
    previous_cache = {}
    for index, month in enumerate(months):
        if index > 0 and months[index - 1].full_month:
            previous = months[index - 1]
        else:
            key = add_months(month.month, -1)
            if key not in previous_cache:
                previous_cache[key] = build_month(
                    employee, key, start=key, end=month_end(key), audience=audience, today=today,
                )
            previous = previous_cache[key]
        comparisons.append(_comparison(month, previous, custom=custom))

    reasons = Counter()
    for month in months:
        reasons.update(month.reasons)
    ordered_reasons = sorted(
        reasons.items(), key=lambda item: REASON_ORDER.index(item[0]) if item[0] in REASON_ORDER else 99,
    )

    outside = []
    if hire_date and period.start < hire_date:
        outside.append(f"入社日（{hire_date:%Y/%m/%d}）より前")
    if leave_date and period.end > leave_date:
        outside.append(f"退社日（{leave_date:%Y/%m/%d}）より後")
    result = AnalysisResult(
        employee=employee,
        period=period,
        audience=audience,
        months=months,
        comparisons=comparisons,
        attendance_days=sum(month.attendance_days for month in months),
        completed_days=sum(month.completed_days for month in months),
        work_seconds=sum(month.work_seconds for month in months),
        break_seconds=sum(month.break_seconds for month in months),
        incomplete_count=sum(month.incomplete_count for month in months),
        reasons=ordered_reasons,
        review_days=[item for month in months for item in month.review_days],
        provisional=any(not month.finalized for month in months),
        has_records=any(month.has_records for month in months),
        employed_range=(hire_date, leave_date),
        outside_note=(
            "期間のうち" + "・".join(outside) + "の日は在籍期間外のため集計していません。" if outside else ""
        ),
    )
    if include_references:
        result.references = build_reference_metrics(employee, period, months)
    result.summary_lines = _summary_lines(result)
    result.fingerprint = _fingerprint(result)
    return result
