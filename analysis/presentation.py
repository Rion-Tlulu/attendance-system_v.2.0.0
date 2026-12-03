"""分析の数値を、画面の表に並べる形にする。社員画面と管理者画面で同じ数値を使う。"""

from attendance.reporting import format_duration

ITEMS = (
    ("出勤記録日数", "record_days", "日"),
    ("完了勤務日数", "completed_days", "日"),
    ("実働", "work_seconds", "時間"),
    ("休憩", "break_seconds", "時間"),
    ("未完了勤務", "incomplete_count", "件"),
)


def _display(value, unit):
    return format_duration(value) if unit == "時間" else f"{value}{unit}"


def _difference(value, unit):
    sign = "+" if value > 0 else "−" if value < 0 else "±"
    return f"{sign}{_display(abs(value), unit)}"


def single_month_rows(analysis):
    """1か月分の表：項目ごとに、対象月・前月・前月差。"""
    month = analysis.months[0]
    comparison = analysis.comparisons.get(month.month)
    previous = comparison.previous if comparison else None
    rows = []
    for label, name, unit in ITEMS:
        value = getattr(month, name)
        before = getattr(previous, name) if previous else None
        rows.append({
            "label": label, "value": _display(value, unit),
            "previous": "—" if before is None else _display(before, unit),
            "difference": "—" if before is None else _difference(value - before, unit),
        })
    return rows, comparison.reason if comparison else ""


def monthly_rows(analysis):
    """複数月の表：月ごとの実績・参照版・前月との実働の差。"""
    rows = []
    for month in analysis.months:
        comparison = analysis.comparisons.get(month.month)
        previous = comparison.previous if comparison else None
        rows.append({
            "month": month,
            "work": format_duration(month.work_seconds),
            "break": format_duration(month.break_seconds),
            "difference": _difference(month.work_seconds - previous.work_seconds, "時間") if previous else "—",
            "note": "" if previous or not comparison else comparison.reason,
        })
    return rows


def total_rows(analysis):
    rows = [(label, _display(getattr(analysis, name), unit)) for label, name, unit in ITEMS]
    average = analysis.average_seconds
    rows.insert(3, ("1日あたりの実働", "算出不可" if average is None else format_duration(average)))
    return rows


def context(analysis):
    """分析画面の共通部分（_summary.html）に渡す値。"""
    from .aggregate import summary_lines
    from .charts import build_chart

    data = {
        "analysis": analysis,
        "summary_lines": summary_lines(analysis),
        "chart": build_chart(analysis),
        "work_total": format_duration(analysis.work_seconds),
    }
    if len(analysis.months) == 1:
        data["month_rows"], data["comparison_note"] = single_month_rows(analysis)
    elif analysis.months:
        data["period_rows"] = monthly_rows(analysis)
        data["totals"] = total_rows(analysis)
    return data
