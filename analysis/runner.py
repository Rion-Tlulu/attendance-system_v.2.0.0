"""AI勤怠分析の実行（要件定義書 30章）。

    集計する → PC全体で1件に限って生成する → 回答を検証する → 権限と版を再照合して記録する

生成中は DB のトランザクションを開かない（打刻などを待たせないため）。
入力と回答は保存せず、ログにも書かない。監査履歴には決めた項目だけを残す。
"""

import logging
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.views.decorators.debug import sensitive_variables

from auditlog.models import AuditLog
from config.db_errors import SAVE_FAILURE_ERRORS, log_save_failure

from . import insights, ollama
from .summary import build_summary

logger = logging.getLogger("attendance.analysis")

BUSY = "busy"
STALE = "stale"
FORBIDDEN = "forbidden"
NO_DATA = "no_data"
SAVE_FAILED = "save_failed"

MESSAGES = {
    BUSY: "このPCで別の分析を実行しています。終わってから、もう一度お試しください。",
    STALE: "表示した後に勤怠か確定状況が変わりました。最新の集計を開いてから、もう一度お試しください。",
    FORBIDDEN: "利用状態か権限が変わったため、結果を表示できません。",
    SAVE_FAILED: "実行の記録を保存できなかったため、結果を表示しませんでした。",
}

RESULT_SUCCESS = "成功"
RESULT_FAILURE = "失敗"
RESULT_CANCELLED = "中止"


class AnalysisError(Exception):
    def __init__(self, code, message=None):
        super().__init__(message or MESSAGES[code])
        self.code = code


# ----------------------------------------
# PC全体で同時に1件
# ----------------------------------------


def lock_path():
    return Path(settings.AI_ANALYSIS_LOCK_PATH or (
        Path(tempfile.gettempdir()) / "attendance-ai-analysis.lock"
    ))


@contextmanager
def single_run():
    """使用中なら待たずに断る。プロセスが異常終了しても、OS がロックを外す。"""

    path = lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise AnalysisError(BUSY) from None
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


# ----------------------------------------
# 中止
# ----------------------------------------

# 実行中の分析 {(社員ID, 実行ID): Cancellation}。本人が始めた分析だけを中止できる。
_running = {}
_running_lock = threading.Lock()


@contextmanager
def _cancellable(actor_id, run_id):
    control = ollama.Cancellation(settings.AI_ANALYSIS_TIMEOUT_SECONDS)
    key = (actor_id, run_id)
    with _running_lock:
        if key in _running:
            raise AnalysisError(BUSY)
        _running[key] = control
    try:
        yield control
    finally:
        with _running_lock:
            _running.pop(key, None)


def cancel(actor_id, run_id):
    """本人の実行中の分析を中止する。見つかったかどうかを返す。"""

    with _running_lock:
        control = _running.get((actor_id, run_id))
    if control is None:
        return False
    control.cancel()
    return True


# ----------------------------------------
# 監査履歴
# ----------------------------------------


def _record(actor_id, scope, target_id, month, result, started):
    """要件で決めた項目だけを残す。集計・回答・氏名・失敗の詳細は書かない。"""

    AuditLog.objects.create(
        actor_id=actor_id,
        action=AuditLog.Action.AI_ANALYSIS,
        target_model="Employee" if target_id else "",
        target_id=str(target_id or ""),
        details={
            "scope": scope,
            "target_month": month.strftime("%Y-%m"),
            "model": settings.AI_ANALYSIS_MODEL,
            "result": result,
            "duration_seconds": max(1, round(time.monotonic() - started)),
        },
    )


# ----------------------------------------
# 実行
# ----------------------------------------


def _reload_target(employee_id):
    if employee_id is None:
        return None
    return (
        get_user_model().objects.select_related("employment_info")
        .filter(pk=employee_id, is_staff=False, is_superuser=False).first()
    )


@sensitive_variables()
def _generate_lines(summary, control):
    findings = insights.available_findings(summary)
    content = ollama.generate(
        insights.build_messages(summary, findings), insights.answer_schema(findings), control
    )
    try:
        selected = insights.parse_answer(content, findings)
    except insights.InvalidAnswer:
        raise ollama.OllamaError(ollama.INVALID) from None
    return insights.answer_lines(summary, selected)


@sensitive_variables()
def run_analysis(*, actor_id, run_id, scope, month, employee_id, token, still_allowed):
    """分析して画面に表示する文の一覧を返す。分析できない場合は AnalysisError か OllamaError。

    employee_id は本人・社員別の対象者（全社員は None）。token は画面が表示した集計の版。
    still_allowed() は、返す直前にもログイン・利用状態・権限が有効かを DB で確かめる。
    """

    target = _reload_target(employee_id)
    if employee_id is not None and target is None:
        raise AnalysisError(STALE)
    summary = build_summary(scope, month, employee=target)
    if summary.token != token:
        raise AnalysisError(STALE)
    if summary.blocked_reason:
        raise AnalysisError(NO_DATA, summary.blocked_reason)
    if not ollama.is_configured():
        raise ollama.OllamaError(ollama.SETUP)

    with _cancellable(actor_id, run_id) as control, single_run():
        started = time.monotonic()
        lines, failure = None, None
        try:
            lines = _generate_lines(summary, control)
        except ollama.OllamaError as exc:
            failure = exc
        except Exception as exc:
            # 例外の文や変数には集計が入り得るため、種類だけを記録する。
            logger.error("AI勤怠分析で想定外のエラーが起きました: %s", type(exc).__name__)
            failure = ollama.OllamaError(ollama.INVALID)

        try:
            with transaction.atomic():
                if failure is None:
                    failure = _changed_since(
                        summary, control, employee_id, still_allowed
                    )
                if failure is None:
                    result = RESULT_SUCCESS
                elif failure.code == ollama.CANCELLED:
                    result = RESULT_CANCELLED
                else:
                    result = RESULT_FAILURE
                _record(actor_id, scope, employee_id, summary.current.month, result, started)
        except SAVE_FAILURE_ERRORS:
            log_save_failure("ai_analysis", actor_id=actor_id)
            raise AnalysisError(SAVE_FAILED) from None

    if failure is not None:
        raise failure
    return lines


def _changed_since(summary, control, employee_id, still_allowed):
    """生成中に、権限・対象者・集計に使った版が変わっていないかを確かめる。"""

    if control.cancelled:
        return ollama.OllamaError(ollama.CANCELLED)
    if not still_allowed():
        return AnalysisError(FORBIDDEN)
    target = _reload_target(employee_id)
    if employee_id is not None and target is None:
        return AnalysisError(STALE)
    latest = build_summary(summary.scope, summary.current.month, employee=target)
    if latest.token != summary.token or latest.in_progress != summary.in_progress:
        return AnalysisError(STALE)
    return None
