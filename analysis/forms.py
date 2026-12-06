"""分析用参照情報の入力（23章「遅刻・早退・欠勤・残業」）。"""

from django import forms

from attendance.validation import is_employed_on

from .models import AnalysisReference

MAX_DAY_SECONDS = 24 * 60 * 60


class HoursField(forms.DecimalField):
    """時間（小数可）で入力し、秒で保存する。"""

    def __init__(self, **kwargs):
        super().__init__(min_value=0, max_value=24, decimal_places=2, max_digits=4, **kwargs)

    def clean(self, value):
        hours = super().clean(value)
        return None if hours is None else int(hours * 3600)


class AnalysisReferenceForm(forms.Form):
    work_date = forms.DateField(label="勤務日", widget=forms.DateInput(attrs={"type": "date"}))
    is_scheduled = forms.BooleanField(label="所定出勤日", required=False, initial=True)
    scheduled_start = forms.TimeField(label="所定開始", required=False, widget=forms.TimeInput(attrs={"type": "time"}))
    scheduled_end = forms.TimeField(label="所定終了", required=False, widget=forms.TimeInput(attrs={"type": "time"}))
    scheduled_hours = HoursField(label="所定実働（時間）", required=False)
    confirmed_absence = forms.BooleanField(label="確認済みの欠勤", required=False)
    exempted = forms.BooleanField(label="遅刻・早退の免除（承認済みの例外）", required=False)
    approved_overtime_hours = HoursField(label="承認済み残業（時間）", required=False)
    basis = forms.ChoiceField(label="根拠種別", choices=AnalysisReference.Basis.choices)
    reason = forms.CharField(label="登録・見直しの理由", max_length=500)

    def __init__(self, *args, employee=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.employee = employee
        for name, field in self.fields.items():
            css = "form-check-input" if isinstance(field, forms.BooleanField) else (
                "form-select" if isinstance(field, forms.ChoiceField) else "form-control"
            )
            field.widget.attrs.setdefault("class", css)

    def clean(self):
        data = super().clean()
        day = data.get("work_date")
        if day and self.employee is not None and not is_employed_on(self.employee, day):
            raise forms.ValidationError("在籍期間外の日は登録できません。")
        start, end = data.get("scheduled_start"), data.get("scheduled_end")
        if (start is None) != (end is None):
            raise forms.ValidationError("所定開始と所定終了は両方入力してください。")
        if start is not None and end is not None and start >= end:
            raise forms.ValidationError("所定開始は所定終了より前にしてください。")
        scheduled = data.get("scheduled_hours")
        if start is not None and end is not None and scheduled is not None:
            span = (end.hour * 3600 + end.minute * 60) - (start.hour * 3600 + start.minute * 60)
            if scheduled > span:
                raise forms.ValidationError("所定実働が所定開始〜終了の時間を超えています。")
        if not data.get("is_scheduled") and (start or end or scheduled):
            raise forms.ValidationError("所定出勤日でない日に所定時刻・所定実働は登録できません。")
        if data.get("confirmed_absence") and not data.get("is_scheduled"):
            raise forms.ValidationError("欠勤は所定出勤日だけに登録できます。")
        if data.get("confirmed_absence") and data.get("approved_overtime_hours"):
            raise forms.ValidationError("欠勤の日に承認済み残業は登録できません。")
        return data
