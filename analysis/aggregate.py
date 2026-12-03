"""勤怠の集計（要件定義書 v2.0.0 の23章）。

確定済みの月は現行の確定版、未確定の月は現在の有効値を使う。完了・未完了の判定は
月次詳細（A04）と同じ calculate_duration を使い、数値をそろえる。
"""

import calendar
import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from django.db.models import Prefetch
from django.utils import timezone

from attendance.models import BreakInterval, MonthlyClosing, WorkSession
from attendance.reporting import calculate_duration, format_duration
from attendance.validation import employment_dates, is_employed_on, month_integrity_issues

MISSING_CLOCK_OUT = "退勤未記録"
MISSING_BREAK_END = "休憩終了未記録"
REVERSED = "日時の逆転"
OVERLAP = "時間の重複"
OTHER = "記録の不足"
OTHER_SESSION_OVERLAP = "他の勤務との時間重複"
REASONS = (MISSING_CLOCK_OUT, MISSING_BREAK_END, REVERSED, OVERLAP, OTHER)


@dataclass
class DayFigure:
    day: date
    clock_in: datetime | None
    clock_out: datetime | None
    work_seconds: int | None
    break_seconds: int | None
    reasons: list = field(default_factory=list)  # 未完了の理由（完了なら空）
    ongoing: bool = False

    @property
    def completed(self):
        return self.work_seconds is not None


@dataclass
class MonthFigure:
    month: date
    start: date
    end: date
    finalized: bool
    version: int | None
    days: list
    source_key: str
    excluded_count: int = 0

    @property
    def label(self):
        return f"{self.month.year}年{self.month.month}月"

    @property
    def version_label(self):
        return f"確定版 v{self.version}" if self.finalized else "現在の記録（暫定）"

    @property
    def is_whole(self):
        return self.start == self.month and self.end == month_end(self.month)

    @property
    def record_days(self):
        return sum(item.clock_in is not None for item in self.days)

    @property
    def completed_days(self):
        return sum(item.completed for item in self.days)

    @property
    def work_seconds(self):
        return sum(item.work_seconds or 0 for item in self.days)

    @property
    def break_seconds(self):
        return sum(item.break_seconds or 0 for item in self.days)

    @property
    def incomplete_days(self):
        return [item for item in self.days if item.reasons]

    @property
    def incomplete_count(self):
        return len(self.incomplete_days)

    @property
    def has_record(self):
        return bool(self.days)


def month_end(month):
    return month.replace(day=calendar.monthrange(month.year, month.month)[1])


def previous_month(month):
    return (month.replace(day=1) - timedelta(days=1)).replace(day=1)


def iter_months(start, end):
    month = start.replace(day=1)
    while month <= end:
        yield month
        month = month_end(month) + timedelta(days=1)


def _reasons(session, breaks):
    """未完了の理由。1つの勤務で複数当てはまる場合は、それぞれ1件と数える。"""
    reasons = []
    start, end = session.clock_in_at, session.clock_out_at
    if end is None and session.status != WorkSession.Status.NO_RECORD:
        reasons.append(MISSING_CLOCK_OUT)
    if any(item.ended_at is None for item in breaks):
        reasons.append(MISSING_BREAK_END)
    if (start and end and end < start) or any(
        item.ended_at and item.ended_at <= item.started_at for item in breaks
    ) or (start and timezone.localtime(start).date() != session.work_date):
        reasons.append(REVERSED)
    previous_end = start
    for item in sorted(breaks, key=lambda value: value.started_at):
        outside = previous_end and item.started_at < previous_end
        if outside or (end and item.ended_at and end >= (start or end) and item.ended_at > end):
            reasons.append(OVERLAP)
            break
        previous_end = item.ended_at or previous_end
    return reasons or [OTHER]


def _current_days(sessions, now):
    days = []
    for session in sessions:
        breaks = session.report_breaks
        if (session.status == WorkSession.Status.NO_RECORD and not session.clock_in_at
                and not session.clock_out_at and not breaks):
            continue  # 全取消・移動元・記録なし
        duration = calculate_duration(session, breaks)
        days.append(DayFigure(
            day=session.work_date, clock_in=session.clock_in_at, clock_out=session.clock_out_at,
            work_seconds=duration.work_seconds if duration.complete else None,
            break_seconds=duration.break_seconds if duration.complete else None,
            reasons=[] if duration.complete else _reasons(session, breaks),
            ongoing=session.status in (WorkSession.Status.WORKING, WorkSession.Status.ON_BREAK)
            and session.clock_in_at is not None and now - session.clock_in_at < timedelta(hours=24),
        ))
    return days


def _frozen_days(snapshot, start, end):
    days = []
    for item in snapshot["daily"]:
        day = date.fromisoformat(item["day"])
        if not start <= day <= end or (item["work_seconds"] is None and not item["clock_in_at"]):
            continue
        days.append(DayFigure(
            day=day,
            clock_in=datetime.fromisoformat(item["clock_in_at"]) if item["clock_in_at"] else None,
            clock_out=datetime.fromisoformat(item["clock_out_at"]) if item["clock_out_at"] else None,
            work_seconds=item["work_seconds"], break_seconds=item["break_seconds"],
        ))
    return days


def collect(employees, start, end, *, now=None):
    """社員ごとの月別集計を、社員数によらない回数の SQL で作る。{社員ID: [MonthFigure, ...]}"""
    now = now or timezone.now()
    employees = list(employees)
    ids = [employee.pk for employee in employees]
    sessions = defaultdict(list)
    for session in WorkSession.objects.filter(
        employee_id__in=ids, work_date__range=(start, end),
    ).order_by("work_date").prefetch_related(Prefetch(
        "break_intervals", queryset=BreakInterval.objects.order_by("started_at", "pk"),
        to_attr="report_breaks",
    )):
        sessions[session.employee_id, session.work_date.replace(day=1)].append(session)
    closings = {
        (item.employee_id, item.target_month): item
        for item in MonthlyClosing.objects.filter(
            employee_id__in=ids, target_month__range=(start.replace(day=1), end),
            status=MonthlyClosing.Status.FINALIZED,
        )
    }

    result = {}
    for employee in employees:
        hire_date, leave_date = employment_dates(employee)
        months = []
        for month in iter_months(start, end):
            # 在籍期間と重なる範囲だけを集計する。
            first = max(filter(None, (month, start, hire_date)))
            last = min(filter(None, (month_end(month), end, leave_date)))
            if first > last:
                continue
            closing = closings.get((employee.pk, month))
            items = sessions.get((employee.pk, month), [])
            if closing and closing.snapshot:
                days, excluded = _frozen_days(closing.snapshot, first, last), 0
                source_key = f"closing:{closing.pk}:{closing.version}"
            else:
                employed = [item for item in items if is_employed_on(
                    employee, item.work_date, dates=(hire_date, leave_date))]
                days, excluded = _current_days(employed, now), len(items) - len(employed)
                source_key = "current:" + ",".join(f"{item.pk}.{item.version}" for item in employed)
            months.append(MonthFigure(
                month=month, start=first, end=last, finalized=closing is not None,
                version=closing.version if closing else None, days=days,
                source_key=source_key, excluded_count=excluded,
            ))
        result[employee.pk] = months
    return result


# ----------------------------------------
# 1人分の分析
# ----------------------------------------


@dataclass
class Comparison:
    """前月との比較。比較できないときは reason に理由を入れる。"""

    previous: MonthFigure | None = None
    reason: str = ""


@dataclass
class Analysis:
    employee: object
    start: date
    end: date
    months: list
    comparisons: dict
    overlaps: list  # 完了していても、他の勤務と時間が重なる日

    def _total(self, name):
        return sum(getattr(month, name) for month in self.months)

    @property
    def record_days(self):
        return self._total("record_days")

    @property
    def completed_days(self):
        return self._total("completed_days")

    @property
    def work_seconds(self):
        return self._total("work_seconds")

    @property
    def break_seconds(self):
        return self._total("break_seconds")

    @property
    def incomplete_count(self):
        return self._total("incomplete_count")

    @property
    def excluded_count(self):
        return self._total("excluded_count")

    @property
    def average_seconds(self):
        return self.work_seconds // self.completed_days if self.completed_days else None

    @property
    def has_record(self):
        return any(month.has_record for month in self.months)

    @property
    def incomplete_days(self):
        return [item for month in self.months for item in month.incomplete_days]

    @property
    def reason_counts(self):
        counts = {reason: 0 for reason in REASONS}
        for item in self.incomplete_days:
            for reason in item.reasons:
                counts[reason] += 1
        return {reason: count for reason, count in counts.items() if count}

    @property
    def check_days(self):
        """要確認日（日付順）。"""
        rows = [(item.day, "・".join(item.reasons), item.ongoing) for item in self.incomplete_days]
        rows += [(day, reason, False) for day, reason in self.overlaps]
        return sorted(rows)

    @property
    def provisional_label(self):
        open_months = [month for month in self.months if not month.finalized]
        if not open_months:
            return ""
        return "暫定" if len(open_months) == len(self.months) else "暫定を含む"

    @property
    def fingerprint(self):
        """集計の条件・値・参照版・確認事項が同じかを表すハッシュ。"""
        return hashlib.sha256(json.dumps([
            self.employee.pk, self.start.isoformat(), self.end.isoformat(),
            [(month.source_key, month.start.isoformat(), month.end.isoformat()) for month in self.months],
            [(item.previous.source_key if item.previous else item.reason)
             for item in self.comparisons.values()],
            [(day.isoformat(), reason) for day, reason, _ in self.check_days],
        ], ensure_ascii=False).encode()).hexdigest()


def _comparison(month, previous, today):
    if month_end(month.month) >= today:
        return Comparison(reason="対象月が終了していないため、前月と比較していません。")
    if not month.is_whole:
        return Comparison(reason="月の一部だけの集計のため、前月と比較していません。")
    if not month.completed_days:
        return Comparison(reason="対象月に完了した勤務がないため、前月と比較していません。")
    if previous is None or not previous.has_record:
        return Comparison(reason="前月に記録がないため、比較していません。")
    if not previous.completed_days:
        return Comparison(reason="前月に完了した勤務がないため、比較していません。")
    return Comparison(previous=previous)


def analyze(employee, start, end, *, today=None):
    today = today or timezone.localdate()
    # 最初の月の前月も読み込み、比較に使う。
    before = previous_month(start) if start > date(1, 1, 31) else start
    collected = collect([employee], before, end)[employee.pk]
    by_month = {item.month: item for item in collected}
    if start.day == 1:
        months = [item for item in collected if item.month >= start]
    else:
        months = collect([employee], start, end)[employee.pk]
    comparisons = {
        item.month: _comparison(item, by_month.get(previous_month(item.month)), today)
        for item in months if item.month > date(1, 1, 1)
    }
    overlaps = []
    for item in months:
        if not item.finalized:
            overlaps += [
                (day, OTHER_SESSION_OVERLAP)
                for day, reason in month_integrity_issues(employee, item.month)
                if reason == OTHER_SESSION_OVERLAP and item.start <= day <= item.end
            ]
    return Analysis(employee, start, end, months, comparisons, overlaps)


def summary_lines(analysis):
    """定型要約（Django）。記録がない期間は要約を作らない。"""
    if not analysis.has_record:
        return []
    if analysis.completed_days:
        lines = [f"実働は{format_duration(analysis.work_seconds)}（完了勤務{analysis.completed_days}日）です。"]
    else:
        lines = ["完了した勤務はありません。"]
    if analysis.incomplete_count:
        detail = "、".join(f"{reason}{count}件" for reason, count in analysis.reason_counts.items())
        lines.append(f"未完了勤務が{analysis.incomplete_count}件あります（{detail}）。")
    elif analysis.completed_days:
        lines.append("未完了勤務はありません。")
    if len(analysis.months) == 1:
        month = analysis.months[0]
        comparison = analysis.comparisons.get(month.month)
        if comparison and comparison.previous:
            difference = month.work_seconds - comparison.previous.work_seconds
            if difference:
                word = "増加" if difference > 0 else "減少"
                lines.append(f"前月より実働が{format_duration(abs(difference))}{word}しています。")
            else:
                lines.append("実働は前月と同じです。")
        elif comparison:
            lines.append(comparison.reason)
    return lines
