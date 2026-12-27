"""勤怠修正申請・確認・履歴・取下げ画面。"""

import logging
import secrets
from datetime import date

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.paginator import Paginator
from django.db import IntegrityError, OperationalError
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.template.response import TemplateResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from attendance.models import BreakInterval, WorkSession

from .display import (
    attach_break_befores,
    break_initial_with_operations,
    display_proposal,
    field_initial,
    operation,
)
from .forms import CorrectionBreakFormSet, CorrectionValuesForm
from .models import CorrectionRequest
from .services import (
    CorrectionError,
    current_values,
    is_month_finalized,
    make_proposal,
    pending_for_day,
    proposal_work_day,
    submit_correction,
    validate_proposal,
    withdraw_correction,
)

logger = logging.getLogger(__name__)

SIGNING_SALT = "attendance-correction-v1"
CONFIRM_MAX_AGE = 15 * 60

CONFIRM_NONCE_SESSION_KEY = "correction_confirm_nonce"


# ==========================================
# 共通処理
# ==========================================


def _work_day(year, month, day):
    """URLの日付を検証する。"""

    try:
        return date(year, month, day)

    except (ValueError, OverflowError) as exc:
        raise Http404("指定された日付は存在しません。") from exc


def _initial_values(session):
    """現在の有効な出退勤日時を取得する。"""

    if session is None:
        return {"clock_in_op": "keep", "clock_out_op": "keep"}

    return {
        "clock_in_at": field_initial(session.clock_in_at),
        "clock_out_at": field_initial(session.clock_out_at),
        "clock_in_op": "keep",
        "clock_out_op": "keep",
    }


def _initial_breaks(session):
    """現在の休憩記録を入力フォーム用に整える。"""

    if session is None:
        return []

    breaks = BreakInterval.objects.filter(work_session=session).order_by("started_at", "pk")

    rows = [
        {
            "started_at": field_initial(item.started_at),
            "ended_at": field_initial(item.ended_at),
            "op": "keep",
        }
        for item in breaks
    ]

    # 休憩の追加は「休憩を追加」ボタンで行う（空の追加行は置かない）。

    return rows


# ==========================================
# 署名付き確認情報の検証
# ==========================================


def _verify_confirm_token(request, token, employee, work_day):
    """確認情報の署名・期限・本人・nonceを検証する。"""

    try:
        payload = signing.loads(token, salt=SIGNING_SALT, max_age=CONFIRM_MAX_AGE)

    except signing.BadSignature as exc:
        raise CorrectionError("確認情報が無効か、有効期限が切れています。") from exc

    if not isinstance(payload, dict):
        raise CorrectionError("確認情報の形式が不正です。")

    if payload.get("user_id") != employee.pk:
        raise CorrectionError("確認情報がログイン社員と一致しません。")

    if payload.get("work_day") != work_day.isoformat():
        raise CorrectionError("確認情報の勤務日が一致しません。")

    expected_version = payload.get("expected_version")

    if type(expected_version) is not int or expected_version < 0:
        raise CorrectionError("勤務データのバージョンが不正です。")

    if not isinstance(payload.get("proposal"), dict):
        raise CorrectionError("修正案の形式が不正です。")

    if not isinstance(payload.get("reason"), str):
        raise CorrectionError("申請理由の形式が不正です。")

    # 二重送信防止用の識別子
    token_nonce = payload.get("nonce")

    session_nonce = request.session.get(CONFIRM_NONCE_SESSION_KEY)

    if not (
        isinstance(token_nonce, str)
        and isinstance(session_nonce, str)
        and token_nonce
        and session_nonce
    ):
        raise CorrectionError("確認情報の有効性を確認できません。")

    if not secrets.compare_digest(token_nonce, session_nonce):
        raise CorrectionError("確認情報が一致しません。入力内容を確認し直してください。")

    return payload


def _render_input_form(request, work_day, session, form, break_formset):
    """入力画面を表示する。"""

    attach_break_befores(break_formset, session)
    return render(
        request,
        "corrections/form.html",
        {
            "work_day": work_day,
            "form": form,
            "break_formset": break_formset,
            "session": session,
            "current_display": display_proposal(current_values(session)),
        },
    )


def _render_form_with_payload(request, work_day, session, payload):
    """確認画面の内容を入力欄に戻して表示する（「入力に戻る」と、申請を確定できなかったとき）。"""

    proposal = payload["proposal"]
    current = current_values(session)

    def shown(field):
        # 取消（修正案が空）の欄には、変更前の値を表示する。
        value = proposal.get(field) or current.get(field)
        return field_initial(parse_datetime(value)) if value else None

    form = CorrectionValuesForm(
        initial={
            "clock_in_at": shown("clock_in_at"),
            "clock_out_at": shown("clock_out_at"),
            "clock_in_op": operation(current.get("clock_in_at"), proposal.get("clock_in_at")),
            "clock_out_op": operation(current.get("clock_out_at"), proposal.get("clock_out_at")),
            "reason": payload["reason"],
        }
    )
    break_formset = CorrectionBreakFormSet(
        initial=break_initial_with_operations(
            current.get("breaks", []), proposal.get("breaks", [])
        ),
        prefix="breaks",
    )
    return _render_input_form(request, work_day, session, form, break_formset)


# ==========================================
# 修正申請の入力・確認・確定
#
# correction_create が3つの操作を受け付ける。
#   1. 画面を開く（GET）              → 入力画面
#   2. 入力内容を送る（POST）          → _check_input：確認画面
#   3. 確認画面から送る（confirm_token） → _submit_confirmed：保存
# ==========================================


def _redirect_to_input(work_day):
    return redirect(
        "corrections:create", year=work_day.year, month=work_day.month, day=work_day.day
    )


def _redirect_to_day(work_day):
    return redirect("attendance:daily", year=work_day.year, month=work_day.month, day=work_day.day)


def _back_to_input(request, work_day, session):
    """確認画面の「入力に戻る」。入力した値を残したまま入力画面を開く。"""

    try:
        payload = _verify_confirm_token(
            request, request.POST["confirm_token"], request.user, work_day
        )
    except CorrectionError as exc:
        messages.error(request, str(exc))
        return _redirect_to_input(work_day)
    return _render_form_with_payload(request, work_day, session, payload)


def _submit_confirmed(request, work_day, session):
    """確認画面で確定された申請を保存する。"""

    employee = request.user
    payload = None

    try:
        payload = _verify_confirm_token(request, request.POST["confirm_token"], employee, work_day)
        correction = submit_correction(
            employee_id=employee.pk,
            work_day=work_day,
            expected_version=payload["expected_version"],
            proposal=payload["proposal"],
            reason=payload["reason"],
        )

    except (CorrectionError, KeyError, TypeError, ValueError) as exc:
        logger.info(
            "修正申請の確認に失敗: employee_id=%s work_day=%s error=%s", employee.pk, work_day, exc
        )
        is_rule_error = isinstance(exc, CorrectionError)

        # 07章：拒否した理由を示す。業務ルールの案内文だけを画面に出す。
        messages.error(
            request,
            str(exc) if is_rule_error else "申請を確定できませんでした。内容を再確認してください。",
        )

        # 04章：入力した値を保持したまま直せるようにする。
        # 確認中に勤務データが変わった場合は、最新の値を表示して入力し直す。
        current_version = session.version if session else 0
        if is_rule_error and payload and payload["expected_version"] == current_version:
            return _render_form_with_payload(request, work_day, session, payload)
        return _redirect_to_input(work_day)

    except (IntegrityError, OperationalError):
        logger.exception(
            "修正申請のDB処理に失敗: employee_id=%s work_day=%s", employee.pk, work_day
        )
        messages.error(
            request, "申請の保存結果を確認できませんでした。申請履歴を確認してください。"
        )
        return redirect("corrections:list")

    # 同じ確認画面からもう一度送信できないように、保存後は識別子を消す。
    request.session.pop(CONFIRM_NONCE_SESSION_KEY, None)
    messages.success(request, "修正申請を受け付けました。")
    return redirect("corrections:detail", pk=correction.pk)


def _render_confirm(request, work_day, session, proposal, reason):
    """確認画面を表示する。確定に使う内容は、書き換えられないように署名して渡す。"""

    nonce = secrets.token_urlsafe(32)
    request.session[CONFIRM_NONCE_SESSION_KEY] = nonce

    token = signing.dumps(
        {
            "user_id": request.user.pk,
            "work_day": work_day.isoformat(),
            "expected_version": session.version if session else 0,
            "proposal": proposal,
            "reason": reason,
            "nonce": nonce,
        },
        salt=SIGNING_SALT,
    )
    return render(
        request,
        "corrections/confirm.html",
        {
            "work_day": work_day,
            "target_day": proposal_work_day(proposal, work_day),
            "proposal_display": display_proposal(proposal),
            "current_display": display_proposal(current_values(session)),
            "reason": reason,
            "confirm_token": token,
        },
    )


def _check_input(request, work_day, session):
    """入力内容を検証し、正しければ確認画面、誤りがあれば入力画面を表示する。"""

    form = CorrectionValuesForm(request.POST)
    break_formset = CorrectionBreakFormSet(request.POST, prefix="breaks")

    # 両方のエラーを一度に表示するため、先に両方を検証する。
    form_valid = form.is_valid()
    breaks_valid = break_formset.is_valid()

    if form_valid and breaks_valid:
        current = current_values(session)
        try:
            proposal = validate_proposal(make_proposal(form, break_formset, current), work_day)
            if proposal == current:
                raise CorrectionError("変更内容がありません。")
        except CorrectionError as exc:
            form.add_error(None, str(exc))
        else:
            return _render_confirm(
                request, work_day, session, proposal, form.cleaned_data["reason"]
            )

    return _render_input_form(request, work_day, session, form, break_formset)


@never_cache
@login_required
def correction_create(request, year, month, day):
    """修正申請の入力・確認・確定を行う。"""

    employee = request.user
    work_day = _work_day(year, month, day)

    # ---- 申請できない日は、理由を示して別の画面へ移動する ----

    if work_day > timezone.localdate():
        raise Http404("未来の勤務日は申請できません。")

    if is_month_finalized(employee, work_day):
        messages.error(request, "確定済みの勤務月は申請できません。")
        return _redirect_to_day(work_day)

    pending = CorrectionRequest.objects.filter(
        employee=employee, work_date=work_day, status=CorrectionRequest.Status.PENDING
    ).first()
    if pending is not None:
        messages.info(request, "この勤務には審査中の申請があります。")
        return redirect("corrections:detail", pk=pending.pk)

    # 別の日の申請が、この日への移動を求めている場合
    if pending_for_day(employee, work_day):
        messages.info(request, "この勤務日には審査中の申請があります。")
        return _redirect_to_day(work_day)

    # ---- 操作ごとの処理 ----

    session = WorkSession.objects.filter(employee=employee, work_date=work_day).first()

    if request.method == "POST" and "confirm_token" in request.POST:
        if request.POST.get("back") == "1":
            return _back_to_input(request, work_day, session)
        return _submit_confirmed(request, work_day, session)

    if request.method == "POST":
        return _check_input(request, work_day, session)

    return _render_input_form(
        request,
        work_day,
        session,
        CorrectionValuesForm(initial=_initial_values(session)),
        CorrectionBreakFormSet(initial=_initial_breaks(session), prefix="breaks"),
    )


# ==========================================
# 修正申請履歴一覧
# ==========================================


def _submitted_corrections(user):
    """本人申請と、現在も管理権限がある作成者の代理申請だけを返す。"""
    return CorrectionRequest.objects.filter(requested_by=user, requested_by__is_active=True).filter(
        Q(is_proxy=False, employee=user) | Q(is_proxy=True, requested_by__is_business_admin=True)
    )


@never_cache
@login_required
def correction_list(request):
    """ログイン社員本人の申請履歴一覧。"""

    status_filter = request.GET.get("status", "all")

    allowed_statuses = {"all", "pending", "approved", "returned", "withdrawn"}

    if status_filter not in allowed_statuses:
        status_filter = "all"

    queryset = (
        _submitted_corrections(request.user)
        .select_related("employee", "work_session")
        .order_by("-created_at", "-pk")
    )

    if status_filter != "all":
        queryset = queryset.filter(status=status_filter)

    paginator = Paginator(queryset, 10)

    page_obj = paginator.get_page(request.GET.get("page"))

    return render(
        request, "corrections/list.html", {"page_obj": page_obj, "status_filter": status_filter}
    )


# ==========================================
# 修正申請詳細
# ==========================================


@never_cache
@login_required
def correction_detail(request, pk):
    """ログイン社員本人の修正申請詳細。"""

    correction = get_object_or_404(
        _submitted_corrections(request.user).select_related("employee", "work_session"), pk=pk
    )

    # 通知から開いた場合の既読処理（notifications/middleware.py）は TemplateResponse にだけ働くため、
    # render ではなく TemplateResponse を返す（14章：対象画面が正常に開いたときだけ既読）。
    return TemplateResponse(
        request,
        "corrections/detail.html",
        {"correction": correction, "proposal_display": (display_proposal(correction.proposal))},
    )


# ==========================================
# 修正申請の取下げ
# ==========================================


@never_cache
@login_required
@require_POST
def correction_withdraw(request, pk):
    """本人の審査中申請のみ取り下げる。"""

    # 他人の申請にはアクセスできない
    get_object_or_404(_submitted_corrections(request.user), pk=pk)

    try:
        withdraw_correction(employee_id=request.user.pk, request_id=pk)

    except CorrectionError as exc:
        messages.error(request, str(exc))

    except (IntegrityError, OperationalError):
        logger.exception(
            "修正申請の取下げに失敗: employee_id=%s request_id=%s", request.user.pk, pk
        )

        messages.error(
            request, "取下げの保存結果を確認できませんでした。申請状態を確認してください。"
        )

    else:
        messages.success(request, "修正申請を取り下げました。")

    return redirect("corrections:detail", pk=pk)
