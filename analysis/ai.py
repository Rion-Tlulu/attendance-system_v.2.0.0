"""Gemini による AI 要約（23章 F15-03〜F15-05）。

本番では常に無効（config/settings_production.py が AI_ANALYSIS_ENABLED=False・AI_DATA_MODE=off を強制）。
開発・検証環境で、架空データ（AI_DATA_MODE=synthetic）・許可された利用者・キー設定済み・
無料枠の日次上限が確認できた場合だけ、利用者の操作で 1 回ずつ送信する（自動送信・一括生成はしない）。

- 送信するのは metrics.AnalysisResult.ai_payload() の集計値だけ（氏名・社員番号・内部ID・部署・
  個別日時・理由文・QR・認証情報は送らない）。
- 受付時に試行 ID と 15 秒の期限を記録し、期限を過ぎた応答・旧試行の応答は保存しない。
- 利用枠は送信前に短いトランザクションで仮確保する。送信有無が不明な枠は日次境界まで上限判定に含める。
- 外部通信中は SQLite のトランザクションを持たない。
"""

import json
import logging
import re
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from auditlog.models import AuditLog

from .models import AiQuota, AiSettings, AnalysisRun

logger = logging.getLogger("attendance.analysis")

PROMPT_VERSION = "v1"
TIMEOUT_SECONDS = 15
PACIFIC = ZoneInfo("America/Los_Angeles")
TEXT_LIMIT = 300
ALLOWED_METRIC_IDS = {
    "attendance_days", "completed_days", "work_seconds", "break_seconds", "average_work_seconds",
    "incomplete_count", "incomplete_by_reason", "previous_month_differences", "provisional",
    "missing_reference_info",
}
RESULT_FIELDS = [
    ("overall_comment", "総合コメント"),
    ("trend", "実績傾向"),
    ("check_candidates", "確認候補"),
    ("data_shortage", "データ不足"),
]

RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "overall_comment": {"type": "string"},
        "trend": {"type": "string"},
        "check_candidates": {"type": "string"},
        "data_shortage": {"type": "string"},
        "metric_ids": {"type": "array", "items": {"type": "string", "enum": sorted(ALLOWED_METRIC_IDS)}},
    },
    "required": ["overall_comment", "trend", "check_candidates", "data_shortage", "metric_ids"],
}

INSTRUCTION = """あなたは勤怠記録の確認を補助するアシスタントです。
次の JSON は、架空の社員 1 人の勤怠集計値です（秒は時間に換算して表現してください）。
この集計値だけを根拠に、日本語で簡潔に要約してください。
- overall_comment：全体の要約（1〜2 文）
- trend：前月差などの実績傾向。比較値がなければ「比較できる前月がありません」
- check_candidates：未完了勤務など確認が必要な点。なければ「特にありません」
- data_shortage：所定情報の不足など、判断できない点
- metric_ids：根拠にした項目名
禁止事項：個人の能力・意欲・健康・障害・性格の推測や評価、欠勤・退職などの予測、
法定時間外・割増賃金の判定、具体的な日付・時刻・氏名・社員番号の記載、HTML やコードの出力。
集計値にない数値を作らないでください。
"""


class AiUnavailable(Exception):
    """設定・権限・利用枠の理由で送信しない。"""


class AiLimitReached(AiUnavailable):
    pass


# ---------------------------------------------------------------------------
# 設定と送信の許可
# ---------------------------------------------------------------------------


def is_production():
    return getattr(settings, "APP_ENVIRONMENT", "") == "production"


def _allowed_models():
    return list(getattr(settings, "GEMINI_ALLOWED_MODELS", []))


def effective_config():
    """画面・送信判定で使う実効設定。enabled が False のとき reasons に理由を並べる。"""
    stored = AiSettings.current()
    reasons = []
    model = stored.model_name if stored.model_name in _allowed_models() else settings.GEMINI_MODEL
    env_limit = int(getattr(settings, "AI_DAILY_LIMIT", 10) or 0)
    free_limit = int(getattr(settings, "AI_FREE_TIER_DAILY_LIMIT", 0) or 0)
    limit = min(value for value in (env_limit, free_limit, stored.daily_limit or env_limit) if value is not None)
    if is_production():
        reasons.append("本番環境では Gemini 連携を使いません。")
    if not settings.AI_ANALYSIS_ENABLED:
        reasons.append("環境設定（AI_ANALYSIS_ENABLED）で無効です。")
    if settings.AI_DATA_MODE != "synthetic":
        reasons.append("架空データ専用の環境（AI_DATA_MODE=synthetic）ではありません。")
    if not settings.GEMINI_API_KEY:
        reasons.append("API キーが設定されていません。")
    if model not in _allowed_models():
        reasons.append("許可されたモデルが設定されていません。")
    if free_limit <= 0:
        reasons.append("無料枠の日次上限（AI_FREE_TIER_DAILY_LIMIT）を確認できないため無効です。")
    if not stored.enabled:
        reasons.append("A13 で AI 分析が有効になっていません。")
    return {
        "enabled": not reasons,
        "env_allows": not is_production() and settings.AI_ANALYSIS_ENABLED and settings.AI_DATA_MODE == "synthetic",
        "reasons": reasons,
        "model": model,
        "daily_limit": max(limit, 0),
        "env_limit": env_limit,
        "free_limit": free_limit,
        "stored": stored,
    }


def user_allowed(user):
    """許可リスト（18 歳以上の許可済み利用者の社員番号）に含まれる有効な利用者か。"""
    allowed = set(getattr(settings, "AI_ALLOWED_USERS", []))
    return bool(user.is_authenticated and user.is_active and user.employee_number in allowed)


def can_generate(user, employee, audience):
    """戻り値は (送信できるか, できない理由)。表示と送信直前の両方で使う。"""
    config = effective_config()
    if not config["enabled"]:
        return False, config["reasons"][0]
    if not user_allowed(user):
        return False, "AI 分析の利用を許可された利用者ではありません。"
    if audience == AnalysisRun.Audience.EMPLOYEE and employee.pk != user.pk:
        return False, "本人の分析だけを生成できます。"
    if audience == AnalysisRun.Audience.ADMIN and not user.is_business_admin:
        return False, "業務管理者の権限がありません。"
    if not employee.is_active:
        return False, "利用停止中の社員は AI 分析の対象外です。"
    return True, ""


# ---------------------------------------------------------------------------
# 日次利用枠
# ---------------------------------------------------------------------------


def quota_day(now=None):
    return timezone.localtime(now or timezone.now(), PACIFIC).date()


def usage(day=None):
    day = day or quota_day()
    rows = AiQuota.objects.filter(environment=settings.APP_ENVIRONMENT, quota_day=day)
    return {
        "sent": rows.filter(state=AiQuota.State.SENT).count(),
        "unknown": rows.filter(state=AiQuota.State.UNKNOWN).count(),
        "reserved": rows.filter(state=AiQuota.State.RESERVED).count(),
    }


def reserve_quota(attempt_id, *, purpose="analysis"):
    """送信前の仮確保。上限に達していれば AiLimitReached。"""
    limit = effective_config()["daily_limit"]
    day = quota_day()
    with transaction.atomic():
        used = AiQuota.objects.filter(
            environment=settings.APP_ENVIRONMENT, quota_day=day,
            state__in=[AiQuota.State.RESERVED, AiQuota.State.SENT, AiQuota.State.UNKNOWN],
        ).count()
        if used >= limit:
            raise AiLimitReached("本日の AI 分析の上限に達しました。定型要約と集計は引き続き確認できます。")
        return AiQuota.objects.create(
            attempt_id=attempt_id, environment=settings.APP_ENVIRONMENT, quota_day=day, purpose=purpose,
        )


def _set_quota(quota, state):
    # 送信日が変わった場合は、送信日の枠として数える。
    AiQuota.objects.filter(pk=quota.pk).update(state=state, quota_day=quota_day(), updated_at=timezone.now())


# ---------------------------------------------------------------------------
# 実行
# ---------------------------------------------------------------------------


def expire_stale_runs(employee=None):
    """期限を過ぎた処理中の試行をタイムアウトにする（画面復帰時もサーバーが判定する）。"""
    rows = AnalysisRun.objects.filter(status=AnalysisRun.Status.PENDING, deadline__lte=timezone.now())
    if employee is not None:
        rows = rows.filter(employee=employee)
    return rows.update(status=AnalysisRun.Status.TIMEOUT, error_kind="timeout", completed_at=timezone.now())


def latest_run(employee, analysis, audience):
    """同じ集計（参照版ハッシュ）・環境・公開範囲の最新の試行。"""
    expire_stale_runs(employee)
    config = effective_config()
    return AnalysisRun.objects.filter(
        employee=employee, fingerprint=analysis.fingerprint, audience=audience,
        environment=settings.APP_ENVIRONMENT, data_mode=settings.AI_DATA_MODE,
        model_name=config["model"], prompt_version=PROMPT_VERSION, result_deleted_at__isnull=True,
    ).order_by("-accepted_at", "-pk").first()


def stale_result_exists(employee, analysis, audience):
    """同じ期間で、集計が変わる前に生成した AI 要約があるか（再生成を案内する）。"""
    return AnalysisRun.objects.filter(
        employee=employee, period_start=analysis.period.start, period_end=analysis.period.end,
        audience=audience, status=AnalysisRun.Status.SUCCEEDED, result_deleted_at__isnull=True,
    ).exclude(fingerprint=analysis.fingerprint).exists()


def _audit(run, actor, *, ok, details=None):
    AuditLog.objects.create(
        actor=actor,
        target_employee=run.employee,
        action=AuditLog.Action.AI_ANALYSIS,
        target_model="AnalysisRun",
        target_id=str(run.pk),
        after_data={"status": run.status},
        details={
            "period_start": run.period_start.isoformat(), "period_end": run.period_end.isoformat(),
            "model": run.model_name, "ok": ok, "error_kind": run.error_kind, **(details or {}),
        },
    )


def call_gemini(*, model, prompt, timeout_seconds):
    """Gemini API の呼び出し（テストでは模擬 API に差し替える）。応答の JSON 文字列を返す。"""
    from google import genai
    from google.genai import types

    client = genai.Client(
        api_key=settings.GEMINI_API_KEY,
        http_options=types.HttpOptions(timeout=max(1, int(timeout_seconds * 1000))),
    )
    response = client.models.generate_content(
        model=model,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_json_schema=RESPONSE_SCHEMA,
            temperature=0.2,
            max_output_tokens=1024,
        ),
    )
    return response.text or ""


TIME_PATTERN = re.compile(r"\d{1,2}[:：]\d{2}|\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}月\d{1,2}日")
TAG_PATTERN = re.compile(r"<[^>]+>|```")
COUNT_PATTERN = re.compile(r"(\d+)\s*(件|日)")


def validate_response(text, payload, employee):
    """スキーマ・長さ・禁止情報・根拠との整合を確認する。問題があれば ValueError。"""
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("schema")
    result = {}
    for key, _ in RESULT_FIELDS:
        value = data.get(key)
        if not isinstance(value, str) or not value.strip() or len(value) > TEXT_LIMIT:
            raise ValueError("schema")
        if TIME_PATTERN.search(value) or TAG_PATTERN.search(value):
            raise ValueError("forbidden")
        for secret in (employee.employee_number, employee.last_name, employee.first_name):
            if secret and len(secret) >= 2 and secret in value:
                raise ValueError("forbidden")
        result[key] = value.strip()
    metric_ids = data.get("metric_ids")
    if not isinstance(metric_ids, list) or not metric_ids or not set(metric_ids) <= ALLOWED_METRIC_IDS:
        raise ValueError("schema")
    # 件数・日数は集計値にあるものだけを許す（根拠のない数値を表示しない）。
    known = {
        payload["attendance_days"], payload["completed_days"], payload["incomplete_count"],
        payload["review_day_count"], payload["period_days"], *payload["incomplete_by_reason"].values(),
    }
    for month in payload["months"]:
        known.update({month["attendance_days"], month["completed_days"], month["incomplete_count"],
                      *month["incomplete_by_reason"].values()})
    for diff in payload["previous_month_differences"]:
        known.update(
            abs(value) for key, value in diff.items()
            if key not in {"work_seconds", "break_seconds"} and value is not None
        )
    for number, _unit in COUNT_PATTERN.findall("".join(result.values())):
        if int(number) not in known:
            raise ValueError("unsupported")
    result["metric_ids"] = metric_ids
    return result


def generate(user, employee, analysis, audience):
    """利用者の操作による 1 回の生成。戻り値は AnalysisRun（成功・失敗とも）。"""
    allowed, reason = can_generate(user, employee, audience)
    if not allowed:
        raise AiUnavailable(reason)
    if not analysis.has_records:
        raise AiUnavailable("記録がない期間は要約を生成しません。")
    config = effective_config()
    expire_stale_runs(employee)

    # 同じ集計の成功結果があれば再利用し、処理中の試行があれば重複送信しない。
    existing = latest_run(employee, analysis, audience)
    if existing is not None and existing.status in (AnalysisRun.Status.SUCCEEDED, AnalysisRun.Status.PENDING):
        return existing

    now = timezone.now()
    try:
        with transaction.atomic():
            run = AnalysisRun.objects.create(
                employee=employee, actor=user,
                period_kind=analysis.period.kind, period_start=analysis.period.start, period_end=analysis.period.end,
                fingerprint=analysis.fingerprint, reference_label=analysis.reference_label[:300],
                environment=settings.APP_ENVIRONMENT, data_mode=settings.AI_DATA_MODE,
                audience=audience, model_name=config["model"], prompt_version=PROMPT_VERSION,
                accepted_at=now, deadline=now + timedelta(seconds=TIMEOUT_SECONDS),
            )
    except IntegrityError as exc:  # pragma: no cover - 試行 ID は UUID のため通常起きない
        raise AiUnavailable("受付できませんでした。もう一度お試しください。") from exc

    try:
        quota = reserve_quota(run.attempt_id)
    except AiLimitReached as exc:
        AnalysisRun.objects.filter(pk=run.pk).update(
            status=AnalysisRun.Status.LIMITED, error_kind="limit", completed_at=timezone.now(),
        )
        run.refresh_from_db()
        _audit(run, user, ok=False)
        raise AiLimitReached(str(exc)) from exc

    payload = analysis.ai_payload()
    prompt = INSTRUCTION + "\n" + json.dumps(payload, ensure_ascii=False)
    remaining = (run.deadline - timezone.now()).total_seconds()
    if remaining <= 0:
        _set_quota(quota, AiQuota.State.RELEASED)
        AnalysisRun.objects.filter(pk=run.pk, status=AnalysisRun.Status.PENDING).update(
            status=AnalysisRun.Status.TIMEOUT, error_kind="timeout", completed_at=timezone.now(),
        )
        run.refresh_from_db()
        _audit(run, user, ok=False)
        return run

    # ここから外部送信。送信有無が分かるまでは「不明」として上限判定に含める。
    _set_quota(quota, AiQuota.State.UNKNOWN)
    AnalysisRun.objects.filter(pk=run.pk).update(sent_at=timezone.now())
    status, error_kind, result = AnalysisRun.Status.FAILED, "", {}
    try:
        text = call_gemini(model=config["model"], prompt=prompt, timeout_seconds=remaining)
        _set_quota(quota, AiQuota.State.SENT)
        try:
            result = validate_response(text, payload, employee)
            status = AnalysisRun.Status.SUCCEEDED
        except (ValueError, KeyError, TypeError) as exc:
            status, error_kind = AnalysisRun.Status.INVALID, str(exc) if str(exc) in {"schema", "forbidden", "unsupported"} else "schema"
    except Exception as exc:  # 通信失敗・API 拒否・タイムアウト。本文はログに出さない。
        from google.genai import errors as genai_errors

        if isinstance(exc, genai_errors.APIError):
            _set_quota(quota, AiQuota.State.SENT)
            error_kind = "api_limit" if getattr(exc, "code", None) == 429 else "api_error"
        else:
            error_kind = "timeout" if "timeout" in exc.__class__.__name__.lower() else "network"
            # 送信後の通信失敗・タイムアウトも 1 回と数える。
            _set_quota(quota, AiQuota.State.SENT)
        status = AnalysisRun.Status.TIMEOUT if error_kind == "timeout" else AnalysisRun.Status.FAILED
        logger.warning("Gemini の呼び出しに失敗しました: run=%s kind=%s", run.pk, error_kind)

    # 期限を過ぎた応答・旧試行の応答は保存しない（既にタイムアウト扱いになっていれば上書きしない）。
    run.refresh_from_db(fields=["deadline", "status"])
    late = timezone.now() > run.deadline
    if late and status == AnalysisRun.Status.SUCCEEDED:
        status, error_kind, result = AnalysisRun.Status.TIMEOUT, "timeout", {}
    updated = AnalysisRun.objects.filter(pk=run.pk, status=AnalysisRun.Status.PENDING).update(
        status=status, error_kind=error_kind, result=result, completed_at=timezone.now(),
    )
    run.refresh_from_db()
    if updated and status != AnalysisRun.Status.SUCCEEDED:
        stored = AiSettings.current()
        stored.last_error = AnalysisRun.Status(status).label + (f"（{error_kind}）" if error_kind else "")
        stored.last_error_at = timezone.now()
        if stored.pk:
            stored.save(update_fields=["last_error", "last_error_at", "updated_at"])
    _audit(run, user, ok=run.status == AnalysisRun.Status.SUCCEEDED)
    return run


def connection_test(user):
    """固定文だけを送る接続テスト（社員情報は含めない）。利用枠に 1 件計上する。"""
    import uuid

    config = effective_config()
    if not config["env_allows"] or not settings.GEMINI_API_KEY:
        raise AiUnavailable("この環境では Gemini への接続テストはできません。")
    attempt_id = uuid.uuid4()
    quota = reserve_quota(attempt_id, purpose="connection_test")
    _set_quota(quota, AiQuota.State.UNKNOWN)
    ok = True
    try:
        call_gemini(model=config["model"], prompt="接続テストです。「OK」とだけ JSON で返してください。",
                    timeout_seconds=TIMEOUT_SECONDS)
    except Exception:
        ok = False
    _set_quota(quota, AiQuota.State.SENT)
    stored = AiSettings.current()
    stored.last_test_at = timezone.now()
    stored.last_test_ok = ok
    if not ok:
        stored.last_error, stored.last_error_at = "接続テストに失敗しました。", timezone.now()
    stored.save()
    AuditLog.objects.create(
        actor=user, action=AuditLog.Action.AI_CONNECTION_TEST, target_model="AiSettings", target_id="1",
        after_data={"ok": ok}, details={"model": config["model"]},
    )
    return ok


def purge_expired_results(now=None):
    """保有期間（既定 180 日）を過ぎた生成結果の本文を削除する。実行記録は残す。"""
    days = int(getattr(settings, "AI_RESULT_RETENTION_DAYS", 180))
    border = (now or timezone.now()) - timedelta(days=days)
    return AnalysisRun.objects.filter(accepted_at__lt=border, result_deleted_at__isnull=True).update(
        result={}, result_deleted_at=timezone.now(),
    )
