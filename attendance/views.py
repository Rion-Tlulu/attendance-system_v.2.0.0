"""社員の打刻ホーム・打刻処理・月次勤怠・日別詳細ビュー。"""

import logging
import uuid
from datetime import date
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth import logout
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, OperationalError, transaction
from django.http import Http404
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from analysis.periods import month_link_query
from corrections.models import CorrectionRequest
from corrections.forms import CorrectionValuesForm, CorrectionBreakFormSet
from corrections.services import pending_for_day

from .forms import ClockActionForm, MonthSelectForm
from .models import (
    BreakInterval,
    ClockEvent,
    MonthlyClosing,
    WorkSession,
)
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
from .validation import is_employed_on
from .services import (
    ClockActionError,
    record_clock_action,
)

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
# Phase 5：打刻ホーム
# ==================================================


@never_cache
@login_required
def home(request):
    """ログイン社員の打刻ホーム画面。"""

    employee = request.user

    now = timezone.now()
    today = timezone.localtime(now).date()

    # 06章：在籍期間外の日は出勤できない（出勤ボタンを表示しない）
    can_clock_in_today = is_employed_on(employee, today)

    # 前日以前から続いている勤務を優先する
    session = WorkSession.objects.filter(
        employee=employee,
        status__in=[
            WorkSession.Status.WORKING,
            WorkSession.Status.ON_BREAK,
        ],
    ).first()

    # 進行中の勤務がなければ本日分を取得
    if session is None:
        session = WorkSession.objects.filter(
            employee=employee,
            work_date=today,
        ).first()

    breaks = []
    pending_request = False

    # 最後の原打刻。日をまたいだ退勤や前日の記録も確認できるよう、勤務日で絞らない（06章）。
    # 打刻後は自動でログアウトするため、応答を受け取れなかったときの確認にも使う。
    last_event = (
        ClockEvent.objects.filter(work_session__employee=employee)
        .select_related("work_session")
        .order_by("-recorded_at", "-pk")
        .first()
    )
    available_actions = []

    if session is not None:

        # 現在の勤務に紐づく休憩
        breaks = list(
            BreakInterval.objects.filter(
                work_session=session,
            ).order_by(
                "started_at",
                "pk",
            )
        )

        # 修正申請の審査中か確認
        pending_request = CorrectionRequest.objects.filter(
            employee=employee, work_date=session.work_date,
            status=CorrectionRequest.Status.PENDING,
        ).exists()

        target_date = session.work_date

    else:
        target_date = today

    pending_request = pending_request or pending_for_day(employee, target_date)

    # 対象勤務月が確定済みか確認
    is_finalized = MonthlyClosing.objects.filter(
        employee=employee,
        target_month=target_date.replace(day=1),
        status=MonthlyClosing.Status.FINALIZED,
    ).exists()

    # ----------------------------------------------
    # 勤務状態に応じた打刻ボタン
    # ----------------------------------------------

    if not pending_request and not is_finalized:

        if session is None:
            if can_clock_in_today:
                available_actions = [
                    ClockEvent.Kind.CLOCK_IN,
                ]

        elif session.status == WorkSession.Status.WORKING:
            available_actions = [
                ClockEvent.Kind.BREAK_START,
                ClockEvent.Kind.CLOCK_OUT,
            ]

        elif session.status == WorkSession.Status.ON_BREAK:
            available_actions = [
                ClockEvent.Kind.BREAK_END,
            ]

        elif session.status == WorkSession.Status.NO_RECORD:

            if (
                can_clock_in_today
                and session.clock_in_at is None
                and session.clock_out_at is None
                and not ClockEvent.objects.filter(work_session=session).exists()
                and not BreakInterval.objects.filter(work_session=session).exists()
            ):
                available_actions = [
                    ClockEvent.Kind.CLOCK_IN,
                ]

    # ----------------------------------------------
    # 実働・休憩時間の計算
    # Phase 6の共通計算処理を使用
    # ----------------------------------------------

    duration = calculate_duration(
        session,
        breaks,
    )

    break_duration = (
        format_duration(duration.break_seconds) if duration.complete else None
    )

    work_duration = (
        format_duration(duration.work_seconds) if duration.complete else None
    )

    # ----------------------------------------------
    # 打刻ボタンと操作ID
    # ----------------------------------------------

    buttons = [
        {
            "kind": kind,
            "label": ACTION_LABELS[kind],
            "operation_id": str(uuid.uuid4()),
        }
        for kind in available_actions
    ]

    # ----------------------------------------------
    # 新UI表示用：操作種類ごとに整理
    # ----------------------------------------------

    action_buttons = {button["kind"]: button for button in buttons}

    # ----------------------------------------------
    # 現在の勤務に紐づく原打刻履歴
    # ----------------------------------------------

    clock_events = []

    if session is not None:
        clock_events = list(
            ClockEvent.objects.filter(
                work_session=session,
            ).order_by(
                "recorded_at",
                "pk",
            )
        )

    # ----------------------------------------------
    # テンプレートへ渡す情報
    # ----------------------------------------------

    context = {
        "now": now,
        "today": today,
        "target_date": target_date,
        "session": session,
        "action_buttons": action_buttons,
        "clock_events": clock_events,
        "breaks": breaks,
        "last_event": last_event,
        "buttons": buttons,
        "pending_request": pending_request,
        "is_finalized": is_finalized,
        "can_clock_in_today": can_clock_in_today,
        "is_overnight": bool(
            session is not None
            and session.work_date < today
            and session.status
            in (
                WorkSession.Status.WORKING,
                WorkSession.Status.ON_BREAK,
            )
        ),
        "break_duration": break_duration,
        "work_duration": work_duration,
    }

    return TemplateResponse(
        request,
        "employee/home.html",
        context,
    )


# ==================================================
# Phase 5：打刻処理（POST専用）
# ==================================================


@never_cache
@login_required
@require_POST
def clock_action(request):
    """出勤・休憩開始・休憩終了・退勤を記録する。"""

    form = ClockActionForm(request.POST)

    # 入力値を検証
    if not form.is_valid():

        messages.error(
            request,
            "打刻情報が正しくありません。" "画面を再読み込みしてください。",
        )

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
        messages.error(
            request,
            str(exc),
        )

    except (IntegrityError, OperationalError):

        # データベース処理の失敗
        logger.exception(
            "打刻のDB処理に失敗しました: " "employee_id=%s kind=%s",
            request.user.pk,
            kind,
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
# Phase 6：月次勤怠一覧（1日〜月末を1ページ）
# ==================================================


def _analysis_url(target_month):
    query = month_link_query(target_month)
    return reverse("attendance:analysis") + "?" + urlencode(query) if query else ""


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
                request,
                "employee/monthly.html",
                {
                    "form": form,
                    "report": None,
                },
                status=400,
            )

        target_month = form.cleaned_data["month"]

    else:

        target_month = current_month

        form = MonthSelectForm(
            initial={
                "month": target_month.strftime("%Y-%m"),
            }
        )

    # ----------------------------------------------
    # 月次勤怠の集計
    # ----------------------------------------------

    # 月の集計はページ切替とは独立して
    # 対象月の全日付を対象に行う
    report = build_monthly_report(
        request.user,
        target_month,
    )

    # ----------------------------------------------
    # 04章：日別一覧は1日から月末まで日付の昇順で1ページに表示する（週で分けない）
    # ----------------------------------------------

    current_month_query = current_month.strftime("%Y-%m")
    previous_month_query = report.previous_month
    # 翌月は当月まで（未来月は開かない）
    next_month_query = (
        report.next_month
        if report.next_month and report.next_month <= current_month_query
        else None
    )

    # 勤務記録日数：有効な完了勤務のある日数（08章。A04・月次 CSV と同じ基準）。
    # 所定勤務日数や出勤予定日数ではない。
    completed_work_days = sum(row.work_seconds is not None for row in report.rows)

    context = {
        "form": form,
        "report": report,
        "rows": report.rows,
        "previous_month_query": previous_month_query,
        "next_month_query": next_month_query,
        "is_current_month": target_month == current_month,
        "current_month_query": current_month_query,
        "completed_work_days": completed_work_days,
        # 23章：E02 から対象月の E04（自分の勤怠分析）を開く。
        "analysis_url": _analysis_url(target_month),
    }

    return TemplateResponse(
        request,
        "employee/monthly.html",
        context,
    )


# ==================================================
# Phase 6：日別詳細
# ==================================================


@never_cache
@login_required
def daily_attendance(request, year, month, day):
    """ログイン社員本人の日別勤怠詳細。"""

    # ----------------------------------------------
    # 日付の妥当性を確認
    # ----------------------------------------------

    try:
        work_day = date(
            year,
            month,
            day,
        )

    except (ValueError, OverflowError) as exc:

        raise Http404("指定された日付は存在しません。") from exc

    # ----------------------------------------------
    # ログイン社員本人の勤務を取得
    # ----------------------------------------------

    session = get_daily_session(
        request.user,
        work_day,
    )

    month_start = work_day.replace(day=1)

    # ----------------------------------------------
    # 月次確定状態
    # ----------------------------------------------

    is_finalized = MonthlyClosing.objects.filter(
        employee=request.user,
        target_month=month_start,
        status=MonthlyClosing.Status.FINALIZED,
    ).exists()

    # 日別の集計と3種類の状態
    corrections = get_corrections(session, request.user, work_day)
    summary = build_daily_row(
        work_day,
        session,
        is_finalized,
        corrections=corrections,
    )

    # ----------------------------------------------
    # 休憩と修正申請履歴
    # ----------------------------------------------

    breaks = get_breaks(session)


    # 新UI用：審査中の修正申請を取得
    pending_correction = next(
        (
            item
            for item in corrections
            if item.status == CorrectionRequest.Status.PENDING
        ),
        None,
    )

    # 新UI用：新規修正申請を開始できるか
    is_future_day = work_day > timezone.localdate()

    can_submit_correction = (
        not is_future_day and not is_finalized and not pending_for_day(request.user, work_day)
        # 在籍対象外で記録がない日は申請対象にしない（期間外の旧勤務は訂正できる）
        and (session is not None or is_employed_on(request.user, work_day))
    )

    # ----------------------------------------------
    # 原打刻の取得
    # ----------------------------------------------

    if session is not None:

        original_events = list(
            ClockEvent.objects.filter(
                work_session=session,
            ).order_by(
                "recorded_at",
                "pk",
            )
        )

    else:
        original_events = []

    # ----------------------------------------------
    # 原打刻と現在の有効値の比較
    # ----------------------------------------------

    comparison_rows = build_comparison_rows(
        session,
        breaks,
        original_events,
    )

    # ----------------------------------------------
    # 休憩の詳細表示
    # ----------------------------------------------

    break_rows = []

    for number, item in enumerate(
        breaks,
        start=1,
    ):

        if item.ended_at is None:
            duration_label = "未終了"

        elif item.ended_at <= item.started_at:
            duration_label = "記録に矛盾があります"

        else:

            duration_seconds = int((item.ended_at - item.started_at).total_seconds())

            duration_label = format_duration(duration_seconds)

        break_rows.append(
            {
                "number": number,
                "start": format_datetime(item.started_at),
                "end": format_datetime(item.ended_at),
                "duration": duration_label,
            }
        )

    # ----------------------------------------------
    # 04章：E02 の同じ年月・日付の行へ戻る
    # ----------------------------------------------

    return_anchor = f"day-{work_day.isoformat()}"

    # 04章：「記録なし」と「在籍対象外」を区別する
    out_of_employment = session is None and not is_employed_on(request.user, work_day)

    # ----------------------------------------------
    # テンプレートへ渡す情報
    # ----------------------------------------------

    context = {
        "work_day": work_day,
        "summary": summary,
        "session": session,
        "moved_to": session.moved_to if session is not None else None,
        "comparison_rows": comparison_rows,
        "break_rows": break_rows,
        "original_events": original_events,
        "corrections": corrections,
        "month_query": month_start.strftime("%Y-%m"),
        "return_anchor": return_anchor,
        "out_of_employment": out_of_employment,
        "correction_form": CorrectionValuesForm(initial={
            "clock_in_at": session.clock_in_at if session else None,
            "clock_out_at": session.clock_out_at if session else None,
        }),
        "correction_break_formset": CorrectionBreakFormSet(initial=[{
            "started_at": item.started_at, "ended_at": item.ended_at,
        } for item in breaks][:20] or [{}], prefix="breaks"),
        "is_finalized": is_finalized,
        "pending_correction": pending_correction,
        "is_future_day": is_future_day,
        "can_submit_correction": can_submit_correction,
    }

    return TemplateResponse(
        request,
        "employee/daily.html",
        context,
    )
