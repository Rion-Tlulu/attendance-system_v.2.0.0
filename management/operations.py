"""運用担当だけに許可する変更（端末管理・AI機能設定）の権限確認と再認証。"""

from django import forms
from django.contrib.auth import authenticate
from django.core.exceptions import PermissionDenied
from django.views.decorators.debug import sensitive_variables

from qrclock.services import is_operator


def require_operator(user):
    if not is_operator(user):
        raise PermissionDenied("この操作は、許可された運用担当だけが行えます。")


class OperationForm(forms.Form):
    """理由の入力と、本人のパスワードによる再認証を求めるフォーム。"""

    reason = forms.CharField(
        label="理由", max_length=500, widget=forms.Textarea(attrs={"rows": 2}),
    )
    current_password = forms.CharField(
        label="現在のパスワード（再認証）", strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "current-password"}),
    )

    def __init__(self, *args, request, **kwargs):
        self.request = request
        super().__init__(*args, **kwargs)

    @sensitive_variables()
    def clean(self):
        cleaned = super().clean()
        password = cleaned.get("current_password")
        # ほかの入力に誤りがある間は認証しない（失敗回数を増やさない）。
        if password and not self.errors:
            user = authenticate(
                self.request, username=self.request.user.employee_number, password=password,
            )
            if user is None or user.pk != self.request.user.pk:
                self.add_error("current_password", "パスワードを確認してください。")
        return cleaned
