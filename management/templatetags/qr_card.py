"""A03 の社員詳細に表示する「社員証・QRコード」欄（A08）。"""

from django import template

from management.qr_views import can_manage_card, can_view_card
from qrclock import services
from qrclock.models import EmployeeQrCard

register = template.Library()


@register.inclusion_tag("management/_qr_card.html", takes_context=True)
def qr_card_section(context, employee):
    if employee.is_staff or employee.is_superuser:
        return {"hidden": True}
    return {
        "employee": employee,
        "card": services.active_card(employee),
        "can_manage": can_manage_card(context["request"].user, employee),
        "can_view": can_view_card(context["request"].user, employee),
        "can_hold": services.can_hold_card(employee),
        "had_card": EmployeeQrCard.objects.filter(employee=employee).exists(),
    }
