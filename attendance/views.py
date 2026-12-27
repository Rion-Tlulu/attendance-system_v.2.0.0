"""社員の打刻ホーム・打刻処理・月次勤怠・日別詳細ビュー。"""

import logging
import uuid
from datetime import date

from django.contrib import messages
from django.contrib.auth import logout
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, OperationalError, transaction
from django.http import Http404
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from corrections.forms import CorrectionBreakFormSet, CorrectionValuesForm
from corrections.models import CorrectionRequest
from corrections.services import is_month_finalized, pending_for_day

from .forms import ClockActionForm, MonthSelectForm
from .models import BreakInterval, ClockEvent, WorkSession
from .reporting import (
    build_comparison_rows,
    build_daily_row,
    build_monthly_report,
    calculate_duration,
    format_datetime,
    format_duration,
    get_breaks,
    get_corrections,
    get_daily_session,
)
from .services import ClockActionError, record_clock_action
from .validation import is_employed_on

logger = logging.getLogger(__name__)


# C01 で打刻結果を一度だけ案内するためのメッセージタグ。
CLOCK_RESULT_TAG = "clock-result"


ACTION_LABELS = {
    ClockEvent.Kind.CLOCK_IN: "出勤",
    ClockEvent.Kind.CLOCK_OUT: "退勤",
    ClockEvent.Kind.BREAK_START: "休憩開始",
    ClockEvent.Kind.BREAK_END: "休憩終了",
}


# ==================================================
# E01：打刻ホーム
# ==================================================


def _current_session(employee, today):
    """画面に表示する勤務を返す。前日から続く勤務があればそれを、なければ今日の勤務を選ぶ。"""

    sessions = WorkSession.objects.filter(employee=employee)
    in_progress = sessions.filter(
        status__in=[WorkSession.Status.WORKING, WorkSession.Status.ON_BREAK]
    ).first()
    return in_progress or sessions.filter(work_date=today).first()


def _is_empty_record(session):
    """打刻も休憩もない、空の勤務レコードかどうか。"""

    return (
        session.status == WorkSession.Status.NO_RECORD
        and session.clock_in_at is None
        and session.clock_out_at is None
        and not ClockEvent.objects.filter(work_session=session).exists()
        and not BreakInterval.objects.filter(work_session=session).exists()
    )


def _available_actions(session, can_clock_in):
    """今の勤務状態で押せる打刻の種類を返す。"""

    if session is not None and session.status == WorkSession.Status.WORKING:
        return [ClockEvent.Kind.BREAK_START, ClockEvent.Kind.CLOCK_OUT]

    if session is not None and session.status == WorkSession.Status.ON_BREAK:
        return [ClockEvent.Kind.BREAK_END]

    if can_clock_in and (session is None or _is_empty_record(session)):
        return [ClockEvent.Kind.CLOCK_IN]

    return []


@never_cache
@login_required
def home(request):
    """ログイン社員の打刻ホーム画面。"""

    employee = request.user
    now = timezone.now()
    today = timezone.localtime(now).date()

    session = _current_session(employee, today)
    target_date = session.work_date if session else today

    breaks = []
    clock_events = []
    if session is not None:
        breaks = list(
            BreakInterval.objects.filter(work_session=session).order_by("started_at", "pk")
        )
        clock_events = list(
            ClockEvent.objects.filter(work_session=session).order_by("recorded_at", "pk")
        )

    # 最後の原打刻。日をまたいだ退勤や前日の記録も確認できるよう、勤務日で絞らない（06章）。
    # 打刻後は自動でログアウトするため、応答を受け取れなかったときの確認にも使う。
    last_event = (
        ClockEvent.objects.filter(work_session__employee=employee)
        .select_related("work_session")
        .order_by("-recorded_at", "-pk")
        .first()
    )

    # 審査中の申請がある日と、確定済みの月は打刻できない。
    pending_request = pending_for_day(employee, target_date)
    is_finalized = is_month_finalized(employee, target_date)
    # 06章：在籍期間外の日は出勤できない（出勤ボタンを表示しない）
    can_clock_in_today = is_employed_on(employee, today)

    actions = []
    if not pending_request and not is_finalized:
        actions = _available_actions(session, can_clock_in_today)

    # 操作IDは、同じボタンが2回送信されたことを見分けるために使う。
    buttons = [
        {"kind": kind, "label": ACTION_LABELS[kind], "operation_id": str(uuid.uuid4())}
        for kind in actions
    ]

    duration = calculate_duration(session, breaks)

    context = {
        "now": now,
        "today": today,
        "target_date": target_date,
        "session": session,
        "buttons": buttons,
        "action_buttons": {button["kind"]: button for button in buttons},
        "clock_events": clock_events,
        "breaks": breaks,
        "last_event": last_event,
        "pending_request": pending_request,
        "is_finalized": is_finalized,
        "can_clock_in_today": can_clock_in_today,
        "is_overnight": bool(
            session is not None
            and session.work_date < today
            and session.status in (WorkSession.Status.WORKING, WorkSession.Status.ON_BREAK)
        ),
        "break_duration": format_duration(duration.break_seconds) if duration.complete else None,
        "work_duration": format_duration(duration.work_seconds) if duration.complete else None,
    }
    return TemplateResponse(request, "employee/home.html", context)


# ==================================================
# 打刻の保存（POST専用）
# ==================================================


@never_cache
@login_required
@require_POST
def clock_action(request):
    """出勤・休憩開始・休憩終了・退勤を記録する。"""

    form = ClockActionForm(request.POST)

    # 入力値を検証
    if not form.is_valid():
        messages.error(request, "打刻情報が正しくありません。画面を再読み込みしてください。")

        return redirect("attendance:home")

    kind = form.cleaned_data["action"]
    operation_id = form.cleaned_data["operation_id"]

    try:
        # 打刻とセッションの無効化を1回で確定し、片方だけが保存されることを防ぐ（04章）。
        # 保存できなかった場合は両方とも取り消され、ログインしたままになる。
        with transaction.atomic():
            result = record_clock_action(
                employee_id=request.user.pk,
                kind=kind,
                operation_id=operation_id,
                expected_work_date=form.cleaned_data["work_date"],
                expected_session_id=form.cleaned_data["session_id"],
                expected_version=form.cleaned_data["session_version"],
            )
            request.session.delete()

    except ClockActionError as exc:
        # 勤務状態などの業務ルール違反
        messages.error(request, str(exc))

    except (IntegrityError, OperationalError):
        # データベース処理の失敗
        logger.exception(
            "打刻のDB処理に失敗しました: employee_id=%s kind=%s", request.user.pk, kind
        )

        messages.warning(
            request,
            "通信または保存処理の結果を"
            "確認できませんでした。"
            "最新の勤務状態を確認してから"
            "操作してください。",
        )

    else:
        # 04章：保存成功後は現在のセッションを無効化して C01 へ戻す。
        # 案内には種別と時刻だけを含め、氏名・社員番号・勤怠履歴は含めない。
        # メッセージは一度だけ表示され、再読み込み・戻る操作では再表示されない。
        saved_kind = result.event.kind
        recorded_time = timezone.localtime(result.event.recorded_at).strftime("%H:%M")
        label = ACTION_LABELS.get(saved_kind, ACTION_LABELS[kind])

        logout(request)

        if result.already_recorded:
            # 同じ操作IDの再送：保存済みの元結果を返す。
            text = f"保存済みの{label}を確認しました {recorded_time}。ログアウトしました"
        else:
            text = f"{label}を記録しました {recorded_time}。ログアウトしました"

        messages.success(request, text, extra_tags=CLOCK_RESULT_TAG)

        return redirect("accounts:login")

    # 未保存（業務ルール違反）や結果不明の場合はログアウトせず、原因と次の操作を示す。
    return redirect("attendance:home")


# ==================================================
# E02：月次勤怠一覧（1日〜月末を1ページ）
# ==================================================


@never_cache
@login_required
def monthly_attendance(request):
    """ログイン社員の月次勤怠一覧。"""

    current_month = timezone.localdate().replace(day=1)

    # ----------------------------------------------
    # 年月の取得と検証
    # ----------------------------------------------

    if "month" in request.GET:
        form = MonthSelectForm(request.GET)

        if not form.is_valid():
            return TemplateResponse(
                request, "employee/monthly.html", {"form": form, "report": None}, status=400
            )

        target_month = form.cleaned_data["month"]

    else:
        target_month = current_month

        form = MonthSelectForm(initial={"month": target_month.strftime("%Y-%m")})

    report = build_monthly_report(request.user, target_month)

    # 翌月へのリンクは当月まで（未来の月は開かない）
    current_month_query = current_month.strftime("%Y-%m")
    next_month_query = report.next_month
    if next_month_query and next_month_query > current_month_query:
        next_month_query = None

    context = {
        "form": form,
        "report": report,
        "rows": report.rows,
        "previous_month_query": report.previous_month,
        "next_month_query": next_month_query,
        "is_current_month": target_month == current_month,
        "current_month_query": current_month_query,
        # 有効な完了勤務のある日数（08章。A04・月次 CSV と同じ基準）。
        # 所定勤務日数や出勤予定日数ではない。
        "completed_work_days": sum(row.work_seconds is not None for row in report.rows),
    }
    return TemplateResponse(request, "employee/monthly.html", context)


# ==================================================
# E03：日別詳細
# ==================================================


def _break_row(number, item):
    """休憩1件分の表示内容。"""

    if item.ended_at is None:
        duration = "未終了"
    elif item.ended_at <= item.started_at:
        duration = "記録に矛盾があります"
    else:
        duration = format_duration(int((item.ended_at - item.started_at).total_seconds()))

    return {
        "number": number,
        "start": format_datetime(item.started_at),
        "end": format_datetime(item.ended_at),
        "duration": duration,
    }


@never_cache
@login_required
def daily_attendance(request, year, month, day):
    """ログイン社員本人の日別勤怠詳細。"""

    try:
        work_day = date(year, month, day)
    except (ValueError, OverflowError) as exc:
        raise Http404("指定された日付は存在しません。") from exc

    employee = request.user
    session = get_daily_session(employee, work_day)
    breaks = get_breaks(session)
    corrections = get_corrections(session, employee, work_day)
    is_finalized = is_month_finalized(employee, work_day)
    is_future_day = work_day > timezone.localdate()

    # 記録がなく在籍期間外の日は「在籍対象外」と表示し、申請の対象にしない。
    # 期間外でも、以前の勤務が残っている日は訂正できる。
    out_of_employment = session is None and not is_employed_on(employee, work_day)

    can_submit_correction = (
        not is_future_day
        and not is_finalized
        and not out_of_employment
        and not pending_for_day(employee, work_day)
    )

    original_events = []
    if session is not None:
        original_events = list(
            ClockEvent.objects.filter(work_session=session).order_by("recorded_at", "pk")
        )

    pending_correction = None
    for item in corrections:
        if item.status == CorrectionRequest.Status.PENDING:
            pending_correction = item
            break

    context = {
        "work_day": work_day,
        "summary": build_daily_row(work_day, session, is_finalized, corrections=corrections),
        "session": session,
        "moved_to": session.moved_to if session else None,
        # 原打刻と現在の有効値の比較
        "comparison_rows": build_comparison_rows(session, breaks, original_events),
        "break_rows": [_break_row(number, item) for number, item in enumerate(breaks, start=1)],
        "original_events": original_events,
        "corrections": corrections,
        # 04章：E02 の同じ年月・日付の行へ戻る
        "month_query": work_day.strftime("%Y-%m"),
        "return_anchor": f"day-{work_day.isoformat()}",
        "out_of_employment": out_of_employment,
        "correction_form": CorrectionValuesForm(
            initial={
                "clock_in_at": session.clock_in_at if session else None,
                "clock_out_at": session.clock_out_at if session else None,
            }
        ),
        "correction_break_formset": CorrectionBreakFormSet(
            initial=[
                {"started_at": item.started_at, "ended_at": item.ended_at} for item in breaks[:20]
            ]
            or [{}],
            prefix="breaks",
        ),
        "is_finalized": is_finalized,
        "pending_correction": pending_correction,
        "is_future_day": is_future_day,
        "can_submit_correction": can_submit_correction,
    }
    return TemplateResponse(request, "employee/daily.html", context)
