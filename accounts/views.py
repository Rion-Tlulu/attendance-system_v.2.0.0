from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth import get_user_model, login as auth_login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import (
    LoginView,
    LogoutView,
    PasswordChangeView,
)
from django.db import transaction
from django.http import HttpResponseRedirect, JsonResponse
from django.shortcuts import render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from qrclock import terminals
from config.db_errors import SAVE_FAILURE_ERRORS, UNCONFIRMED_SAVE_MESSAGE, log_save_failure

from . import saved_login
from .forms import (
    EmployeeAuthenticationForm,
    EmployeePasswordChangeForm,
)


@method_decorator(never_cache, name="dispatch")
class EmployeeLoginView(LoginView):
    """社員用ログイン画面。期限切れ初期パスワードではログインさせない。"""

    template_name = "accounts/login.html"
    authentication_form = EmployeeAuthenticationForm

    # login.js が送るヘッダー。この場合は画面を作り直さず、結果を JSON で返す。
    # 認証に失敗しても画面を移動せずに、エラー欄へ理由を表示するため。
    SCRIPT_LOGIN_HEADER = "X-Login-Mode"
    SCRIPT_LOGIN_VALUE = "fetch"

    @classmethod
    def is_script_login(cls, request):
        """login.js からの送信か（ロック時の応答 accounts/lockout.py でも使う）。"""
        return request.headers.get(cls.SCRIPT_LOGIN_HEADER) == cls.SCRIPT_LOGIN_VALUE

    def dispatch(self, request, *args, **kwargs):
        # 11章：遷移元ではなく、このブラウザーの端末登録で共用・専用を判定する。
        self.terminal_policy = terminals.login_policy(request)
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        return super().get_context_data(terminal_policy=self.terminal_policy, **kwargs)

    def post(self, request, *args, **kwargs):
        if not self.terminal_policy.blocked:
            return super().post(request, *args, **kwargs)
        # 無効・照合待ちの共用端末では、認証そのものを行わない。
        if self.is_script_login(request):
            return JsonResponse({"ok": False, "errors": [terminals.BLOCKED_MESSAGE]}, status=403)
        messages.error(request, terminals.BLOCKED_MESSAGE)
        return HttpResponseRedirect(reverse("accounts:login"))

    def get(self, request, *args, **kwargs):
        """このブラウザーに保存した内容があれば、入力欄に表示する。自動ログインはしない。"""
        if self.terminal_policy.shared or self.terminal_policy.detached:
            response = super().get(request, *args, **kwargs)
            terminals.apply_login_policy(request, response, self.terminal_policy)
            return response
        self.saved_credential, discard = saved_login.load(request)
        response = super().get(request, *args, **kwargs)
        if discard:
            saved_login.discard_cookie(response)
        return response

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        if self.terminal_policy.shared:
            # 共用端末では保存欄を出さず、送信されても保存しない。
            del form.fields["remember_login"]
        # 表示（GET）のときだけ。送信された内容を保存した内容に置き換えない。
        credential = getattr(self, "saved_credential", None)
        if credential:
            form.initial.update(
                username=credential.employee_number,
                password=credential.password,
                remember_login=True,
            )
            form.fields["password"].widget.render_value = True
        return form

    def form_invalid(self, form):
        if self.is_script_login(self.request):
            # 認証失敗時は共通の案内だけを返す（アカウントの有無・停止状態は返さない）。
            errors = [str(error) for error in form.non_field_errors()]
            for name in ("username", "password"):
                errors.extend(
                    f"{form.fields[name].label}：{error}" for error in form.errors.get(name, [])
                )
            return JsonResponse(
                {"ok": False, "errors": errors or [form.LOGIN_ERROR_MESSAGE]},
                status=400,
            )
        return super().form_invalid(form)

    def form_valid(self, form):
        user = form.get_user()
        expires_at = getattr(user, "initial_password_expires_at", None)
        if (
            user.must_change_password
            and expires_at is not None
            and timezone.now() >= expires_at
        ):
            form.add_error(
                None,
                "初期パスワードの有効期限が切れています。"
                "管理担当者へ再発行を依頼してください。",
            )
            return self.form_invalid(form)
        if self.is_script_login(self.request):
            auth_login(self.request, user)
            response = JsonResponse({"ok": True, "redirect": self.get_success_url()})
        else:
            response = super().form_valid(form)
        terminals.register_login(self.request, self.terminal_policy.terminal)
        self._update_saved_login(response, form, user)
        return response

    def _update_saved_login(self, response, form, user):
        """ログインに成功した後で、保存した内容を更新する。"""
        if not form.cleaned_data.get("remember_login"):
            saved_login.forget(self.request, response)
        elif not user.must_change_password:
            # 初期パスワードは、すぐに変更するため保存しない。
            saved_login.remember(self.request, response, user, form.cleaned_data["password"])

    def get_success_url(self):
        user = self.request.user
        if user.is_authenticated and user.must_change_password:
            return reverse("accounts:password_change")
        return super().get_success_url()


@method_decorator(never_cache, name="dispatch")
class EmployeePasswordChangeView(PasswordChangeView):
    """本人によるパスワード変更。変更必須・期限を同時に解除する。"""

    template_name = "accounts/password_change.html"
    form_class = EmployeePasswordChangeForm
    success_url = reverse_lazy("attendance:home")

    def form_valid(self, form):
        try:
            return self._save_password(form)
        except SAVE_FAILURE_ERRORS:
            # ロールバック済み。旧パスワードのままの可能性があるため成功と表示しない。
            log_save_failure("password_change", employee_id=self.request.user.pk)
            form.add_error(None, UNCONFIRMED_SAVE_MESSAGE)
            return self.form_invalid(form)

    def _save_password(self, form):
        with transaction.atomic():
            current = get_user_model().objects.select_for_update().get(pk=self.request.user.pk)
            expires_at = current.initial_password_expires_at
            if (current.must_change_password and expires_at is not None
                    and timezone.now() >= expires_at):
                logout(self.request)
                messages.error(self.request, "初期パスワードの期限が切れています。再発行を依頼してください。")
                return HttpResponseRedirect(reverse("accounts:login"))
            if current.password != self.request.user.password:
                logout(self.request)
                messages.error(self.request, "認証情報が更新されました。もう一度ログインしてください。")
                return HttpResponseRedirect(reverse("accounts:login"))
            user = form.save()
            user.must_change_password = False
            user.initial_password_issued_at = None
            user.initial_password_expires_at = None
            user.save(update_fields=[
                "must_change_password",
                "initial_password_issued_at",
                "initial_password_expires_at",
            ])

        # パスワード変更後も本人の現在のセッションは維持する。
        update_session_auth_hash(self.request, user)
        messages.success(self.request, "パスワードを変更しました。")
        return HttpResponseRedirect(self.get_success_url())


class EmployeeLogoutView(LogoutView):
    """ログアウト処理。"""

    next_page = reverse_lazy("accounts:login")


def account_context(employee):
    """アカウント画面に表示する本人の情報（社員画面・管理者画面で共通）。"""
    department = getattr(employee, "department", None)
    department_label = str(department) if department else "未設定"
    is_business_admin = bool(
        getattr(employee, "is_business_admin", False)
    )
    account_role = (
        "管理者権限あり" if is_business_admin else "一般社員"
    )
    display_name = getattr(employee, "display_name", "")
    if not display_name:
        display_name = (
            employee.get_full_name() or employee.employee_number
        )

    return {
        "employee_number": employee.employee_number,
        "display_name": display_name,
        "department_label": department_label,
        "account_role": account_role,
        "is_business_admin": is_business_admin,
        "account_active": employee.is_active,
        "password_form": EmployeePasswordChangeForm(user=employee),
    }


@never_cache
@require_GET
def session_check(request):
    """共用端末で画面に戻ったとき、ログイン中の利用者が変わっていないかを確認する（app.js）。"""
    return JsonResponse({
        "employee_number": request.user.employee_number if request.user.is_authenticated else "",
    })


@never_cache
@login_required
@require_GET
def account_overview(request):
    """社員画面のアカウント情報と使い方を表示する。"""
    return render(request, "accounts/overview.html", account_context(request.user))


@never_cache
@login_required
@require_GET
def usage_guide(request):
    """勤怠管理システムの使い方を表示する。"""
    return render(request, "accounts/guide.html")
