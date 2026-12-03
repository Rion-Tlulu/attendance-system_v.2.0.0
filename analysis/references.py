"""分析用参照情報の登録と、遅刻・早退・欠勤・残業などの参考値（要件定義書 23章）。

参照情報が対象日すべてにそろっているときだけ参考値を出す。打刻がないことだけで欠勤としない。
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db import transaction
from django.utils import timezone

from attendance.reporting import format_duration
from auditlog.models import AuditLog

from .models import AnalysisReference

UNKNOWN = "判定対象外／情報不足"
NOT_CALCULABLE = "算出不可"


@dataclass
class ReferenceMetrics:
    registered_days: int
    target_days: int
    rows: list

    @property
    def complete(self):
        return self.target_days > 0 and self.registered_days == self.target_days


def _snapshot(item):
    return {
        "is_workday": item.is_workday,
        "scheduled_start": f"{item.scheduled_start:%H:%M}" if item.scheduled_start else "",
        "scheduled_end": f"{item.scheduled_end:%H:%M}" if item.scheduled_end else "",
        "scheduled_seconds": item.scheduled_seconds,
        "absence": item.absence, "is_exempt": item.is_exempt,
        "approved_overtime_seconds": item.approved_overtime_seconds, "version": item.version,
    }


@transaction.atomic
def save_references(*, employee, actor, data):
    """期間内の対象日に同じ内容を登録する。登録済みの日は版を進めて上書きし、変更前を監査に残す。"""
    values = {
        "is_workday": data["is_workday"],
        "scheduled_start": data["scheduled_start"],
        "scheduled_end": data["scheduled_end"],
        "scheduled_seconds": data["scheduled_minutes"] * 60 if data["scheduled_minutes"] else None,
        "absence": data["absence"],
        "is_exempt": data["is_exempt"],
        "approved_overtime_seconds": (data["overtime_minutes"] or 0) * 60,
        "source": data["source"],
        "reason": data["reason"],
        "confirmed_by": actor,
        "confirmed_at": timezone.now(),
    }
    existing = {
        item.work_date: item for item in AnalysisReference.objects.select_for_update().filter(
            employee=employee, work_date__in=data["days"],
        )
    }
    before = {}
    for day in data["days"]:
        item = existing.get(day)
        if item is None:
            AnalysisReference.objects.create(employee=employee, work_date=day, **values)
            continue
        before[day.isoformat()] = _snapshot(item)
        for name, value in values.items():
            setattr(item, name, value)
        item.version += 1
        item.save()
    sample = AnalysisReference(**{key: value for key, value in values.items() if key != "confirmed_by"})
    after = _snapshot(sample)
    after.pop("version")
    AuditLog.objects.create(
        actor=actor, target_employee=employee, action=AuditLog.Action.ANALYSIS_REFERENCE,
        target_model="AnalysisReference", target_id=str(employee.pk),
        before_data=before, after_data=after, reason=data["reason"],
        details={"started_at": data["days"][0].isoformat(), "ended_at": data["days"][-1].isoformat(),
                 "count": len(data["days"])},
    )
    return len(data["days"])


def build_metrics(analysis, *, today=None):
    """参考値の一覧。情報が足りない指標は、空欄や0にせず理由を示す。"""
    today = today or timezone.localdate()
    target = set()
    for month in analysis.months:
        day = month.start
        while day <= min(month.end, today):
            target.add(day)
            day += timedelta(days=1)
    references = {
        item.work_date: item for item in AnalysisReference.objects.filter(
            employee=analysis.employee, work_date__range=(analysis.start, analysis.end),
        ) if item.work_date in target
    }
    labels = ("出勤率", "遅刻の候補", "早退の候補", "確認済みの欠勤", "承認済み残業", "所定超過の参考時間")
    metrics = ReferenceMetrics(len(references), len(target), [])
    if not metrics.complete:
        metrics.rows = [(label, UNKNOWN) for label in labels]
        return metrics

    figures = {item.day: item for month in analysis.months for item in month.days}
    workdays = [item for item in references.values() if item.is_workday]
    attended = late = early = over = 0
    for item in workdays:
        figure = figures.get(item.work_date)
        if figure is None or figure.clock_in is None:
            continue
        attended += 1
        start = _aware(item.work_date, item.scheduled_start)
        end = _aware(item.work_date, item.scheduled_end)
        if end <= start:
            end += timedelta(days=1)
        if not item.is_exempt and not item.absence:
            late += figure.clock_in >= start + timedelta(minutes=1)
            early += figure.completed and figure.clock_out < end
        if figure.completed:
            over += max(0, figure.work_seconds - item.scheduled_seconds)
    rate = f"{attended * 100 / len(workdays):.1f}%（{attended}日／{len(workdays)}日）" if workdays else NOT_CALCULABLE
    values = (
        rate, f"{late}件", f"{early}件",
        f"{sum(bool(item.absence) for item in references.values())}日",
        format_duration(sum(item.approved_overtime_seconds for item in references.values())),
        format_duration(over),
    )
    metrics.rows = list(zip(labels, values, strict=True))
    return metrics


def _aware(day, value):
    return timezone.make_aware(datetime.combine(day, value))
