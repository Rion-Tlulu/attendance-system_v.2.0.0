"""ログイン画面から使う QRコード打刻（C04・C05）と、端末の設定。社員のログイン状態は作らない。"""

import uuid

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_GET, require_POST

from accounts import saved_login
from config.db_errors import SAVE_FAILURE_ERRORS, log_save_failure

from . import preservation, services, terminals
from .models import ClockTerminal

UNCONFIRMED_MESSAGE = (
    "打刻の結果を確認できませんでした。もう一度読み取らず、通常ログインで「最後の記録」を確認してください。"
)


@sensitive_variables("credential")
@never_cache
@require_GET
def scan(request):
    """C04：この端末で使う、一回限りの操作IDを発行してカメラ画面を表示する。"""
    if request.user.is_authenticated:
        messages.info(request, "QRコード打刻は、ログアウトしてからログイン画面で利用してください。")
        return redirect("attendance:home")
    terminal, credential = terminals.get_terminal(request), ""
    ready = preservation.is_ready()
    if terminal is None and ready and not settings.QR_REQUIRE_TERMINAL_REGISTRATION:
        terminal, credential = terminals.register_open_terminal()
    context = {"terminal": terminal}
    if terminal is None or terminal.status != ClockTerminal.Status.ACTIVE or not ready:
        context["unavailable_message"] = services.UNAVAILABLE_MESSAGE
        context["can_setup"] = terminal is None
    elif services.is_locked(terminal):
        context["unavailable_message"] = services.LOCKED_MESSAGE
    else:
        context["operation"] = services.start_operation(terminal)
    response = render(request, "qrclock/scan.html", context)
    if credential:
        terminals.set_cookie(response, credential)
    return response


@sensitive_post_parameters("code")
@sensitive_variables()
@never_cache
@require_POST
def punch(request):
    """C04 の読み取り結果を受け取り、出勤・退勤を判定して記録する。"""
    terminal = terminals.get_terminal(request)
    if terminal is None or request.user.is_authenticated:
        return _failure(services.UNAVAILABLE_MESSAGE)
    try:
        operation_id = uuid.UUID(request.POST.get("operation_id", ""))
    except ValueError:
        return _failure(services.EXPIRED_MESSAGE)
    try:
        result = services.punch(
            terminal_id=terminal.pk, operation_id=operation_id, code=request.POST.get("code", ""),
        )
    except SAVE_FAILURE_ERRORS:
        log_save_failure("qr_clock")
        return JsonResponse({"ok": False, "message": UNCONFIRMED_MESSAGE}, status=503)
    if not result.ok:
        return _failure(result.message)
    recorded_at = timezone.localtime(result.recorded_at)
    return JsonResponse({
        "ok": True, "kind": result.kind_label, "time": recorded_at.strftime("%H:%M"),
        "datetime": recorded_at.isoformat(),
        "employee_number": result.employee.employee_number,
        "employee_name": result.employee.display_name,
        "greeting": result.greeting,
    })


def _failure(message):
    return JsonResponse({"ok": False, "message": message}, status=400)


class SetupForm(forms.Form):
    code = forms.CharField(
        label="設定コード", max_length=40,
        widget=forms.TextInput(attrs={"autocomplete": "off", "autocapitalize": "characters"}),
    )


@sensitive_post_parameters("code")
@sensitive_variables("credential")
@never_cache
def setup(request):
    """運用担当が発行した設定コードで、このブラウザーを打刻端末として登録する。

    運用担当が端末の登録直後に「このPCを打刻端末にする」を押した場合は、ログイン中に送信される。
    """
    if request.user.is_authenticated and request.method != "POST":
        messages.info(request, "端末の設定は、ログアウトしてから行ってください。")
        return redirect("attendance:home")
    form = SetupForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        current = terminals.get_terminal(request)
        if (
            current is not None and current.status == ClockTerminal.Status.ACTIVE
            and current.kind != ClockTerminal.Kind.OPEN
        ):
            form.add_error(None, "この端末は登録済みです。変更する場合は、先に運用担当が無効化してください。")
        else:
            terminal, credential = terminals.activate(request, form.cleaned_data["code"])
            if terminal is None:
                form.add_error("code", "設定コードが正しくないか、期限が切れています。運用担当へ確認してください。")
            else:
                # 打刻端末に、登録した人のログイン状態を残さない。
                logout(request)
                messages.success(request, f"この端末を「{terminal.name}」として登録しました。")
                response = redirect("accounts:login")
                terminals.set_cookie(response, credential)
                # 以前の利用者が保存したログイン情報を残さない。
                saved_login.discard_cookie(response)
                return response
    return render(request, "qrclock/setup.html", {"form": form})
