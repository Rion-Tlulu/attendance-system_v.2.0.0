"""C04 QR コード打刻・C05 打刻結果・打刻端末の設定（22章）。

ログインしていない状態で使う画面。社員ログインセッションは作らない。
"""

import uuid
from datetime import time

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from accounts import saved_login

from . import clocking, devices
from .models import ClockDevice
from .services import service_suspended

RESULT_TAG = "qr-result"
SCRIPT_HEADER = "X-QR-Mode"


def _is_script(request):
    return request.headers.get(SCRIPT_HEADER) == "fetch"


def _no_store(response):
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    return response


def _scan_context(request, *, shared_entry, error="", registration=None):
    registration = registration or devices.registration_for(request)
    token = clocking.browser_token(request) or clocking.new_browser_token()
    blocked = ""
    if registration.device is not None and not registration.valid:
        blocked = "この端末の登録は無効です。通常ログインで打刻するか、運用担当に確認してください。"
    elif shared_entry and not registration.is_shared:
        blocked = "この入口は登録済みの共用 PC だけで使えます。通常のログイン画面から操作してください。"
    else:
        blocked = service_suspended()
    operation = None
    if not blocked:
        operation = clocking.issue_operation(token, registration, shared_entry=shared_entry)
    return token, {
        "operation_id": str(operation.operation_id) if operation else "",
        "blocked_message": blocked,
        "error_message": error,
        "registration": registration if registration.valid else None,
        "shared_entry": shared_entry,
        "login_url": reverse("accounts:login"),
    }


def _render_scan(request, *, shared_entry, error="", status=200):
    if request.user.is_authenticated:
        messages.info(request, "ログイン中は QR 打刻を使えません。打刻ホームから打刻してください。")
        return redirect("attendance:home")
    token, context = _scan_context(request, shared_entry=shared_entry, error=error)
    response = render(request, "qrcards/scan.html", context, status=status)
    clocking.set_browser_cookie(response, token)
    if context["registration"] is not None:
        devices.touch(context["registration"].device)
    return _no_store(response)


@never_cache
@require_http_methods(["GET"])
def scan(request):
    """C04：通常入口。端末の事前登録なしでカメラを起動する。"""
    return _render_scan(request, shared_entry=False)


@never_cache
@require_http_methods(["GET"])
def shared_scan(request):
    """共用専用の入口。有効な共用登録のブラウザーだけが使える（11章）。"""
    return _render_scan(request, shared_entry=True)


@never_cache
@require_POST
def submit(request):
    """読取結果の送信。種別はサーバーが判定する（クライアントの指定は受け付けない）。"""
    if request.user.is_authenticated:
        if _is_script(request):
            return JsonResponse({"ok": False, "message": "ログイン中は QR 打刻を使えません。"}, status=403)
        return redirect("attendance:home")
    token = clocking.browser_token(request)
    registration = devices.registration_for(request)
    try:
        operation_id = uuid.UUID(request.POST.get("operation_id", ""))
    except ValueError:
        operation_id = None
    qr_value = request.POST.get("qr_value", "").strip()[: 200]
    if not token:
        token = clocking.new_browser_token()
    outcome = clocking.process_scan(
        request, token=token, registration=registration,
        operation_id=operation_id, qr_value=qr_value,
    )
    if outcome.ok:
        prefix = "保存済みの" if outcome.replay else ""
        # 受け渡すのは「種別|時刻|種別コード|社員 ID」だけ（氏名は C05 の表示時に DB から引く）。
        messages.success(
            request,
            f"{prefix}{outcome.kind_label}を記録しました|{outcome.time_label}|{outcome.kind}|{outcome.employee_id or ''}",
            extra_tags=RESULT_TAG,
        )
        if _is_script(request):
            response = JsonResponse({"ok": True, "redirect": reverse("qrcards:result")})
        else:
            response = redirect("qrcards:result")
        clocking.set_browser_cookie(response, token)
        return _no_store(response)

    if _is_script(request):
        response = JsonResponse({
            "ok": False,
            "message": outcome.message,
            "operation_id": outcome.retry_operation_id,
            "unknown": bool(outcome.extra.get("unknown")),
        }, status=409 if outcome.extra.get("unknown") else 400)
        clocking.set_browser_cookie(response, token)
        return _no_store(response)
    return _render_scan(request, shared_entry=False, error=outcome.message, status=400)


@never_cache
@require_http_methods(["GET"])
def result(request):
    """C05：保存結果・種別・時刻を一度だけ表示する。再読み込み・戻る・別端末では再表示しない。"""
    found = None
    for message in messages.get_messages(request):
        if RESULT_TAG in message.extra_tags:
            found = str(message)
    if found is None:
        return redirect("accounts:login")
    label, time_label, kind, employee_id = (found.split("|") + ["", "", "", ""])[:4]
    employee = (
        get_user_model().objects.filter(pk=employee_id, is_active=True).first()
        if employee_id.isdigit() else None
    )
    greeting_text = ""
    hour, _, minute = time_label.partition(":")
    if employee is not None and hour.isdigit() and minute.isdigit():
        # 時刻の形が想定外（HH:MM 以外）のときは、あいさつを出さずに結果だけを表示する。
        greeting_text = clocking.greeting(kind, time(int(hour) % 24, int(minute) % 60))
    response = render(request, "qrcards/result.html", {
        "result_label": label, "time_label": time_label,
        # 本人確認のため氏名とあいさつを表示する（例：山田 太郎さん。おはようございます。…）。
        "employee_name": employee.display_name if employee else "",
        "greeting": greeting_text,
        # 文の途中で改行しないよう、あいさつは文ごとに分けて表示する。
        "greeting_lines": [f"{part}。" for part in greeting_text.split("。") if part],
        "return_seconds": 10, "login_url": reverse("accounts:login"),
        # C05 は結果を本文に表示するため、結果を受け渡したメッセージを共通の通知欄に重ねて出さない。
        "suppress_messages": True,
    })
    return _no_store(response)


@never_cache
@require_http_methods(["GET", "POST"])
def device_setup(request):
    """運用担当が発行した一回限りの設定コードで、このブラウザーを打刻端末に登録する。"""
    error = ""
    keys = [f"setup-ip:{request.META.get('REMOTE_ADDR', '')}"[:80]]
    if request.method == "POST":
        if clocking.is_locked(keys):
            error = "設定コードの入力に続けて失敗したため、しばらく登録できません。"
        else:
            try:
                device, secret = devices.activate_with_code(request.POST.get("setup_code", ""))
            except devices.DeviceError as exc:
                clocking.register_failure(keys)
                error = str(exc)
            else:
                clocking.reset_failures(keys)
                response = render(request, "qrcards/device_setup_done.html", {"device": device})
                devices.set_device_cookie(response, device, secret)
                if device.kind == ClockDevice.Kind.SHARED:
                    # 共用端末では、このブラウザーに保存したログイン情報を無効にする（11章）。
                    saved_login.forget(request, response)
                return _no_store(response)
    response = render(request, "qrcards/device_setup.html", {"error": error}, status=400 if error else 200)
    return _no_store(response)
