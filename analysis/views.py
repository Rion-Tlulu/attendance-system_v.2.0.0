"""E05：自分のAI勤怠分析（F17）。対象はログイン中の本人だけ。"""

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from .requests import (
    FORBIDDEN_MESSAGE,
    can_analyze,
    cancel_response,
    error_response,
    month_links,
    panel_context,
    rejection,
    run_response,
    selected_month,
)
from .runner import FORBIDDEN
from .summary import SCOPE_SELF, build_summary


def _specifies_other(request, data):
    """本人以外の社員が指定されているか。指定を無視せずに拒否する。"""

    return "employee" in data and data["employee"] != str(request.user.pk)


@never_cache
@login_required
@require_GET
def page(request):
    if not can_analyze(request.user, as_admin=False) or _specifies_other(request, request.GET):
        raise PermissionDenied(FORBIDDEN_MESSAGE)

    form, month = selected_month(request.GET)
    summary = build_summary(SCOPE_SELF, month, employee=request.user) if month else None
    return render(
        request,
        "analysis/own.html",
        {"form": form, **month_links(month), **panel_context(summary)},
        status=200 if month else 400,
    )


@never_cache
@require_POST
def run(request):
    rejected = rejection(request, as_admin=False)
    if rejected:
        return rejected
    if _specifies_other(request, request.POST):
        return error_response(FORBIDDEN, FORBIDDEN_MESSAGE, status=403)
    return run_response(
        request, scope=SCOPE_SELF, employee_id=request.user.pk, as_admin=False
    )


@never_cache
@require_POST
def cancel(request):
    return rejection(request, as_admin=False) or cancel_response(request)
