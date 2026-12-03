"""社員証・QRコードの管理（A08）と打刻端末管理（A09）。"""

import base64
import uuid

from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from auditlog.models import AuditLog
from config.db_errors import SAVE_FAILURE_ERRORS, UNCONFIRMED_SAVE_MESSAGE, log_save_failure
from qrclock import keys, preservation, services, terminals
from qrclock.models import ClockTerminal, EmployeeQrCard

from .access import business_admin_required
from .operations import OperationForm, require_operator

Employee = get_user_model()

# ----------------------------------------
# A08 社員証・QRコード
# ----------------------------------------


def can_manage_card(user, employee):
    """社員証を発行・失効できるか。業務管理者の社員証は、本人以外の運用担当だけが扱う。"""
    if employee.is_staff or employee.is_superuser:
        return False
    if not employee.is_business_admin:
        return True
    return employee.pk != user.pk and services.is_operator(user)


def can_view_card(user, employee):
    """社員証を表示・保存・印刷できるか。業務管理者は、自分の社員証も扱える。"""
    return can_manage_card(user, employee) or (
        employee.pk == user.pk and employee.is_business_admin
        and not (employee.is_staff or employee.is_superuser)
    )


def _card_employee(request, employee_id, allowed=can_manage_card):
    employee = get_object_or_404(
        Employee.objects.filter(is_staff=False, is_superuser=False), pk=employee_id,
    )
    if not allowed(request.user, employee):
        raise PermissionDenied("この社員証を扱う権限がありません。")
    return employee


def _png(request, employee_id, method):
    """有効な社員証の画像を返し、閲覧を記録する。失効した社員証の画像は返さない。"""
    employee = _card_employee(request, employee_id, can_view_card)
    card = services.active_card(employee)
    if card is None or not services.can_hold_card(employee):
        raise Http404("有効な社員証がありません。")
    try:
        png = services.card_png(card)
    except keys.QrKeyError as exc:
        raise Http404("社員証QRコードの暗号鍵が利用できません。") from exc
    services.audit_card(
        card, AuditLog.Action.QR_CARD_VIEW, actor=request.user, details={"method": method},
    )
    return card, png


@never_cache
@business_admin_required
@require_GET
def qr_card_image(request, employee_id):
    _, png = _png(request, employee_id, "画面表示")
    return HttpResponse(png, content_type="image/png")


@never_cache
@business_admin_required
@require_GET
def qr_card_download(request, employee_id):
    card, png = _png(request, employee_id, "PNG保存")
    response = HttpResponse(png, content_type="image/png")
    response["Content-Disposition"] = (
        f'attachment; filename="employee-card-{card.employee.employee_number}.png"'
    )
    return response


@never_cache
@business_admin_required
@require_GET
def qr_card_print(request, employee_id):
    card, png = _png(request, employee_id, "印刷")
    return render(request, "management/qr_card_print.html", {
        "employee": card.employee,
        "image": f"data:image/png;base64,{base64.b64encode(png).decode()}",
    })


class CardActionForm(forms.Form):
    reason = forms.CharField(
        label="理由", max_length=500, widget=forms.Textarea(attrs={"rows": 3}),
    )
    confirmed = forms.BooleanField(label="対象の社員と内容を確認しました")


CARD_ACTIONS = {"issue": "発行", "reissue": "再発行", "revoke": "失効"}


@never_cache
@business_admin_required
@require_http_methods(["GET", "POST"])
def qr_card_action(request, employee_id, action):
    """社員証の発行・再発行・失効を、理由と確認のうえで行う。"""
    if action not in CARD_ACTIONS:
        raise Http404
    employee = _card_employee(request, employee_id)
    initial = {"reason": "新規登録に伴う発行"} if request.GET.get("new") == "1" else {}
    form = CardActionForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        try:
            message = _apply_card_action(request, employee, action, form.cleaned_data["reason"])
        except services.QrCardError as exc:
            form.add_error(None, str(exc))
        except SAVE_FAILURE_ERRORS:
            log_save_failure("qr_card", actor_id=request.user.pk, employee_id=employee.pk)
            form.add_error(None, UNCONFIRMED_SAVE_MESSAGE)
        else:
            messages.success(request, message)
            return redirect(f"{reverse('management:employee_edit', args=[employee.pk])}#qr-card")
    return render(request, "management/qr_card_action.html", {
        "form": form, "employee": employee, "card": services.active_card(employee),
        "action": action, "action_label": CARD_ACTIONS[action],
    })


@transaction.atomic
def _apply_card_action(request, employee, action, reason):
    # 確認画面を開いた後の権限取消・利用停止・権限付与を反映する。
    actor = Employee.objects.select_for_update().get(pk=request.user.pk)
    target = Employee.objects.select_for_update().get(pk=employee.pk)
    if not (actor.is_active and actor.is_business_admin) or not can_manage_card(actor, target):
        raise PermissionDenied("この社員証を管理する権限がありません。")
    if target.is_business_admin and action != "revoke":
        raise services.QrCardError(
            "業務管理者の社員証は、別の業務管理者の承認を受けて運用コマンドで発行します。"
        )
    card_id = request.POST.get("card_id", "")
    if action == "issue":
        _, created = services.issue_card(employee_id=target.pk, actor=actor, reason=reason)
        return "社員証を発行しました。" if created else "社員証は発行済みです。"
    if action == "reissue":
        services.issue_card(
            employee_id=target.pk, actor=actor, reason=reason, replace_card_id=card_id,
        )
        return "社員証を再発行しました。以前の社員証は使えません。"
    card = services.active_card(target)
    if card is None or str(card.pk) != card_id:
        raise services.QrCardError("社員証の状態が更新されています。画面を開き直して確認してください。")
    services.revoke_card(card, actor=actor, reason=reason)
    return "社員証を失効させました。"


# ----------------------------------------
# A09 打刻端末管理
# ----------------------------------------


class TerminalForm(OperationForm):
    field_order = ["name", "kind", "assigned_employee", "reason", "current_password"]

    name = forms.CharField(label="端末名", max_length=60)
    kind = forms.ChoiceField(label="区分", choices=[
        (kind.value, kind.label) for kind in (ClockTerminal.Kind.SHARED, ClockTerminal.Kind.DEDICATED)
    ])
    assigned_employee = forms.ModelChoiceField(
        label="割当社員（社員専用PCのみ）", required=False, empty_label="選択してください",
        queryset=Employee.objects.filter(
            is_active=True, is_staff=False, is_superuser=False,
        ).order_by("employee_number"),
    )

    def clean(self):
        kind = self.cleaned_data.get("kind")
        employee = self.cleaned_data.get("assigned_employee")
        if kind == ClockTerminal.Kind.DEDICATED and employee is None:
            self.add_error("assigned_employee", "社員専用PCでは、割り当てる社員を選択してください。")
        if kind == ClockTerminal.Kind.SHARED and employee is not None:
            self.add_error("assigned_employee", "共用PCには社員を割り当てません。")
        return super().clean()


@never_cache
@business_admin_required
@require_GET
def terminal_list(request):
    rows = list(ClockTerminal.objects.select_related("assigned_employee"))
    unpreserved = (
        any(item.status == ClockTerminal.Status.DISABLED and not item.preserved_at for item in rows)
        or EmployeeQrCard.objects.filter(
            status=EmployeeQrCard.Status.REVOKED, preserved_at__isnull=True,
        ).exists()
    )
    return render(request, "management/terminal_list.html", {
        "terminals": rows,
        "can_operate": services.is_operator(request.user),
        "key_ready": keys.is_available(),
        "ready": preservation.is_ready(),
        "unpreserved": unpreserved,
    })


@sensitive_post_parameters("current_password")
@sensitive_variables("code")
@never_cache
@business_admin_required
@require_http_methods(["GET", "POST"])
def terminal_create(request):
    require_operator(request.user)
    form = TerminalForm(request.POST or None, request=request)
    # 二重送信しても端末が1件だけになるよう、登録画面を開いた時点で ID を決める。
    terminal_id = request.POST.get("terminal_id") or str(uuid.uuid4())
    if request.method == "POST" and form.is_valid():
        try:
            terminal, code = terminals.create_terminal(
                actor=request.user, terminal_id=uuid.UUID(terminal_id),
                name=form.cleaned_data["name"], kind=form.cleaned_data["kind"],
                assigned_employee=form.cleaned_data["assigned_employee"],
                reason=form.cleaned_data["reason"],
            )
        except ValueError:
            form.add_error(None, "画面を開き直してから登録してください。")
        except SAVE_FAILURE_ERRORS:
            log_save_failure("qr_terminal", actor_id=request.user.pk)
            form.add_error(None, UNCONFIRMED_SAVE_MESSAGE)
        else:
            return _show_setup_code(request, terminal, code)
    return render(request, "management/terminal_form.html", {
        "form": form, "terminal_id": terminal_id,
        "title": "打刻端末の登録", "submit_label": "登録する",
    })


@sensitive_variables("code")
def _show_setup_code(request, terminal, code):
    return render(request, "management/terminal_code.html", {
        "terminal": terminal,
        "code": terminals.format_setup_code(code) if code else "",
        "setup_url": request.build_absolute_uri(reverse("qrclock:setup")),
    })


@sensitive_post_parameters("current_password")
@sensitive_variables("code")
@never_cache
@business_admin_required
@require_http_methods(["GET", "POST"])
def terminal_action(request, terminal_id, action):
    """端末の無効化（disable）と、設定コードの再発行（renew）。"""
    require_operator(request.user)
    terminal = get_object_or_404(ClockTerminal, pk=terminal_id)
    if action not in {"disable", "renew"}:
        raise Http404
    form = OperationForm(request.POST or None, request=request)
    if request.method == "POST" and form.is_valid():
        reason = form.cleaned_data["reason"]
        try:
            if action == "renew":
                terminal, code = terminals.renew_setup_code(
                    actor=request.user, terminal_id=terminal.pk, reason=reason,
                )
                return _show_setup_code(request, terminal, code)
            _, preserved = terminals.disable_terminal(
                actor=request.user, terminal_id=terminal.pk, reason=reason,
            )
        except terminals.TerminalError as exc:
            form.add_error(None, str(exc))
        except SAVE_FAILURE_ERRORS:
            log_save_failure("qr_terminal", actor_id=request.user.pk)
            form.add_error(None, UNCONFIRMED_SAVE_MESSAGE)
        else:
            if preserved:
                messages.success(request, f"「{terminal.name}」を無効にしました。")
            else:
                messages.error(
                    request,
                    f"「{terminal.name}」は無効にしましたが、失効記録を保存できませんでした。"
                    "「失効記録の保存を再試行」を行ってください。",
                )
            return redirect("management:terminal_list")
    disabling = action == "disable"
    return render(request, "management/terminal_form.html", {
        "form": form, "terminal": terminal, "danger": disabling,
        "title": "打刻端末の無効化" if disabling else "設定コードの再発行",
        "submit_label": "無効にする" if disabling else "設定コードを発行する",
    })


@never_cache
@business_admin_required
@require_POST
def terminal_preserve(request):
    """DB の外の失効記録に書き込めなかった分を、もう一度保存する。"""
    require_operator(request.user)
    if preservation.preserve_revocations():
        messages.success(request, "失効記録を保存しました。")
    else:
        messages.error(
            request,
            "失効記録を保存できませんでした。保存先の状態を確認してください。端末は無効のままです。",
        )
    return redirect("management:terminal_list")
