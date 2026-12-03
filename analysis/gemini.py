"""Gemini API の呼び出し。架空データの検証環境だけで使い、集計済みの数値以外は送らない。

送信してよいかの判断と利用枠・結果の保存は runs.py が行う。
"""

import json
import re
import unicodedata

from django.conf import settings
from django.views.decorators.debug import sensitive_variables

PROMPT_VERSION = 1
FIELDS = {"overview": "総合コメント", "trend": "実績傾向", "checks": "確認候補", "missing": "データ不足"}
MAX_LENGTH = 200

INSTRUCTION = (
    "あなたは勤怠記録の確認を補助します。入力の JSON は架空データの集計値です。"
    "日本語で、各項目を1〜2文、120文字以内で書いてください。"
    "入力にある数値だけを使い、計算や推測で新しい数値を作らないでください。"
    "時間は「○時間」または「○時間○分」と書いてください。"
    "人の能力・意欲・性格・健康・将来を評価または予測しないでください。"
    "遅刻・早退・欠勤・残業は判定しないでください。日付・氏名・URL・記号による装飾は書かないでください。"
    "overview は全体、trend は前月との差、checks は確認が必要な記録、missing は不足している情報です。"
)

# 入力にない内容や、評価・健康状態の推測を含む応答は表示しない。
FORBIDDEN = re.compile(
    r"[<>{}`]|https?:|www\.|[0-9]+月[0-9]+日|病|障害|鬱|うつ|健康|体調|性格|意欲|やる気|怠慢|怠惰|能力|人事評価|"
    r"優秀|問題社員|解雇|処分|懲戒|退職|遅刻|早退|欠勤|残業|さん|氏名|社員番号"
)


class GeminiError(Exception):
    """code は分類だけを持ち、送受信の本文やキーを含めない。sent は外部へ送信したか。"""

    def __init__(self, code, *, sent):
        super().__init__(code)
        self.code = code
        self.sent = sent


def build_payload(analysis):
    """送信を許可した集計値だけを取り出す。"""
    payload = {
        "record_days": analysis.record_days,
        "completed_days": analysis.completed_days,
        "work": _duration(analysis.work_seconds),
        "break": _duration(analysis.break_seconds),
        "incomplete_total": analysis.incomplete_count,
        "incomplete_by_reason": analysis.reason_counts,
        "month_count": len(analysis.months),
        "schedule_information": "missing",
        "previous_month": None,
    }
    if len(analysis.months) == 1:
        month = analysis.months[0]
        comparison = analysis.comparisons.get(month.month)
        if comparison and comparison.previous:
            previous = comparison.previous
            difference = month.work_seconds - previous.work_seconds
            payload["previous_month"] = {
                "completed_days": previous.completed_days,
                "work": _duration(previous.work_seconds),
                "work_difference": _duration(abs(difference)),
                "work_direction": "増加" if difference > 0 else "減少" if difference else "同じ",
                "incomplete_total": previous.incomplete_count,
            }
    return payload


def _duration(seconds):
    minutes = int(seconds) // 60
    return {"hours": minutes // 60, "minutes": minutes % 60}


def _numbers(value):
    if isinstance(value, dict):
        return {number for item in value.values() for number in _numbers(item)}
    return {value} if isinstance(value, int) else set()


def validate_result(text, payload):
    """構造・長さ・根拠（入力にある数値か）・禁止する内容を確かめ、表示してよい文だけを返す。"""
    try:
        data = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise GeminiError("invalid_json", sent=True) from exc
    if not isinstance(data, dict) or set(data) != set(FIELDS):
        raise GeminiError("invalid_schema", sent=True)
    allowed = _numbers(payload)
    result = {}
    for name in FIELDS:
        value = data[name]
        if not isinstance(value, str) or not value.strip() or len(value) > MAX_LENGTH:
            raise GeminiError("invalid_schema", sent=True)
        normalized = unicodedata.normalize("NFKC", value)
        if FORBIDDEN.search(normalized):
            raise GeminiError("forbidden_content", sent=True)
        if not {int(number) for number in re.findall(r"[0-9]+", normalized)} <= allowed:
            raise GeminiError("ungrounded", sent=True)
        result[name] = value.strip()
    return result


def is_installed():
    try:
        from google import genai  # noqa: F401
    except ImportError:
        return False
    return True


@sensitive_variables("key", "client")
def generate(*, model, contents, instruction, schema, timeout_seconds):
    """1回だけ送信し、応答の文字列を返す。SDK の自動再送は使わない。"""
    key = settings.GEMINI_API_KEY
    if not key:
        raise GeminiError("no_key", sent=False)
    try:
        from google import genai
        from google.genai import errors, types

        client = genai.Client(api_key=key, vertexai=False, http_options=types.HttpOptions(
            base_url=settings.GEMINI_BASE_URL or None,
            timeout=max(1, int(timeout_seconds * 1000)),
            retry_options=types.HttpRetryOptions(attempts=1),
        ))
        config = types.GenerateContentConfig(
            system_instruction=instruction, temperature=0.2, max_output_tokens=2048,
            response_mime_type="application/json", response_json_schema=schema,
        )
    except ImportError as exc:
        raise GeminiError("sdk_missing", sent=False) from exc
    except Exception as exc:
        raise GeminiError("client_error", sent=False) from exc
    try:
        return client.models.generate_content(model=model, contents=contents, config=config).text or ""
    except errors.APIError as exc:
        code = {400: "api_rejected", 401: "api_key", 403: "api_key", 404: "model_unavailable",
                429: "api_limit"}.get(exc.code, "api_error")
        raise GeminiError(code, sent=True) from exc
    except Exception as exc:
        # 接続が成立しなかったことが確かな場合だけ、未送信として利用枠を戻す。
        raise GeminiError("network", sent=not _never_connected(exc)) from exc


def _never_connected(exc):
    while exc is not None:
        if type(exc).__name__ in {"ConnectError", "ConnectTimeout"}:
            return True
        exc = exc.__cause__
    return False


SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {name: {"type": "string"} for name in FIELDS},
    "required": list(FIELDS),
    "additionalProperties": False,
}
TEST_SCHEMA = {
    "type": "object", "properties": {"status": {"type": "string"}},
    "required": ["status"], "additionalProperties": False,
}


def generate_summary(payload, *, model, timeout_seconds):
    text = generate(
        model=model, contents=json.dumps(payload, ensure_ascii=False), instruction=INSTRUCTION,
        schema=SUMMARY_SCHEMA, timeout_seconds=timeout_seconds,
    )
    return validate_result(text, payload)


def test_connection(*, model, timeout_seconds):
    """社員情報を含まない固定文で接続を確かめる。"""
    generate(
        model=model, contents="接続テストです。status に ok と返してください。",
        instruction="指定された JSON だけを返してください。", schema=TEST_SCHEMA,
        timeout_seconds=timeout_seconds,
    )
