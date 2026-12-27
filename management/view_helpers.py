"""管理者画面のビューで共通に使う処理。"""

from django.contrib.auth import get_user_model
from django.http import Http404
from django.utils import timezone

from attendance.forms import MonthSelectForm

from .services import AdminActionError, validate_target_month


def month_from_url(year, month):
    try:
        return validate_target_month(year, month)
    except AdminActionError as exc:
        raise Http404(str(exc)) from exc


def requested_month(request):
    """管理者画面の年月をフォームで検証。"""

    if "month" in request.GET:
        form = MonthSelectForm(request.GET)

        if form.is_valid():
            return form, form.cleaned_data["month"]

        return form, None

    month = timezone.localdate().replace(day=1)

    form = MonthSelectForm(initial={"month": month.strftime("%Y-%m")})

    return form, month


def employee_id_from_query(request):
    """URL の ?employee= を社員IDの数値にする。数字以外や長すぎる値は None。"""

    value = request.GET.get("employee", "").strip()
    if value.isascii() and value.isdecimal() and len(value) <= 18:
        return int(value)
    return None


def selectable_employees():
    """管理画面で扱う社員（技術管理用アカウントを除く）。

    部署名も表示するため、在籍情報をまとめて読み込む（社員ごとの SQL を避ける）。
    """

    return (
        get_user_model()
        .objects.filter(is_staff=False, is_superuser=False)
        .select_related("employment_info")
        .order_by("employee_number")
    )
