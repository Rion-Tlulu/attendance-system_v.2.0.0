"""共用端末のログイン状態を、端末の有効状態に合わせて終了させる。"""

from django.contrib import messages
from django.contrib.auth import logout
from django.http import JsonResponse
from django.shortcuts import redirect

from . import preservation
from .models import ClockTerminal


class SharedTerminalSessionMiddleware:
    """共用端末で始めたセッションは、端末の無効化・利用者の切替・復元で使えなくする。"""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        registered = request.session.get(preservation.SESSION_TERMINAL_KEY)
        if registered and request.user.is_authenticated and not self._is_valid(registered):
            logout(request)
            if "application/json" in request.headers.get("Accept", ""):
                return JsonResponse({"detail": "ログインし直してください。"}, status=403)
            messages.info(
                request, "この共用端末のログイン状態が終了しました。もう一度ログインしてください。",
            )
            return redirect("accounts:login")
        return self.get_response(request)

    @staticmethod
    def _is_valid(registered):
        terminal_id, generation = registered
        return ClockTerminal.objects.filter(
            pk=terminal_id, generation=generation, status=ClockTerminal.Status.ACTIVE,
        ).exists() and not preservation.is_on_hold()
