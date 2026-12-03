"""Gemini への送信の許可・利用枠・試行の管理（要件定義書 v2.0.0 の23章）。

外部通信の間は、データベースの書き込みロックを持たない。
"""

import queue
import threading
import uuid
from dataclasses import dataclass
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from auditlog.models import AuditLog

from . import gemini
from .models import AiQuotaSlot, AiSetting, AnalysisRun, SyntheticEmployee

DEADLINE = timedelta(seconds=15)
PACIFIC = ZoneInfo("America/Los_Angeles")
ENVIRONMENT = "synthetic"

ERROR_MESSAGES = {
    "timeout": "タイムアウトしました。「再試行」で新しく分析できます。",
    "network": "通信に失敗しました。「再試行」で新しく分析できます。",
    "api_limit": "Gemini の無料枠の上限に達しました。定型要約を利用してください。",
    "api_key": "APIキーが受け付けられませんでした。AI機能設定を確認してください。",
    "api_rejected": "Gemini が要求を受け付けませんでした。AI機能設定を確認してください。",
    "model_unavailable": "設定中のモデルを利用できません。AI機能設定でモデルを変更してください。",
    "sdk_missing": "Google Gen AI SDK が導入されていません。",
    "no_key": "APIキーが設定されていません。",
    "disabled": "分析中に設定または権限が変わったため、結果を破棄しました。",
    "stale": "分析中に勤怠が更新されたため、結果を破棄しました。もう一度分析してください。",
    "quota_day": "日次の境界をまたいだため送信していません。もう一度分析してください。",
}
DEFAULT_ERROR = "応答を確認できなかったため表示していません。定型要約を利用してください。"


class AnalysisRefused(Exception):
    """送信の条件を満たさないため、外部へ送信しない。"""


@dataclass
class Configuration:
    verification: bool  # 架空データ専用の検証環境か
    allowed: bool       # サーバー設定で AI 分析が許可されているか
    enabled: bool       # 画面の設定も有効か
    model: str
    limit: int


def configuration():
    setting = AiSetting.objects.filter(pk=1).first() or AiSetting()
    verification = settings.AI_DATA_MODE == "synthetic" and not settings.AI_PRODUCTION
    allowed = verification and settings.AI_ANALYSIS_ENABLED
    model = setting.model or settings.GEMINI_MODEL
    limits = [settings.AI_DAILY_LIMIT, settings.AI_FREE_TIER_DAILY_LIMIT]
    if setting.daily_limit is not None:
        limits.append(setting.daily_limit)
    return Configuration(
        verification, allowed, allowed and setting.enabled, model, max(0, min(limits)),
    )


def quota_day(now=None):
    return timezone.localdate(now or timezone.now(), PACIFIC)


def quota_used(day=None):
    """(送信済み, 確保中) の回数。確保中は、送信したか確認できない枠も含む。"""
    states = list(AiQuotaSlot.objects.filter(
        quota_day=day or quota_day(),
    ).exclude(state=AiQuotaSlot.State.RELEASED).values_list("state", flat=True))
    sent = states.count(AiQuotaSlot.State.SENT)
    return sent, len(states) - sent


def can_request(user):
    """利用を許可した18歳以上の業務管理者か（サーバー設定の許可リスト）。"""
    return bool(
        user.is_active and user.is_business_admin
        and user.employee_number in settings.AI_ALLOWED_EMPLOYEE_NUMBERS
    )


def refusal_reason(user=None, employee=None, *, check_quota=True):
    """送信できない理由。送信できる場合は空文字。"""
    config = configuration()
    if not config.verification:
        return "本番では Gemini を利用できません。"
    if not config.enabled:
        return "AI分析は無効です。"
    if settings.AI_REGION != "JP":
        return "日本国内の検証環境だけで利用できます。"
    if config.model not in settings.GEMINI_MODEL_ALLOWLIST:
        return "許可されていないモデルが設定されています。"
    if not settings.GEMINI_API_KEY:
        return "APIキーが設定されていません。"
    if settings.AI_FREE_TIER_DAILY_LIMIT <= 0:
        return "無料枠の上限を確認できないため、利用できません。"
    if user is not None and not can_request(user):
        return "AI分析の実行は、利用を許可された業務管理者だけが行えます。"
    if employee is not None and not SyntheticEmployee.objects.filter(employee=employee).exists():
        return "架空データと確認できない社員のため、送信できません。"
    if check_quota and sum(quota_used()) >= config.limit:
        return "本日の利用枠を使い切りました。定型要約を利用してください。"
    return ""


def _reserve(purpose):
    return AiQuotaSlot.objects.create(quota_day=quota_day(), purpose=purpose)


def _settle(slot_id, *, sent, error=""):
    AiQuotaSlot.objects.filter(pk=slot_id).update(
        state=AiQuotaSlot.State.SENT if sent else AiQuotaSlot.State.RELEASED, error=error,
    )


def _call(slot, function, seconds):
    """期限まで結果を待つ。期限を過ぎた応答は受け取らない。戻り値は (結果, エラー分類)。"""
    if slot.quota_day != quota_day():
        _settle(slot.pk, sent=False, error="quota_day")
        return None, "quota_day"
    answers = queue.Queue(maxsize=1)

    def work():
        try:
            answers.put((function(seconds), None))
        except gemini.GeminiError as exc:
            answers.put((None, exc))
        except Exception:  # 想定外の応答でも、処理中のまま止めない
            answers.put((None, gemini.GeminiError("unexpected", sent=True)))

    threading.Thread(target=work, daemon=True).start()
    try:
        result, error = answers.get(timeout=seconds)
    except queue.Empty:
        _settle(slot.pk, sent=True, error="timeout")
        return None, "timeout"
    _settle(slot.pk, sent=error is None or error.sent, error=error.code if error else "")
    return result, error.code if error else ""


# ----------------------------------------
# 社員別の AI 要約
# ----------------------------------------


def run_key(analysis, model):
    return uuid.uuid5(
        uuid.NAMESPACE_OID, f"{analysis.fingerprint}:{model}:{gemini.PROMPT_VERSION}:{ENVIRONMENT}",
    ).hex


def expire_runs(now=None):
    """期限を過ぎた処理中の試行をタイムアウトにする（画面を開いたときにも判定する）。"""
    now = now or timezone.now()
    overdue = AnalysisRun.objects.filter(status=AnalysisRun.Status.RUNNING, deadline__lte=now)
    if overdue.exists():
        overdue.update(status=AnalysisRun.Status.TIMEOUT, error="timeout", completed_at=now)


def retention_limit():
    return timezone.now() - timedelta(days=settings.AI_RESULT_RETENTION_DAYS)


def purge_results():
    """保存期限を過ぎた生成結果の本文を消す。実行の記録は残す。"""
    return AnalysisRun.objects.filter(started_at__lt=retention_limit()).exclude(result={}).update(result={})


def latest_run(analysis):
    """同じ集計条件の最新の試行。集計や確認事項が変わった古い結果は返さない。"""
    expire_runs()
    return AnalysisRun.objects.filter(
        employee=analysis.employee, fingerprint=run_key(analysis, configuration().model),
        environment=ENVIRONMENT, started_at__gte=retention_limit(),
    ).first()


def start(*, user, analysis):
    """試行を受け付ける。戻り値は (試行, 利用枠)。再利用・重複のときは利用枠が None。"""
    with transaction.atomic():
        actor = get_user_model().objects.select_for_update().get(pk=user.pk)
        now = timezone.now()
        expire_runs(now)
        config = configuration()
        key = run_key(analysis, config.model)
        existing = AnalysisRun.objects.filter(
            employee=analysis.employee, fingerprint=key, started_at__gte=retention_limit(),
            status__in=(AnalysisRun.Status.RUNNING, AnalysisRun.Status.SUCCEEDED),
        ).first()
        # 同じ条件の結果は再利用し、利用枠も使わない。権限と架空データの確認は毎回行う。
        reason = refusal_reason(actor, analysis.employee, check_quota=existing is None)
        if existing is not None and not reason:
            return existing, None
        if reason:
            raise AnalysisRefused(reason)
        if not analysis.has_record:
            raise AnalysisRefused("対象期間に記録がないため、要約を生成しません。")
        run = AnalysisRun.objects.create(
            employee=analysis.employee, period_start=analysis.start, period_end=analysis.end,
            fingerprint=key, environment=ENVIRONMENT, model=config.model,
            prompt_version=gemini.PROMPT_VERSION, requested_by=actor,
            started_at=now, deadline=now + DEADLINE,
        )
        return run, _reserve("analysis")


def execute(*, user, analysis, refresh):
    """AI 要約を生成する。refresh は、応答後に同じ条件で集計し直す関数。"""
    run, slot = start(user=user, analysis=analysis)
    if slot is None:
        return run
    payload = gemini.build_payload(analysis)
    seconds = max(0.1, (run.deadline - timezone.now()).total_seconds())
    result, error = _call(
        slot, lambda limit: gemini.generate_summary(payload, model=run.model, timeout_seconds=limit),
        seconds,
    )
    return _finish(run.pk, user, refresh, result, error)


def _finish(run_id, user, refresh, result, error):
    status = AnalysisRun.Status.SUCCEEDED
    if error:
        status = AnalysisRun.Status.TIMEOUT if error == "timeout" else AnalysisRun.Status.FAILED
    with transaction.atomic():
        run = AnalysisRun.objects.select_for_update().get(pk=run_id)
        actor = get_user_model().objects.get(pk=user.pk)
        now = timezone.now()
        if run.status != AnalysisRun.Status.RUNNING:
            return run  # 期限切れと判定済み。遅れた応答は保存しない。
        if not error and now >= run.deadline:
            status, error = AnalysisRun.Status.TIMEOUT, "timeout"
        elif not error and not (
            configuration().enabled and can_request(actor)
            and SyntheticEmployee.objects.filter(employee_id=run.employee_id).exists()
        ):
            status, error = AnalysisRun.Status.DISCARDED, "disabled"
        elif not error and run_key(refresh(), run.model) != run.fingerprint:
            status, error = AnalysisRun.Status.DISCARDED, "stale"
        run.status, run.error, run.completed_at = status, error, now
        run.result = result if status == AnalysisRun.Status.SUCCEEDED else {}
        run.save(update_fields=["status", "error", "completed_at", "result"])
        AuditLog.objects.create(
            actor=actor, target_employee_id=run.employee_id, action=AuditLog.Action.AI_ANALYSIS,
            target_model="AnalysisRun", target_id=str(run.pk), before_data={},
            after_data={"ai_status": run.status, "model": run.model},
            reason="AI分析の実行",
            details={"started_at": run.period_start.isoformat(), "ended_at": run.period_end.isoformat(),
                     **({"error": error} if error else {})},
        )
    purge_results()
    return run


def error_message(run):
    return ERROR_MESSAGES.get(run.error, DEFAULT_ERROR)


# ----------------------------------------
# A13 設定と接続テスト
# ----------------------------------------


def run_connection_test(*, user, reason):
    """接続テスト。利用枠に計上する。戻り値は成功なら空文字、失敗ならエラー分類。"""
    with transaction.atomic():
        actor = get_user_model().objects.select_for_update().get(pk=user.pk)
        refused = refusal_reason(actor)
        if refused:
            raise AnalysisRefused(refused)
        config = configuration()
        slot = _reserve("connection_test")
    _, error = _call(
        slot, lambda limit: gemini.test_connection(model=config.model, timeout_seconds=limit),
        DEADLINE.total_seconds(),
    )
    AuditLog.objects.create(
        actor=actor, action=AuditLog.Action.AI_SETTING, target_model="AiSetting", target_id="1",
        before_data={}, after_data={"connection_test": "failed" if error else "succeeded",
                                    "model": config.model},
        reason=reason, details={"error": error} if error else {},
    )
    return error


@transaction.atomic
def save_setting(*, user, reason, enabled, model, daily_limit):
    config = configuration()
    if not config.allowed:
        raise AnalysisRefused("サーバー設定で許可されていないため、画面からは変更できません。")
    setting, _ = AiSetting.objects.select_for_update().get_or_create(pk=1)
    before = {"enabled": config.enabled, "model": config.model, "daily_limit": config.limit}
    setting.enabled, setting.model, setting.daily_limit = enabled, model, daily_limit
    setting.save()
    if not enabled:
        # 処理中の応答も保存しない。
        AnalysisRun.objects.filter(status=AnalysisRun.Status.RUNNING).update(
            status=AnalysisRun.Status.DISCARDED, error="disabled", completed_at=timezone.now(),
        )
    AuditLog.objects.create(
        actor=user, action=AuditLog.Action.AI_SETTING, target_model="AiSetting", target_id="1",
        before_data=before, after_data={"enabled": enabled, "model": model, "daily_limit": daily_limit},
        reason=reason, details={},
    )
