
import re

from django import forms
from django.contrib.auth.signals import user_login_failed
from django.core.validators import RegexValidator
from django.contrib.auth.forms import (
    AuthenticationForm,
    PasswordChangeForm,
)


class EmployeeAuthenticationForm(AuthenticationForm):
    """社員番号によるログインフォーム。"""

    # 11章：アカウントの有無や停止状態は表示せず、共通の文言で案内する（画面設計 C01）。
    LOGIN_ERROR_MESSAGE = "社員番号またはパスワードを確認してください。"
    error_messages = {
        "invalid_login": LOGIN_ERROR_MESSAGE,
        "inactive": LOGIN_ERROR_MESSAGE,
    }

    # 社員番号は半角数字だけを受け付ける（画面では数字キーボードを出し、数字以外は入力時に取り除く。login.js）。
    EMPLOYEE_NUMBER_FORMAT_MESSAGE = "半角数字で入力してください。"
    EMPLOYEE_NUMBER_PATTERN = re.compile(r"\A[0-9]+\Z")

    username = forms.CharField(
        label="社員番号",
        max_length=20,
        validators=[RegexValidator(EMPLOYEE_NUMBER_PATTERN, EMPLOYEE_NUMBER_FORMAT_MESSAGE)],
        widget=forms.TextInput(
            attrs={
                # 保存と入力はアプリで行う（accounts/saved_login.py）。
                # ブラウザーの自動入力は使わない指定（従わないブラウザーもある）。
                "autocomplete": "off",
                "inputmode": "numeric",
                "pattern": "[0-9]*",
                "data-digits-only": "",
                "aria-describedby": "username-help",
                "autofocus": True,
            }
        ),
    )

    password = forms.CharField(
        label="パスワード",
        strip=False,
        widget=forms.PasswordInput(
            attrs={
                "autocomplete": "off",
            }
        ),
    )

    # 11章：C01 のパスワード欄の下に置く。初期オフ。認証に成功した場合に、
    # 社員番号とパスワードをアプリで保存する。自動ログインはしない。
    remember_login = forms.BooleanField(
        label="ログイン情報を保存する",
        required=False,
        initial=False,
        widget=forms.CheckboxInput(
            attrs={
                "aria-describedby": "remember-login-help",
                "data-remember-login": "",
            }
        ),
    )


    def clean(self):
        # 半角数字以外の社員番号は認証せずに断るが、これまでどおり認証失敗として
        # 監査履歴と django-axes の試行回数に残す（値は「（未登録の入力）」に置き換えて記録される）。
        entered = (self.data.get(self.add_prefix("username")) or "").strip()
        if entered and "username" in self.errors and not self.EMPLOYEE_NUMBER_PATTERN.fullmatch(entered):
            user_login_failed.send(sender=__name__, credentials={"username": entered}, request=self.request)
            return self.cleaned_data
        return super().clean()


class EmployeePasswordChangeForm(PasswordChangeForm):
    """本人によるパスワード変更フォーム。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.fields["old_password"].label = (
            "現在のパスワード"
        )
        self.fields["new_password1"].label = (
            "新しいパスワード"
        )
        self.fields["new_password2"].label = (
            "新しいパスワード（確認）"
        )

        self.fields["old_password"].widget.attrs.update({
            "autocomplete": "current-password",
        })

        self.fields["new_password1"].widget.attrs.update({
            "autocomplete": "new-password",
            # 15章：入力前に 8〜16 文字の範囲を示す（password_fields.html の説明と関連付け）。
            "aria-describedby": "id_new_password1-range id_new_password1_helptext",
        })

        self.fields["new_password2"].widget.attrs.update({
            "autocomplete": "new-password",
        })
