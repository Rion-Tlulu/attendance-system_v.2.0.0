"""分析の対象期間と、分析用参照情報の入力。"""

from datetime import timedelta

from django import forms
from django.utils import timezone

from attendance.validation import is_employed_on

from .aggregate import month_end, previous_month
from .models import AnalysisReference

MAX_DAYS = 366
PERIODS = (
    ("this_month", "今月"),
    ("last_month", "前月"),
    ("3months", "過去3か月"),
    ("6months", "過去6か月"),
    ("12months", "過去1年間"),
    ("custom", "任意期間"),
)


def period_range(key, today):
    """期間の開始日・終了日。過去Nか月は、今日までの当月を含む直近N暦月。"""
    month = today.replace(day=1)
    if key == "last_month":
        start = previous_month(month)
        return start, month_end(start)
    for _ in range({"3months": 2, "6months": 5, "12months": 11}.get(key, 0)):
        month = previous_month(month)
    return month, today


class PeriodForm(forms.Form):
    period = forms.ChoiceField(label="対象期間", choices=PERIODS)
    start = forms.DateField(
        label="開始日", required=False, widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )
    end = forms.DateField(
        label="終了日", required=False, widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )

    def clean(self):
        cleaned = super().clean()
        today = timezone.localdate()
        if cleaned.get("period") != "custom":
            if cleaned.get("period"):
                cleaned["start"], cleaned["end"] = period_range(cleaned["period"], today)
            return cleaned
        if self.errors:
            return cleaned
        start, end = cleaned.get("start"), cleaned.get("end")
        if not start or not end:
            raise forms.ValidationError("任意期間では、開始日と終了日を入力してください。")
        if start > end:
            raise forms.ValidationError("開始日は終了日以前にしてください。")
        if end > today:
            raise forms.ValidationError("終了日は今日以前にしてください。")
        if (end - start).days >= MAX_DAYS:
            raise forms.ValidationError(f"期間は{MAX_DAYS}日以内にしてください。")
        return cleaned


def read_period(data, default="last_month"):
    """(フォーム, 開始日, 終了日) を返す。入力に誤りがあるときは既定の期間を使う。"""
    if "period" in data:
        form = PeriodForm(data)
        if form.is_valid():
            return form, form.cleaned_data["start"], form.cleaned_data["end"]
    else:
        form = PeriodForm(initial={"period": default})
    start, end = period_range(default, timezone.localdate())
    return form, start, end


class ReferenceForm(forms.Form):
    """期間内の選んだ曜日に、同じ参照情報をまとめて登録する。"""

    WEEKDAYS = [(str(i), label) for i, label in enumerate("月火水木金土日")]

    start = forms.DateField(label="開始日", widget=forms.DateInput(attrs={"type": "date"}))
    end = forms.DateField(label="終了日", widget=forms.DateInput(attrs={"type": "date"}))
    weekdays = forms.MultipleChoiceField(
        label="対象の曜日", choices=WEEKDAYS, initial=[key for key, _ in WEEKDAYS],
        widget=forms.CheckboxSelectMultiple,
    )
    is_workday = forms.BooleanField(label="所定出勤日", required=False, initial=True)
    scheduled_start = forms.TimeField(
        label="所定開始", required=False, widget=forms.TimeInput(attrs={"type": "time"}))
    scheduled_end = forms.TimeField(
        label="所定終了", required=False, widget=forms.TimeInput(attrs={"type": "time"}))
    scheduled_minutes = forms.IntegerField(
        label="所定実働（分）", required=False, min_value=1, max_value=1440)
    absence = forms.ChoiceField(label="欠勤", choices=AnalysisReference.Absence.choices, required=False)
    is_exempt = forms.BooleanField(label="遅刻・早退を免除する（承認済みの例外）", required=False)
    overtime_minutes = forms.IntegerField(
        label="承認済み残業（分）", required=False, min_value=0, max_value=1440, initial=0)
    source = forms.ChoiceField(label="入力元", choices=AnalysisReference.Source.choices)
    reason = forms.CharField(label="理由", max_length=500, widget=forms.Textarea(attrs={"rows": 2}))

    def __init__(self, *args, employee, **kwargs):
        self.employee = employee
        super().__init__(*args, **kwargs)

    def clean(self):
        cleaned = super().clean()
        if self.errors:
            return cleaned
        start, end = cleaned["start"], cleaned["end"]
        if start > end:
            raise forms.ValidationError("開始日は終了日以前にしてください。")
        if (end - start).days >= MAX_DAYS:
            raise forms.ValidationError(f"期間は{MAX_DAYS}日以内にしてください。")
        days = [start + timedelta(days=offset) for offset in range((end - start).days + 1)]
        days = [day for day in days if str(day.weekday()) in cleaned["weekdays"]]
        if not days:
            raise forms.ValidationError("期間内に、選んだ曜日の日がありません。")
        if not all(is_employed_on(self.employee, day) for day in days):
            raise forms.ValidationError("在籍期間外の日には登録できません。期間を見直してください。")
        times = (cleaned["scheduled_start"], cleaned["scheduled_end"], cleaned["scheduled_minutes"])
        if cleaned["is_workday"]:
            if not all(times):
                raise forms.ValidationError("所定出勤日では、所定の開始・終了・実働を入力してください。")
            span = _minutes(times[1]) - _minutes(times[0])
            span += 1440 if span <= 0 else 0  # 翌日に終わる勤務
            if cleaned["scheduled_minutes"] > span:
                raise forms.ValidationError("所定実働は、所定の開始から終了までの時間以内にしてください。")
        elif any(times) or cleaned["absence"]:
            raise forms.ValidationError("所定出勤日ではない日には、所定時刻・所定実働・欠勤を登録できません。")
        cleaned["days"] = days
        return cleaned


def _minutes(value):
    return value.hour * 60 + value.minute
