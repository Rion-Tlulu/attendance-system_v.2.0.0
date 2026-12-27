"""A08：AI勤怠分析（F18）。有効な業務管理者が、全社員または選んだ1人を分析する。"""

from django.core.exceptions import PermissionDenied
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from management.access import business_admin_required
from management.view_helpers import employee_id_from_query

from .requests import (
    BAD_REQUEST_MESSAGE,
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
from .summary import SCOPE_ALL, SCOPE_INDIVIDUAL, analysis_employees, build_summary


@never_cache
@business_admin_required
@require_GET
def page(request):
    if not can_analyze(request.user, as_admin=True):
        raise PermissionDenied(FORBIDDEN_MESSAGE)

    scope = SCOPE_INDIVIDUAL if request.GET.get("scope") == SCOPE_INDIVIDUAL else SCOPE_ALL
    form, month = selected_month(request.GET)

    employees = selected = None
    employee_error = ""
    if scope == SCOPE_INDIVIDUAL:
        employees = list(analysis_employees())
        if request.GET.get("employee"):
            employee_id = employee_id_from_query(request)
            selected = next((item for item in employees if item.pk == employee_id), None)
            if selected is None:
                employee_error = "対象社員を確認できませんでした。もう一度選んでください。"

    summary = None
    if month and (scope == SCOPE_ALL or selected):
        summary = build_summary(scope, month, employee=selected)
    return render(
        request,
        "analysis/admin.html",
        {
            "form": form,
            "scope": scope,
            "employees": employees,
            "selected_employee": selected,
            "employee_error": employee_error,
            # 前月・翌月へ移っても、対象範囲と選んだ社員を保つ。
            "link_prefix": (
                f"scope={scope}&employee={selected.pk}&" if selected else f"scope={scope}&"
            ),
            **month_links(month),
            **panel_context(summary),
        },
        status=200 if month else 400,
    )


@never_cache
@require_POST
def run(request):
    rejected = rejection(request, as_admin=True)
    if rejected:
        return rejected

    scope = request.POST.get("scope")
    employee_id = None
    if scope == SCOPE_INDIVIDUAL:
        value = request.POST.get("employee", "")
        if value.isascii() and value.isdecimal() and len(value) <= 18:
            employee_id = analysis_employees().filter(pk=int(value)).values_list("pk", flat=True).first()
        if employee_id is None:
            return error_response("bad_request", BAD_REQUEST_MESSAGE, status=400)
    elif scope != SCOPE_ALL:
        return error_response("bad_request", BAD_REQUEST_MESSAGE, status=400)
    return run_response(request, scope=scope, employee_id=employee_id, as_admin=True)


@never_cache
@require_POST
def cancel(request):
    return rejection(request, as_admin=True) or cancel_response(request)
