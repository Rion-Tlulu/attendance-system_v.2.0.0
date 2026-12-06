"""分析の対象期間（23章 F15-02）。

今月・前月・過去3か月・過去6か月・過去1年間・任意期間を、日本時間の勤務日で扱う。
- 過去 N か月は当月を含む直近 N 暦月。当月は現在日まで。
- 任意期間は 開始 ≦ 終了 ≦ 当日、最長 366 日。
"""

from dataclasses import dataclass
from datetime import date, timedelta

from django.utils import timezone

MAX_CUSTOM_DAYS = 366

PERIOD_CHOICES = [
    ("this_month", "今月"),
    ("last_month", "前月"),
    ("3m", "過去3か月"),
    ("6m", "過去6か月"),
    ("12m", "過去1年間"),
    ("custom", "任意期間"),
]
PERIOD_LABELS = dict(PERIOD_CHOICES)
DEFAULT_PERIOD = "this_month"


class PeriodError(ValueError):
    pass


@dataclass(frozen=True)
class Period:
    kind: str
    start: date
    end: date

    @property
    def label(self):
        return PERIOD_LABELS.get(self.kind, "任意期間")

    @property
    def range_label(self):
        return f"{self.start:%Y/%m/%d}〜{self.end:%Y/%m/%d}"

    @property
    def days(self):
        return (self.end - self.start).days + 1

    def query(self):
        """URL の検索条件（再表示・戻る操作用）。"""
        data = {"period": self.kind}
        if self.kind == "custom":
            data.update(start=self.start.isoformat(), end=self.end.isoformat())
        return data


def month_start(day):
    return day.replace(day=1)


def add_months(first_day, offset):
    month_index = first_day.year * 12 + first_day.month - 1 + offset
    return date(month_index // 12, month_index % 12 + 1, 1)


def month_end(first_day):
    return add_months(first_day, 1) - timedelta(days=1)


def iter_months(start, end):
    current = month_start(start)
    while current <= end:
        yield current
        current = add_months(current, 1)


def _parse_day(value, label):
    try:
        return date.fromisoformat((value or "").strip())
    except ValueError as exc:
        raise PeriodError(f"{label}を YYYY-MM-DD の形式で入力してください。") from exc


def resolve(kind, start=None, end=None, *, today=None):
    """期間の種類（と任意期間の開始・終了）から Period を返す。不正なら PeriodError。"""
    today = today or timezone.localdate()
    current = month_start(today)
    if kind in (None, ""):
        kind = DEFAULT_PERIOD
    if kind == "this_month":
        return Period(kind, current, today)
    if kind == "last_month":
        previous = add_months(current, -1)
        return Period(kind, previous, month_end(previous))
    if kind in {"3m", "6m", "12m"}:
        months = {"3m": 3, "6m": 6, "12m": 12}[kind]
        return Period(kind, add_months(current, -(months - 1)), today)
    if kind == "custom":
        start_day = _parse_day(start, "開始日")
        end_day = _parse_day(end, "終了日")
        if start_day > end_day:
            raise PeriodError("開始日は終了日以前にしてください。")
        if end_day > today:
            raise PeriodError("終了日は今日以前にしてください。")
        if (end_day - start_day).days + 1 > MAX_CUSTOM_DAYS:
            raise PeriodError(f"任意期間は最長 {MAX_CUSTOM_DAYS} 日です。")
        return Period(kind, start_day, end_day)
    raise PeriodError("分析期間を選んでください。")


def from_request(params, *, today=None):
    """GET の値から Period を作る。戻り値は (Period, エラー文)。エラー時は既定の期間を返す。"""
    try:
        return resolve(params.get("period"), params.get("start"), params.get("end"), today=today), ""
    except PeriodError as exc:
        return resolve(DEFAULT_PERIOD, today=today), str(exc)


def month_link_query(first_day, *, today=None):
    """A04・E02 の対象月から分析画面を開くときの検索条件。未来の月は None。"""
    today = today or timezone.localdate()
    current = month_start(today)
    first_day = month_start(first_day)
    if first_day > current:
        return None
    if first_day == current:
        return {"period": "this_month"}
    if first_day == add_months(current, -1):
        return {"period": "last_month"}
    return {"period": "custom", "start": first_day.isoformat(), "end": month_end(first_day).isoformat()}
