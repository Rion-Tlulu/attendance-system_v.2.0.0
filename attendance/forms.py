"""社員画面のフォーム（打刻・年月選択）と、年月の共通検証。"""

import re
from datetime import date

from django import forms

from .models import ClockEvent

# 画面で扱える最後の対象月。
# 月次の集計・グラフ・前後月リンクは「翌月1日」を計算するため、
# 9999年12月を受け付けると date の上限（9999-12-31）を超えて 500 エラーになる。
# E02・A01・A04 の年月入力と URL はすべてこの上限で検証する。
LATEST_SUPPORTED_MONTH = date(9999, 11, 1)

OUT_OF_RANGE_MONTH_MESSAGE = "指定できない年月です。正しい年月を指定してください。"


def is_supported_month(value):
    """対象月（各月1日）が画面で扱える範囲かを返す。"""

    return value <= LATEST_SUPPORTED_MONTH


class ClockActionForm(forms.Form):
    """出退勤・休憩打刻の送信フォーム。"""

    action = forms.ChoiceField(choices=ClockEvent.Kind.choices, widget=forms.HiddenInput)

    operation_id = forms.UUIDField(widget=forms.HiddenInput)
    work_date = forms.DateField(widget=forms.HiddenInput)
    session_id = forms.IntegerField(required=False, min_value=1, widget=forms.HiddenInput)
    session_version = forms.IntegerField(required=False, min_value=1, widget=forms.HiddenInput)


class MonthSelectForm(forms.Form):
    """年月選択フォーム。"""

    month = forms.CharField(
        label="対象月",
        max_length=7,
        widget=forms.TextInput(
            attrs={"type": "month", "class": "month-input", "autocomplete": "off"}
        ),
    )

    def clean_month(self):
        value = self.cleaned_data["month"]

        if not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", value):
            raise forms.ValidationError("年月はYYYY-MM形式で入力してください。")

        try:
            target_month = date.fromisoformat(f"{value}-01")
        except ValueError as exc:
            raise forms.ValidationError("正しい年月を指定してください。") from exc

        if not is_supported_month(target_month):
            raise forms.ValidationError(OUT_OF_RANGE_MONTH_MESSAGE)

        return target_month
