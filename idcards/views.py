"""本人のデジタル社員証（E04）と、未ログインの QR 打刻（C04）。

管理者の発行・失効（A03）は management_views.py にある。
"""

import uuid
from functools import wraps

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from config.db_errors import SAVE_FAILURE_ERRORS, UNCONFIRMED_SAVE_MESSAGE, log_save_failure

from . import keys, qr, services

READER_COOKIE = "qr_reader"


def _owns_card(user):
    """技術管理用アカウントは社員証の対象外。"""
    return not (user.is_staff or user.is_superuser)


def _operation_id(value):
    try:
        return uuid.UUID(value)
    except (TypeError, ValueError, AttributeError):
        return None


# ------------------------------------------------------------------
# E04：デジタル社員証
# ------------------------------------------------------------------

@never_cache
@login_required
@require_GET
def card(request):
    employee = services.current_employee(request.user.pk)
    status = services.card_status(employee) if _owns_card(employee) else None
    return render(request, "idcards/card.html", {
        "employee": employee,
        "status": status,
    })


@never_cache
@login_required
@require_POST
def card_qr(request):
    """「QRを表示」「社員証画像を保存」のたびに、権限と状態を確認して返す。"""

    employee = services.current_employee(request.user.pk)
    status = services.card_status(employee)
    if not _owns_card(employee) or not status.is_valid:
        return JsonResponse(
            {"detail": "この社員証は使えません。画面を開き直して状態を確認してください。"}, status=409,
        )
    try:
        rows = services.qr_matrix(status.card)
    except services.CardError as exc:
        return JsonResponse({"detail": str(exc)}, status=409)
    return JsonResponse({"rows": rows, "card": status.token})


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
def card_stop(request):
    """紛失・誤送信時に、本人が社員証を停止する（確認画面をはさむ）。"""

    employee = services.current_employee(request.user.pk)
    status = services.card_status(employee)
    if request.method == "POST":
        operation_id = _operation_id(request.POST.get("operation_id"))
        if operation_id is None:
            messages.error(request, "操作IDが不正です。画面を開き直してください。")
            return redirect("idcards:card")
        try:
            services.stop_own_card(
                employee_id=employee.pk, operation_id=operation_id,
                expected_state=request.POST.get("state", ""),
            )
        except services.CardError as exc:
            messages.error(request, str(exc))
        except SAVE_FAILURE_ERRORS:
            log_save_failure("id_card_stop", actor_id=employee.pk)
            messages.error(request, UNCONFIRMED_SAVE_MESSAGE)
        else:
            messages.success(request, "社員証を停止しました。再発行は業務管理者に依頼してください。")
        return redirect("idcards:card")

    if status.card is None or status.card.revoked_at is not None:
        messages.info(request, "停止する社員証はありません。")
        return redirect("idcards:card")
    return render(request, "idcards/stop_confirm.html", {
        "employee": employee, "status": status, "operation_id": uuid.uuid4(),
    })


# ------------------------------------------------------------------
# C04：QR 打刻
# ------------------------------------------------------------------

def anonymous_only_api(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if request.user.is_authenticated:
            return JsonResponse({
                "result": "rejected", "title": "ログイン中はQR打刻できません",
                "message": "打刻ホームを利用してください。",
            }, status=403)
        return view(request, *args, **kwargs)

    return wrapped


def _set_reader_cookie(response, token):
    response.set_cookie(
        READER_COOKIE, token, path=reverse("idcards:reception"), httponly=True,
        samesite="Strict", secure=settings.SESSION_COOKIE_SECURE,
    )


@never_cache
@ensure_csrf_cookie
@require_GET
def reception(request):
    """保存したログイン情報は読まず、ログインセッションも作らない。"""

    if request.user.is_authenticated:
        messages.info(request, "ログイン中はQR打刻を使えません。打刻ホームから記録してください。")
        return redirect("attendance:home")
    response = render(request, "idcards/reception.html", {"reception_open": keys.reception_is_open()})
    if not request.COOKIES.get(READER_COOKIE):
        _set_reader_cookie(response, qr.new_reader_token())
    return response


@never_cache
@require_POST
@anonymous_only_api
def reception_start(request):
    token = request.COOKIES.get(READER_COOKIE) or qr.new_reader_token()
    try:
        operation_id = qr.start(token)
    except SAVE_FAILURE_ERRORS:
        log_save_failure("qr_start")
        return JsonResponse({
            "result": "rejected", "title": "読み取りを開始できませんでした",
            "message": "少し待ってからやり直すか、通常ログインを利用してください。",
        }, status=503)
    response = JsonResponse({"operation_id": str(operation_id)})
    _set_reader_cookie(response, token)
    return response


@sensitive_post_parameters("token")
@never_cache
@require_POST
@anonymous_only_api
def reception_action(request, action):
    operation_id = _operation_id(request.POST.get("operation_id"))
    request_id = _operation_id(request.POST.get("request_id"))
    if action not in qr.ACTIONS or operation_id is None or request_id is None:
        return JsonResponse({
            "result": "rejected", "title": "この操作は受け付けられません",
            "message": "画面を開き直してください。",
        }, status=400)
    try:
        status, body = qr.handle(
            request, reader_token=request.COOKIES.get(READER_COOKIE),
            action=action, operation_id=operation_id, request_id=request_id,
            token=request.POST.get("token", "")[:100] if action == "read" else "",
        )
    except SAVE_FAILURE_ERRORS:
        log_save_failure("qr_clock", action=action)
        return JsonResponse({
            "result": "unknown", "title": "記録できたか確認できません",
            "message": "もう一度読み取らず、通常ログインして打刻ホームの記録を確認してください。",
        }, status=503)
    return JsonResponse(body, status=status)
