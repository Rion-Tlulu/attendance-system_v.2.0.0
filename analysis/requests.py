"""E05・A08 で共通に使う、年月の読み取り・権限の再確認・JSON の応答。"""

import uuid

from django.contrib.auth import HASH_SESSION_KEY, get_user_model
from django.http import JsonResponse
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from attendance.forms import MonthSelectForm
from attendance.reporting import adjacent_month
from management.access import is_active_business_admin

from . import ollama, runner

LOGIN_MESSAGE = "ログインの状態を確認できませんでした。ログインし直してください。"
FORBIDDEN_MESSAGE = "AI勤怠分析を利用する権限がありません。"
BAD_REQUEST_MESSAGE = "分析の対象を確認できませんでした。画面を開き直してください。"


def is_technical_account(user):
    """技術管理用アカウントは、本人の勤怠も分析の対象外。"""

    return user.is_staff or user.is_superuser


def can_analyze(user, *, as_admin):
    if not user.is_authenticated or not user.is_active or user.must_change_password:
        return False
    if is_technical_account(user):
        return False
    return is_active_business_admin(user) if as_admin else True


def current_month():
    return timezone.localdate().replace(day=1)


def selected_month(data):
    """（フォーム, 対象月）を返す。未指定は当月。不正な年月と未来の月は None。"""

    this_month = current_month()
    if "month" in data:
        form = MonthSelectForm(data)
        month = form.cleaned_data["month"] if form.is_valid() else None
        if month is not None and month > this_month:
            form.add_error("month", "未来の月は選べません。当月までの年月を指定してください。")
            month = None
    else:
        month = this_month
        form = MonthSelectForm(initial={"month": month.strftime("%Y-%m")})
    form.fields["month"].widget.attrs["max"] = this_month.strftime("%Y-%m")
    return form, month


def month_links(month):
    """前月・翌月のリンク。翌月は当月まで（未来の月は選べない）。"""

    if month is None:
        return {"month": None}
    return {
        "month": month,
        "form_month": month.strftime("%Y-%m"),
        "previous_month": adjacent_month(month, -1),
        "next_month": adjacent_month(month, 1) if month < current_month() else None,
    }


def panel_context(summary):
    """参考情報のカードの初期状態。設定が済んでいないことは、通信せずに分かる。"""

    if summary is None:
        return {"summary": None}
    if summary.blocked_reason:
        state = "blocked"
    else:
        state = "ready" if ollama.is_configured() else "unavailable"
    return {"summary": summary, "panel_state": state}


# ----------------------------------------
# JSON の応答
# ----------------------------------------


# 画面で案内する次の操作
_ACTIONS = {
    ollama.SETUP: "setup",
    runner.STALE: "reload",
    runner.NO_DATA: "reload",
    runner.FORBIDDEN: "none",
}


def error_response(code, message, *, status=409):
    return JsonResponse(
        {"code": code, "message": message, "action": _ACTIONS.get(code, "retry")}, status=status
    )


def rejection(request, *, as_admin):
    """分析の要求を受け付けられない場合の応答。受け付けられるなら None。"""

    if not request.user.is_authenticated:
        return JsonResponse(
            {"code": "login", "message": LOGIN_MESSAGE, "action": "none"}, status=403
        )
    if not can_analyze(request.user, as_admin=as_admin):
        return error_response(runner.FORBIDDEN, FORBIDDEN_MESSAGE, status=403)
    return None


def still_allowed(request, *, as_admin):
    """結果を返す直前に、ログイン・利用状態・権限を DB で確かめる関数を作る。"""

    actor_id = request.user.pk
    session_key = request.session.session_key
    session_hash = request.session.get(HASH_SESSION_KEY, "")

    def check():
        user = get_user_model().objects.filter(pk=actor_id).first()
        return (
            user is not None
            and can_analyze(user, as_admin=as_admin)
            and request.session.exists(session_key)
            and constant_time_compare(session_hash, user.get_session_auth_hash())
        )

    return check


def _run_id(data):
    try:
        return uuid.UUID(data.get("run_id", ""))
    except (TypeError, ValueError):
        return None


def run_response(request, *, scope, employee_id, as_admin):
    """分析を実行し、検証済みの文だけを JSON で返す。"""

    _form, month = selected_month(request.POST)
    run_id = _run_id(request.POST)
    if "month" not in request.POST or month is None or run_id is None:
        return error_response("bad_request", BAD_REQUEST_MESSAGE, status=400)
    try:
        lines = runner.run_analysis(
            actor_id=request.user.pk, run_id=run_id, scope=scope, month=month,
            employee_id=employee_id, token=request.POST.get("token", ""),
            still_allowed=still_allowed(request, as_admin=as_admin),
        )
    except (ollama.OllamaError, runner.AnalysisError) as exc:
        status = 403 if exc.code == runner.FORBIDDEN else 409
        return error_response(exc.code, str(exc), status=status)
    return JsonResponse({"lines": lines})


def cancel_response(request):
    run_id = _run_id(request.POST)
    if run_id is None:
        return error_response("bad_request", BAD_REQUEST_MESSAGE, status=400)
    return JsonResponse({"cancelled": runner.cancel(request.user.pk, run_id)})


