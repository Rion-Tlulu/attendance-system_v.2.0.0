"""分析画面のグラフ（共通の attendance_chart.html と app.js で表示する）。"""

from datetime import timedelta

from attendance.reporting import format_duration


def build_chart(analysis):
    """1か月分までは日別、それより長い期間は月別の実働時間。"""
    if len(analysis.months) <= 1:
        rows, title = _daily_rows(analysis), "日別実働時間"
    else:
        rows, title = _monthly_rows(analysis), "月別実働時間"
    return {
        "dom_id": "f11-analysis", "data_id": "f11-analysis-data", "kind": "work_summary",
        "title": title, "month": f"{analysis.start:%Y/%m/%d}〜{analysis.end:%Y/%m/%d}", "unit": "時間",
        "value_header": "実働時間", "rows": rows,
        "note": "記録なし・未完了の勤務は、棒に含めません。",
    }


def _row(label, seconds):
    return {
        "label": label, "value": None if seconds is None else seconds / 3600,
        "display": "—" if seconds is None else format_duration(seconds),
    }


def _daily_rows(analysis):
    rows = []
    for month in analysis.months:
        seconds = {item.day: item.work_seconds for item in month.days}
        day = month.start
        while day <= month.end:
            rows.append(_row(f"{day.month}/{day.day}", seconds.get(day)))
            day += timedelta(days=1)
    return rows


def _monthly_rows(analysis):
    return [
        _row(f"{item.month.year}/{item.month.month}", item.work_seconds if item.completed_days else None)
        for item in analysis.months
    ]
