"""Django のフォーム部品に Bootstrap のクラスを付ける。

テンプレートで {{ form.field }} と書いた入力欄にも、Bootstrap の見た目を当てるため。
accounts アプリの起動時（AccountsConfig.ready）に一度だけ有効にする。
"""

from django import forms
from django.forms.widgets import Input

TEXT_TYPES = {
    "text", "password", "email", "number", "date", "datetime-local", "month", "time",
    "search", "tel", "url", "file",
}


def bootstrap_class(widget):
    """部品の種類に合う Bootstrap のクラス。付けない場合は空。"""
    if isinstance(widget, (forms.CheckboxInput, forms.RadioSelect)):
        return "form-check-input"
    if isinstance(widget, forms.Select):
        return "form-select"
    if isinstance(widget, forms.Textarea):
        return "form-control"
    if isinstance(widget, Input) and widget.input_type in TEXT_TYPES:
        return "form-control"
    return ""


def install():
    original = forms.Widget.build_attrs
    if getattr(original, "bootstrap", False):
        return

    def build_attrs(self, base_attrs, extra_attrs=None):
        attrs = original(self, base_attrs, extra_attrs)
        name = bootstrap_class(self)
        classes = str(attrs.get("class", "")).split()
        if name and name not in classes:
            attrs["class"] = " ".join([name, *classes])
        return attrs

    build_attrs.bootstrap = True
    forms.Widget.build_attrs = build_attrs
