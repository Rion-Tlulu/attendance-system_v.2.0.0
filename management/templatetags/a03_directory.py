"""A03 社員一覧の表示データ。テンプレートから {% a03_directory as directory %} のように呼び出す。"""

from django import template
from django.contrib.auth import get_user_model
from django.core.paginator import Paginator
from django.db.models import Q
from django.urls import reverse

from management.access import is_active_business_admin
from management.models import EmploymentInfo
from management.navigation import page_links

register = template.Library()


def _read_filters(request):
    """URL の検索条件を読む。選択肢にない値は「すべて」にする。"""

    status = request.GET.get("status", "all")
    if status not in ("all", "active", "inactive"):
        status = "all"

    role = request.GET.get("role", "all")
    if role not in ("all", "employee", "business_admin"):
        role = "all"

    return {
        "q": request.GET.get("q", "").strip()[:100],
        "department": request.GET.get("department", "").strip()[:100],
        "status": status,
        "role": role,
    }


def _search(employees, filters):
    """検索条件に合う社員に絞り込む。"""

    # 空白で区切った語は、すべて含む社員だけにする。
    for word in filters["q"].split():
        employees = employees.filter(
            Q(employee_number__icontains=word)
            | Q(first_name__icontains=word)
            | Q(last_name__icontains=word)
        )
    if filters["department"]:
        employees = employees.filter(employment_info__department=filters["department"])
    if filters["status"] != "all":
        employees = employees.filter(is_active=(filters["status"] == "active"))
    if filters["role"] != "all":
        employees = employees.filter(is_business_admin=(filters["role"] == "business_admin"))
    return employees


def _employee_row(employee):
    """社員1人分の表示情報。"""

    # 雇用情報がない社員では、employment_info の属性自体がない。
    info = getattr(employee, "employment_info", None)

    return {
        "employee": employee,
        "department": (info.department or "未設定") if info else "未登録",
        "hire_date": info.hire_date if info else None,
        "leave_date": info.leave_date if info else None,
        "is_manager": employee.is_business_admin,
        "is_active": employee.is_active,
        "edit_url": reverse("management:employee_edit", args=[employee.pk]),
        "employment_url": reverse("management:employment_edit", args=[employee.pk]),
    }


@register.simple_tag(takes_context=True)
def a03_directory(context):
    """管理者向け社員一覧のデータを取得する。"""

    request = context.get("request")
    if request is None or not is_active_business_admin(request.user):
        return {"allowed": False}

    filters = _read_filters(request)

    # 利用停止中の社員も一覧に含める。技術管理用アカウントは含めない。
    all_employees = (
        get_user_model()
        .objects.filter(is_staff=False, is_superuser=False)
        .select_related("employment_info")
        .order_by("employee_number")
    )
    employees = _search(all_employees, filters)
    page_obj = Paginator(employees, 25).get_page(request.GET.get("page"))

    # ページを移動しても保つ検索条件。初期値の「すべて」と空欄は URL に含めない。
    link_filters = {name: value for name, value in filters.items() if value and value != "all"}

    return {
        "allowed": True,
        "filters": filters,
        "departments": list(
            EmploymentInfo.objects.exclude(department="")
            .order_by("department")
            .values_list("department", flat=True)
            .distinct()
        ),
        "rows": [_employee_row(employee) for employee in page_obj],
        "page_obj": page_obj,
        "total_count": page_obj.paginator.count,
        "active_count": employees.filter(is_active=True).count(),
        "inactive_count": employees.filter(is_active=False).count(),
        "manager_count": employees.filter(is_business_admin=True, is_active=True).count(),
        # 権限管理カードの人数は、絞り込みに関係なく数える。
        "active_admin_total": all_employees.filter(is_active=True, is_business_admin=True).count(),
        **page_links(page_obj, link_filters),
    }
