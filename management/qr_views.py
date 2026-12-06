"""A08 QR 社員証管理・A09 端末管理（22章 F14-03・F14-04）。

- A08：利用可否と理由、発行状態・発行日の確認、QR の表示・PNG 保存・印刷・再発行・失効。
  取得ごとに権限とカード状態を照合し、応答は no-store。QR の値は URL・ログに含めない。
- A09：任意登録した PC の一覧。登録・無効化・再割当は許可リスト上の運用担当だけが、
  パスワードの再入力（再認証）をして行う。
"""

import base64

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from auditlog.models import AuditLog
from qrcards import approvals, clocking, crypto, devices, ledger
from qrcards import services as qr_services
from qrcards.models import ClockDevice, QrCard

from .access import business_admin_required

Employee = get_user_model()


def _no_store(response):
    response["Cache-Control"] = "no-store"
    response["Pragma"] = "no-cache"
    response["Referrer-Policy"] = "no-referrer"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


def _target(employee_id):
    # 技術管理用アカウントには QR 社員証を発行しない（22章）。
    return get_object_or_404(
        Employee.objects.filter(is_staff=False, is_superuser=False).select_related("employment_info"),
        pk=employee_id,
    )


def _audit_access(request, action, employee, card, extra=None):
    AuditLog.objects.create(
        actor=request.user,
        target_employee=employee,
        action=action,
        target_model="QrCard",
        target_id=str(card.pk),
        details={**approvals.approval_details(request, employee), **(extra or {})},
    )


def _card_for_image(request, employee):
    """画像を返してよい有効カード。権限・承認・カードの状態を取得ごとに照合する。"""
    allowed, message = approvals.can_handle(request, employee)
    if not allowed:
        raise PermissionDenied(message)
    card = qr_services.active_card(employee)
    requested = request.GET.get("card", "")
    # 画面を開いた後に失効・再発行された場合は、旧カードの画像を返さない。
    if card is None or (requested and requested != str(card.pk)):
        raise Http404("有効な QR 社員証がありません。")
    try:
        return card, qr_services.card_png(card)
    except crypto.QrKeyUnavailable as exc:
        raise Http404("QR 社員証の暗号鍵を利用できません。") from exc


# ---------------------------------------------------------------------------
# A08 QR 社員証管理
# ---------------------------------------------------------------------------


@never_cache
@business_admin_required
@require_GET
def qr_card(request, employee_id):
    employee = _target(employee_id)
    eligibility = qr_services.eligibility(employee)
    card = eligibility.card
    allowed, blocked_reason = approvals.can_handle(request, employee)
    needs_approval = approvals.needs_approval(employee)
    history = list(
        QrCard.objects.filter(employee=employee).select_related("issued_by", "revoked_by")[:10]
    )
    response = render(request, "management/qr_card.html", {
        "employee": employee,
        "eligibility": eligibility,
        "card": card,
        "history": history,
        "has_history": bool(history),
        "allowed": allowed,
        "blocked_reason": blocked_reason,
        "needs_approval": needs_approval,
        "approval": approvals.current_approval(request, employee) if needs_approval else None,
        "suspended": qr_services.service_suspended(),
        "key_available": crypto.key_available(),
        "retired": qr_services.retired_by(employee),
        "from_created": request.GET.get("from") == "created",
    })
    return _no_store(response)


@never_cache
@business_admin_required
@require_GET
def qr_card_image(request, employee_id):
    employee = _target(employee_id)
    card, png = _card_for_image(request, employee)
    _audit_access(request, AuditLog.Action.QR_CARD_VIEW, employee, card)
    return _no_store(HttpResponse(png, content_type="image/png"))


@never_cache
@business_admin_required
@require_GET
def qr_card_download(request, employee_id):
    employee = _target(employee_id)
    card, png = _card_for_image(request, employee)
    _audit_access(request, AuditLog.Action.QR_CARD_DOWNLOAD, employee, card)
    response = HttpResponse(png, content_type="image/png")
    response["Content-Disposition"] = f'attachment; filename="qr-card-{employee.employee_number}.png"'
    return _no_store(response)


@never_cache
@business_admin_required
@require_GET
def qr_card_print(request, employee_id):
    employee = _target(employee_id)
    card, png = _card_for_image(request, employee)
    _audit_access(request, AuditLog.Action.QR_CARD_PRINT, employee, card)
    # 画像を別 URL で取得させず、同じ応答に埋め込む（印刷用の一時表示）。
    response = render(request, "management/qr_card_print.html", {
        "employee": employee,
        "card": card,
        "image_data": base64.b64encode(png).decode("ascii"),
    })
    return _no_store(response)


@never_cache
@business_admin_required
@require_POST
def qr_card_approve(request, employee_id):
    employee = _target(employee_id)
    if not approvals.needs_approval(employee):
        return redirect("management:qr_card", employee.pk)
    try:
        approvals.approve(
            request, employee,
            approver_number=request.POST.get("approver_number", ""),
            approver_password=request.POST.get("approver_password", ""),
            reason=request.POST.get("reason", ""),
        )
    except approvals.ApprovalError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, "承認を記録しました。10 分間、この社員の QR 社員証を扱えます。")
    return redirect("management:qr_card", employee.pk)


@never_cache
@business_admin_required
@require_POST
def qr_card_action(request, employee_id):
    """初回発行の再試行・再発行・失効。理由と確認を求める。"""
    employee = _target(employee_id)
    action = request.POST.get("action", "")
    reason = request.POST.get("reason", "").strip()
    allowed, blocked_reason = approvals.can_handle(request, employee)
    if not allowed:
        raise PermissionDenied(blocked_reason)
    if action not in {"issue", "reissue", "revoke"}:
        messages.error(request, "操作を選択してください。")
        return redirect("management:qr_card", employee.pk)
    if request.POST.get("confirm") != "1":
        messages.error(request, "内容を確認し、確認欄にチェックを入れてください。")
        return redirect("management:qr_card", employee.pk)
    if not reason:
        messages.error(request, "理由を入力してください。")
        return redirect("management:qr_card", employee.pk)

    details = approvals.approval_details(request, employee)
    try:
        if action == "issue":
            source = QrCard.Source.OPERATIONS if details else QrCard.Source.INITIAL_RETRY
            card, created = qr_services.ensure_initial_card(employee, actor=request.user, source=source)
            if card is None:
                messages.error(request, "発行履歴があるため初回発行はできません。再発行してください。")
            elif created:
                messages.success(request, "QR 社員証を発行しました。")
            else:
                messages.info(request, "QR 社員証は発行済みです。")
        elif action == "reissue":
            qr_services.reissue_card(employee, actor=request.user, reason=reason)
            messages.success(request, "QR 社員証を再発行しました。旧社員証は使えません。")
        else:
            qr_services.revoke_card(employee, actor=request.user, reason=reason)
            messages.success(request, "QR 社員証を失効させました。")
    except qr_services.QrCardError as exc:
        messages.error(request, str(exc))
    except crypto.QrKeyUnavailable:
        messages.error(request, "QR 社員証の暗号鍵を利用できないため、発行できません。運用担当に連絡してください。")
    return redirect("management:qr_card", employee.pk)


@never_cache
@business_admin_required
@require_POST
def qr_card_generate(request, employee_id):
    """社員登録完了画面の「QR コードを生成する」。

    発行済みならそのカードを表示し、未発行（発行履歴なし）のときだけ初回発行を再試行する。
    """
    employee = _target(employee_id)
    allowed, blocked_reason = approvals.can_handle(request, employee)
    if allowed and qr_services.active_card(employee) is None:
        card = qr_services.try_initial_issue(
            employee, actor=request.user, source=QrCard.Source.INITIAL_RETRY,
        )
        if card is None and not QrCard.objects.filter(employee=employee).exists():
            messages.error(request, "QR 社員証を発行できませんでした。時間をおいて再試行してください。")
    elif not allowed:
        messages.error(request, blocked_reason)
    return redirect(reverse("management:qr_card", args=[employee.pk]) + "?from=created")


# ---------------------------------------------------------------------------
# A09 端末管理
# ---------------------------------------------------------------------------


def _require_operations(request):
    if not devices.is_operations_staff(request.user):
        raise PermissionDenied("端末の登録・無効化は運用担当だけが行えます。")


def _reauthenticate(request):
    """操作のたびにパスワードを再入力させる。続けて失敗した場合は一時的に止める。"""
    keys = [f"reauth:{request.user.pk}"]
    if clocking.is_locked(keys):
        return "パスワードの確認に続けて失敗したため、しばらく操作できません。"
    if not request.user.check_password(request.POST.get("password", "")):
        clocking.register_failure(keys)
        return "パスワードが正しくありません。"
    clocking.reset_failures(keys)
    return ""


def _assignable_employee(number):
    number = (number or "").strip()
    if not number:
        return None
    return Employee.objects.filter(
        employee_number=number, is_active=True, is_staff=False, is_superuser=False,
    ).first()


@never_cache
@business_admin_required
@require_GET
def device_list(request):
    status = request.GET.get("status", "")
    queryset = ClockDevice.objects.select_related("assigned_employee").order_by("status", "name", "pk")
    if status in ClockDevice.Status.values:
        queryset = queryset.filter(status=status)
    try:
        ledger_synced = ledger.is_synced()
    except ledger.QrLedgerError:
        ledger_synced = False
    return render(request, "management/device_list.html", {
        "devices": queryset,
        "status": status,
        "statuses": ClockDevice.Status.choices,
        "kinds": ClockDevice.Kind.choices,
        "is_operations": devices.is_operations_staff(request.user),
        "ledger_synced": ledger_synced,
    })


@never_cache
@business_admin_required
@require_http_methods(["GET", "POST"])
def device_register(request):
    _require_operations(request)
    error = ""
    values = {"name": "", "kind": ClockDevice.Kind.SHARED, "employee_number": "", "reason": ""}
    if request.method == "POST":
        values = {key: request.POST.get(key, "").strip() for key in values}
        assigned = _assignable_employee(values["employee_number"])
        if not values["name"]:
            error = "端末名を入力してください。"
        elif values["kind"] not in ClockDevice.Kind.values:
            error = "区分を選んでください。"
        elif values["kind"] == ClockDevice.Kind.DEDICATED and assigned is None:
            error = "割当社員の社員番号を確認してください（利用中の社員だけ割り当てられます）。"
        elif not values["reason"]:
            error = "登録の理由を入力してください。"
        else:
            error = _reauthenticate(request)
        if not error:
            try:
                device, code = devices.register_device(
                    actor=request.user, name=values["name"], kind=values["kind"],
                    assigned_employee=assigned, reason=values["reason"],
                )
            except devices.DeviceError as exc:
                error = str(exc)
            else:
                return _no_store(render(request, "management/device_code.html", {
                    "device": device, "code": code, "reassigned": False,
                    "lifetime_minutes": int(devices.SETUP_CODE_LIFETIME.total_seconds() // 60),
                }))
    return _no_store(render(request, "management/device_form.html", {
        "values": values, "error": error, "kinds": ClockDevice.Kind.choices,
    }, status=400 if error else 200))


@never_cache
@business_admin_required
@require_POST
def device_disable(request, device_id):
    _require_operations(request)
    device = get_object_or_404(ClockDevice, pk=device_id)
    error = _reauthenticate(request)
    reason = request.POST.get("reason", "").strip()
    if not error and not reason:
        error = "無効化の理由を入力してください。"
    if error:
        messages.error(request, error)
        return redirect("management:device_list")
    preserved = devices.disable_device(device, actor=request.user, reason=reason)
    if preserved:
        messages.success(request, f"「{device.name}」を無効にしました。")
    else:
        messages.warning(
            request,
            f"「{device.name}」を無効にしましたが、失効台帳への保全に失敗しました。「保全を再試行」を押してください。",
        )
    return redirect("management:device_list")


@never_cache
@business_admin_required
@require_POST
def device_reassign(request, device_id):
    """交換・再割当。旧登録・未処理 QR 要求・旧ブラウザーの登録を失効させ、新しい設定コードを発行する。"""
    _require_operations(request)
    device = get_object_or_404(ClockDevice, pk=device_id)
    if device.status == ClockDevice.Status.DISABLED:
        messages.error(request, "無効にした端末は再割当できません。新しく登録してください。")
        return redirect("management:device_list")
    error = _reauthenticate(request)
    reason = request.POST.get("reason", "").strip()
    assigned = device.assigned_employee
    if device.kind == ClockDevice.Kind.DEDICATED:
        assigned = _assignable_employee(request.POST.get("employee_number"))
        if not error and assigned is None:
            error = "割当社員の社員番号を確認してください（利用中の社員だけ割り当てられます）。"
    if not error and not reason:
        error = "再割当の理由を入力してください。"
    if error:
        messages.error(request, error)
        return redirect("management:device_list")
    try:
        device, code = devices.reassign_device(
            device, actor=request.user, assigned_employee=assigned, reason=reason,
        )
    except devices.DeviceError as exc:
        messages.error(request, str(exc))
        return redirect("management:device_list")
    return _no_store(render(request, "management/device_code.html", {
        "device": device, "code": code, "reassigned": True,
        "lifetime_minutes": int(devices.SETUP_CODE_LIFETIME.total_seconds() // 60),
    }))


@never_cache
@business_admin_required
@require_POST
def device_retry_preservation(request):
    _require_operations(request)
    if devices.retry_preservation():
        messages.success(request, "失効台帳への保全が完了しました。")
    else:
        messages.error(request, "失効台帳への保全に失敗しました。保存先の状態を確認して再試行してください。")
    return redirect("management:device_list")
