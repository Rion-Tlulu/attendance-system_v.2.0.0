"""無効化・再割当された共用端末のセッションを失効させる（11章）。

運用担当が共用端末を無効化すると、その端末の QR 要求と共用セッションを失効させる。
端末の Cookie があるリクエストだけを照合する（通常のブラウザーでは DB を参照しない）。
"""

from django.contrib import messages
from django.contrib.auth import logout
from django.http import JsonResponse
from django.shortcuts import redirect

from .devices import DEVICE_COOKIE, registration_for

MESSAGE = "この共用端末の登録は無効になったため、ログアウトしました。運用担当に確認してください。"


class SharedDeviceSessionMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        if (
            user is not None
            and user.is_authenticated
            and request.COOKIES.get(DEVICE_COOKIE)
            and registration_for(request).invalid_shared
        ):
            logout(request)
            if "application/json" in request.headers.get("Accept", "") or request.headers.get("X-Login-Mode"):
                return JsonResponse({"detail": MESSAGE}, status=401)
            messages.error(request, MESSAGE)
            return redirect("accounts:login")
        return self.get_response(request)
