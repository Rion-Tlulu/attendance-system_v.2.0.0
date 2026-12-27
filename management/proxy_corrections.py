"""停止中社員の代理申請と取り下げ（要件定義書 07章「停止中社員の代理申請」・T13）。

有効な業務管理者が、対象社員以外の立場で A04 から代理申請を入力・確認・送信する。
承認・差戻しは別の有効な管理者が A02 で行う（作成者本人は不可）。
"""

from datetime import date, datetime

from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core import signing
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from attendance.models import WorkSession
from config.db_errors import SAVE_FAILURE_ERRORS, UNCONFIRMED_SAVE_MESSAGE, log_save_failure
from corrections.display import (
    attach_break_befores,
    break_initial_with_operations,
    display_proposal,
    operation,
)
from corrections.forms import DATETIME_FORMAT, CorrectionBreakFormSet, CorrectionValuesForm
from corrections.services import (
    CorrectionError,
    current_values,
    is_month_finalized,
    make_proposal,
    proposal_work_day,
    submit_correction,
    validate_proposal,
    withdraw_correction,
)

from .access import business_admin_required


class ProxyEvidenceForm(forms.Form):
    """代理申請の追加理由と、確認した資料の名称・確認日・確認方法（画面 24）。

    資料の3項目は保存時に1つの確認情報（evidence）にまとめ、各項目の合計を1000文字以内に収める。
    """

    proxy_reason = forms.CharField(
        label="本人申請ができない理由", max_length=1000, widget=forms.Textarea(attrs={"rows": 2})
    )
    evidence_name = forms.CharField(label="資料名", max_length=300)
    evidence_date = forms.DateField(
        label="確認日", widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")
    )
    evidence_method = forms.CharField(label="確認方法", max_length=300)

    def clean(self):
        cleaned = super().clean()
        name = (cleaned.get("evidence_name") or "").strip()
        checked_on = cleaned.get("evidence_date")
        method = (cleaned.get("evidence_method") or "").strip()
        if name and checked_on and method:
            cleaned["evidence"] = (
                f"資料名：{name}／確認日：{checked_on:%Y-%m-%d}／確認方法：{method}"
            )
        return cleaned

    def payload(self):
        """確認画面の署名付きトークンに入れる値（JSONに変換できる形）。"""
        return {
            "proxy_reason": self.cleaned_data["proxy_reason"],
            "evidence": self.cleaned_data["evidence"],
            "evidence_name": self.cleaned_data["evidence_name"],
            "evidence_date": self.cleaned_data["evidence_date"].isoformat(),
            "evidence_method": self.cleaned_data["evidence_method"],
        }


PROXY_TOKEN_SALT = "attendance-proxy-v1"
PROXY_TOKEN_MAX_AGE = 15 * 60

# 確認画面から戻る値に、必ず含まれている項目
PROXY_TOKEN_KEYS = {
    "actor_id",
    "employee_id",
    "work_day",
    "expected_version",
    "proposal",
    "reason",
    "proxy_reason",
    "evidence",
}


def _local_input(value):
    """保存形式の日時（文字列）を、日時入力欄の形式にする。"""

    if not value:
        return None
    return timezone.localtime(datetime.fromisoformat(value)).strftime(DATETIME_FORMAT)


def _initial_with_operations(session, proposal=None):
    """画面 24：操作（変更しない／変更／追加／取消）付きの初期値を作る。"""

    current = current_values(session)
    proposal = proposal or current

    initial = {}
    for name in ("clock_in", "clock_out"):
        before, after = current.get(f"{name}_at"), proposal.get(f"{name}_at")
        # 取消（修正案が空）の欄には、変更前の値を表示する。
        initial[f"{name}_at"] = _local_input(after or before)
        initial[f"{name}_op"] = operation(before, after)

    breaks = break_initial_with_operations(current.get("breaks", []), proposal.get("breaks", []))
    return initial, breaks


def _render_form(request, employee, work_day, session, form, evidence_form, breaks):
    attach_break_befores(breaks, session)
    return render(
        request,
        "management/proxy_form.html",
        {
            "employee": employee,
            "work_day": work_day,
            "form": form,
            "evidence_form": evidence_form,
            "break_formset": breaks,
            "current_display": display_proposal(current_values(session)),
        },
    )


def _render_initial_form(request, employee, work_day, session, payload=None):
    """入力画面を開く。payload（確認画面の内容）があれば、入力した値を戻して表示する。"""

    evidence_initial = None
    try:
        initial, initial_breaks = _initial_with_operations(
            session, payload["proposal"] if payload else None
        )
        if payload:
            initial["reason"] = payload["reason"]
            evidence_initial = {
                name: payload.get(name, "")
                for name in ("proxy_reason", "evidence_name", "evidence_date", "evidence_method")
            }
    except (KeyError, TypeError, ValueError, AttributeError):
        messages.error(request, "確認内容が不正です。最初から入力してください。")
        initial, initial_breaks = _initial_with_operations(session)

    return _render_form(
        request,
        employee,
        work_day,
        session,
        CorrectionValuesForm(initial=initial),
        ProxyEvidenceForm(initial=evidence_initial),
        CorrectionBreakFormSet(initial=initial_breaks, prefix="breaks"),
    )


def _read_token(request, token, employee, work_day):
    """確認画面から戻った内容を検証して返す。使えない場合は理由を表示して None を返す。"""

    try:
        payload = signing.loads(token, salt=PROXY_TOKEN_SALT, max_age=PROXY_TOKEN_MAX_AGE)
        if (
            not isinstance(payload, dict)
            or not PROXY_TOKEN_KEYS <= payload.keys()
            or not isinstance(payload["proposal"], dict)
        ):
            raise CorrectionError("確認内容が不正です。最初から入力してください。")
        if (
            payload["actor_id"] != request.user.pk
            or payload["employee_id"] != employee.pk
            or payload["work_day"] != work_day.isoformat()
        ):
            raise CorrectionError("確認内容が一致しません。")
    except (signing.BadSignature, CorrectionError) as exc:
        messages.error(request, str(exc))
        return None
    return payload


def _submit_confirmed(request, employee, work_day, session, payload):
    """確認画面で確定された代理申請を保存する。保存できなければ入力画面へ戻す。"""

    try:
        correction = submit_correction(
            employee_id=employee.pk,
            actor_id=request.user.pk,
            work_day=work_day,
            expected_version=payload["expected_version"],
            proposal=payload["proposal"],
            reason=payload["reason"],
            proxy_reason=payload["proxy_reason"],
            evidence=payload["evidence"],
        )
    except CorrectionError as exc:
        messages.error(request, str(exc))
    except SAVE_FAILURE_ERRORS:
        log_save_failure("proxy_submit", employee_id=employee.pk, work_day=work_day)
        messages.error(request, UNCONFIRMED_SAVE_MESSAGE)
    else:
        messages.success(request, "代理申請を受け付けました。")
        return redirect("management:correction_detail", pk=correction.pk)

    return _render_initial_form(request, employee, work_day, session, payload)


def _check_input(request, employee, work_day, session):
    """入力内容を検証し、正しければ確認画面、誤りがあれば入力画面を表示する。"""

    form = CorrectionValuesForm(request.POST)
    evidence_form = ProxyEvidenceForm(request.POST)
    breaks = CorrectionBreakFormSet(request.POST, prefix="breaks")

    if not (form.is_valid() and evidence_form.is_valid() and breaks.is_valid()):
        return _render_form(request, employee, work_day, session, form, evidence_form, breaks)

    current = current_values(session)
    try:
        proposal = validate_proposal(make_proposal(form, breaks, current), work_day)
        if proposal == current:
            raise CorrectionError("変更内容がありません。")
    except CorrectionError as exc:
        form.add_error(None, str(exc))
        return _render_form(request, employee, work_day, session, form, evidence_form, breaks)

    reason = form.cleaned_data["reason"]
    evidence = evidence_form.cleaned_data
    token = signing.dumps(
        {
            "actor_id": request.user.pk,
            "employee_id": employee.pk,
            "work_day": work_day.isoformat(),
            "expected_version": session.version if session else 0,
            "proposal": proposal,
            "reason": reason,
            **evidence_form.payload(),
        },
        salt=PROXY_TOKEN_SALT,
    )
    return render(
        request,
        "management/proxy_confirm.html",
        {
            "employee": employee,
            "work_day": work_day,
            "target_day": proposal_work_day(proposal, work_day),
            "current": current,
            "proposal": proposal,
            "reason": reason,
            "proxy_reason": evidence["proxy_reason"],
            "evidence": evidence["evidence"],
            "evidence_name": evidence["evidence_name"],
            "evidence_date": evidence["evidence_date"],
            "evidence_method": evidence["evidence_method"],
            "confirm_token": token,
        },
    )


@never_cache
@business_admin_required
def proxy_correction(request, employee_id, year, month, day):
    """停止中社員の代理申請を、入力 → 確認 → 送信の順に行う。"""

    employee = get_object_or_404(
        get_user_model(), pk=employee_id, is_staff=False, is_superuser=False
    )
    try:
        work_day = date(year, month, day)
    except (ValueError, OverflowError):
        raise Http404("勤務日が不正です。") from None

    error = ""
    if employee.is_active:
        error = "代理申請は停止中社員だけが対象です。"
    elif is_month_finalized(employee, work_day):
        error = "確定を解除してから代理申請してください。"
    if error:
        messages.error(request, error)
        return redirect(
            "management:employee_month", employee_id=employee_id, year=year, month=month
        )

    session = WorkSession.objects.filter(employee=employee, work_date=work_day).first()

    # 確認画面から：confirm_token は「送信」、return_token は「入力に戻る」
    token = request.POST.get("confirm_token") or request.POST.get("return_token")
    if token:
        payload = _read_token(request, token, employee, work_day)
        if payload and request.POST.get("confirm_token"):
            return _submit_confirmed(request, employee, work_day, session, payload)
        return _render_initial_form(request, employee, work_day, session, payload)

    if request.method == "POST":
        return _check_input(request, employee, work_day, session)

    return _render_initial_form(request, employee, work_day, session)


@never_cache
@business_admin_required
@require_POST
def proxy_withdraw(request, pk):
    try:
        withdraw_correction(
            employee_id=request.user.pk, request_id=pk, reason=request.POST.get("reason", "")
        )
    except CorrectionError as exc:
        messages.error(request, str(exc))
    except SAVE_FAILURE_ERRORS:
        log_save_failure("proxy_withdraw", request_id=pk)
        messages.error(request, UNCONFIRMED_SAVE_MESSAGE)
    else:
        messages.success(request, "代理申請を取り下げました。")
    return redirect("management:correction_detail", pk=pk)
