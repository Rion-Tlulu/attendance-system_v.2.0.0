"""A03 社員管理画面の表示データ。"""

from urllib.parse import urlencode

from django import template
from django.contrib.auth import get_user_model
from django.core.exceptions import ObjectDoesNotExist
from django.core.paginator import Paginator
from django.db.models import Exists, OuterRef, Q
from django.urls import reverse
from django.utils import timezone

from management.models import EmploymentInfo
from qrcards import services as qr_services
from qrcards.models import QrCard

QR_FILTERS = ("all", qr_services.AVAILABLE, qr_services.ACTION_NEEDED, qr_services.NOT_APPLICABLE)

register = template.Library()


def _page_query(filters, page):
    """検索条件を保持したページ切替URL。"""

    values = {"page": page}

    for name in ("q", "department", "status", "role", "qr"):
        value = filters.get(name, "")

        if value and value != "all":
            values[name] = value

    return urlencode(values)


def _employee_row(employee):
    """社員1人分の表示情報。"""

    try:
        info = employee.employment_info
    except ObjectDoesNotExist:
        info = None

    department = "未登録"
    hire_date = None
    leave_date = None

    if info is not None:
        department = info.department or "未設定"
        hire_date = info.hire_date
        leave_date = info.leave_date

    # 22章 F14-03：QR 打刻の利用可否と理由。端末と当日の勤務状態は打刻時に判定する。
    qr = qr_services.eligibility(employee, card=getattr(employee, "qr_card", None), card_loaded=True)
    return {
        "employee": employee,
        "qr": qr,
        "qr_url": reverse("management:qr_card", args=[employee.pk]),
        "department": department,
        "hire_date": hire_date,
        "leave_date": leave_date,
        "is_manager": bool(employee.is_business_admin),
        "is_active": bool(employee.is_active),
        "edit_url": reverse(
            "management:employee_edit",
            args=[employee.pk],
        ),
        "employment_url": reverse(
            "management:employment_edit",
            args=[employee.pk],
        ),
    }


@register.simple_tag(takes_context=True)
def a03_directory(context):
    """管理者向け社員一覧のデータを取得する。"""

    request = context.get("request")
    user = getattr(request, "user", None)

    if (
        user is None
        or not user.is_authenticated
        or not user.is_active
        or not getattr(
            user,
            "is_business_admin",
            False,
        )
    ):
        return {"allowed": False}

    filters = {
        "q": (request.GET.get("q", "").strip()[:100]),
        "department": (request.GET.get("department", "").strip()[:100]),
        "status": (request.GET.get("status", "all")),
        "role": (request.GET.get("role", "all")),
        "qr": (request.GET.get("qr", "all")),
    }

    if filters["qr"] not in QR_FILTERS:
        filters["qr"] = "all"

    if filters["status"] not in (
        "all",
        "active",
        "inactive",
    ):
        filters["status"] = "all"

    if filters["role"] not in (
        "all",
        "employee",
        "business_admin",
    ):
        filters["role"] = "all"

    Employee = get_user_model()

    # 無効化された社員も保持して一覧に含める。
    queryset = Employee.objects.filter(
        is_staff=False, is_superuser=False,
    ).select_related("employment_info").order_by("employee_number")

    # 社員番号・氏名検索
    if filters["q"]:
        for word in filters["q"].split():
            queryset = queryset.filter(
                Q(employee_number__icontains=word)
                | Q(first_name__icontains=word)
                | Q(last_name__icontains=word)
            )

    # 部署検索
    if filters["department"]:
        queryset = queryset.filter(employment_info__department=(filters["department"]))

    # 利用状態検索
    if filters["status"] == "active":
        queryset = queryset.filter(is_active=True)

    elif filters["status"] == "inactive":
        queryset = queryset.filter(is_active=False)

    # 業務管理者検索
    if filters["role"] == "business_admin":
        queryset = queryset.filter(is_business_admin=True)

    elif filters["role"] == "employee":
        queryset = queryset.filter(is_business_admin=False)

    # QR 打刻の利用可否（F14-03）。一覧と同じ判定を DB の条件で行い、ページ切替でも件数を変えない。
    today = timezone.localdate()
    queryset = queryset.annotate(
        has_qr_card=Exists(QrCard.objects.filter(employee=OuterRef("pk"), status=QrCard.Status.ACTIVE)),
    )
    out_of_scope = (
        Q(is_active=False)
        | Q(employment_info__hire_date__gt=today)
        | Q(employment_info__leave_date__lt=today)
    )
    if filters["qr"] == qr_services.NOT_APPLICABLE:
        queryset = queryset.filter(out_of_scope)
    elif filters["qr"] == qr_services.ACTION_NEEDED:
        queryset = queryset.exclude(out_of_scope).filter(Q(has_qr_card=False) | Q(must_change_password=True))
    elif filters["qr"] == qr_services.AVAILABLE:
        queryset = queryset.exclude(out_of_scope).filter(has_qr_card=True, must_change_password=False)

    total_count = queryset.count()
    active_count = queryset.filter(is_active=True).count()

    inactive_count = queryset.filter(is_active=False).count()

    manager_count = queryset.filter(is_business_admin=True, is_active=True).count()

    # 既存の在籍情報から部署選択肢を取得。
    departments = list(
        EmploymentInfo.objects.exclude(department="")
        .order_by("department")
        .values_list(
            "department",
            flat=True,
        )
        .distinct()
    )

    paginator = Paginator(
        queryset,
        25,
    )

    page_obj = paginator.get_page(request.GET.get("page"))

    page_employees = list(page_obj.object_list)
    cards = {
        card.employee_id: card
        for card in QrCard.objects.filter(
            employee__in=page_employees, status=QrCard.Status.ACTIVE,
        )
    }
    for employee in page_employees:
        employee.qr_card = cards.get(employee.pk)
    rows = [_employee_row(employee) for employee in page_employees]

    previous_query = ""
    next_query = ""

    if page_obj.has_previous():
        previous_query = _page_query(
            filters,
            page_obj.previous_page_number(),
        )

    if page_obj.has_next():
        next_query = _page_query(
            filters,
            page_obj.next_page_number(),
        )

    return {
        "allowed": True,
        "filters": filters,
        "departments": departments,
        "rows": rows,
        "page_obj": page_obj,
        "total_count": total_count,
        "active_count": active_count,
        "inactive_count": inactive_count,
        "manager_count": manager_count,
        # 業務管理者の権限管理カード：絞り込みに関係なく、有効な業務管理者の人数（技術管理用アカウントを除く）
        "active_admin_total": Employee.objects.filter(
            is_active=True, is_business_admin=True, is_staff=False, is_superuser=False,
        ).count(),
        "previous_query": previous_query,
        "next_query": next_query,
        "qr_filters": [
            ("all", "すべて"),
            (qr_services.AVAILABLE, "利用可"),
            (qr_services.ACTION_NEEDED, "要対応"),
            (qr_services.NOT_APPLICABLE, "対象外"),
        ],
        # 復元後の照合前・鍵の障害で QR 打刻全体が止まっている場合の案内
        "qr_suspended": qr_services.service_suspended(),
    }
