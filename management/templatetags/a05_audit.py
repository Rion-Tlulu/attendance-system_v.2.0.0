"""A05 読み取り専用の監査ログ一覧データ。"""

from datetime import datetime, time, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from django import template
from django.core.paginator import Paginator
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from auditlog.models import AuditLog
from management.access import is_active_business_admin
from management.navigation import page_links

register = template.Library()
JST = ZoneInfo("Asia/Tokyo")

# 社員証の操作をまとめて絞り込む選択肢と、その表で使う短い操作名。
ID_CARD_FILTER = "id_card"
ID_CARD_ACTIONS = {
    AuditLog.Action.ID_CARD_ISSUE: "発行",
    AuditLog.Action.ID_CARD_REISSUE: "再発行",
    AuditLog.Action.ID_CARD_REVOKE: "失効",
    AuditLog.Action.ID_CARD_STOP: "利用停止",
}

# AI勤怠分析の対象範囲（要件定義書 30章）
AI_SCOPE_LABELS = {"self": "本人", "all": "全社員", "individual": "社員別"}


# ------------------------------------------------------------
# A05 一覧画面
# ------------------------------------------------------------


def _read_filters(request):
    """URL の検索条件を読む。期間の指定がなければ直近30日にする。"""

    today = timezone.localdate()
    month_ago = today - timedelta(days=30)

    return {
        "from_date": (request.GET.get("from_date") or month_ago.isoformat()).strip()[:10],
        "to_date": (request.GET.get("to_date") or today.isoformat()).strip()[:10],
        "action": request.GET.get("action", "").strip()[:80],
        "q": request.GET.get("q", "").strip()[:100],
    }


def _parse_period(filters):
    """検索期間を（開始日, 終了日, エラー文）で返す。"""

    try:
        date_from = parse_date(filters["from_date"])
        date_to = parse_date(filters["to_date"])
    except ValueError:
        date_from = date_to = None

    error = ""
    if not date_from or not date_to:
        error = "開始日と終了日は正しい日付を指定してください。"
    elif date_from > date_to:
        error = "開始日は終了日以前にしてください。"
    elif date_from.year == 1:
        # 日本時間の 0001-01-01 は UTC で西暦1年より前になり、DB で検索できない。
        error = "開始日の年は2年以降を指定してください。"
    elif date_to.year == 9999:
        error = "終了日の年は9998年以前を指定してください。"
    return date_from, date_to, error


def _search_logs(filters, date_from, date_to):
    """検索条件に合う操作履歴。"""

    logs = AuditLog.objects.filter(
        occurred_at__gte=datetime.combine(date_from, time.min, tzinfo=JST),
        occurred_at__lt=datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=JST),
    )

    if filters["action"] == ID_CARD_FILTER:
        logs = logs.filter(action__in=list(ID_CARD_ACTIONS))
    elif filters["action"]:
        logs = logs.filter(action=filters["action"])

    # 社員名・番号で検索する。「姓 名」のように空白で区切った語はすべて含むものに絞る。
    for word in filters["q"].split():
        conditions = Q()
        for person in ("actor", "target_employee"):
            for field in ("employee_number", "last_name", "first_name"):
                conditions |= Q(**{f"{person}__{field}__icontains": word})
        logs = logs.filter(conditions)

    return logs


def _ai_fields(log, details):
    """AI勤怠分析の実行履歴に表示する項目。対象者は内部IDだけを示す。"""

    year, _, month = str(details.get("target_month", "")).partition("-")
    seconds = details.get("duration_seconds")
    scope = AI_SCOPE_LABELS.get(details.get("scope"), "—")
    return {
        "ai_scope": scope,
        "target_name": f"{scope}（ID：{log.target_id}）" if log.target_id else scope,
        "ai_month": f"{year}年{int(month)}月" if month.isdecimal() else "—",
        "ai_target_id": log.target_id or "—",
        "ai_model": details.get("model") or "—",
        "ai_duration": f"{seconds}秒" if seconds is not None else "—",
    }


def _audit_row(log, filters, page_number):
    """操作履歴1件分の表示内容。"""

    actor = log.actor
    target = log.target_employee
    before = log.before_data or {}
    after = log.after_data or {}
    details = log.details or {}
    action_label = log.get_action_display()
    selected_query = urlencode({**filters, "page": page_number, "selected": log.pk})

    return {
        "id": log.pk,
        "occurred_at": log.occurred_at,
        "action_label": action_label,
        "actor_number": actor.employee_number if actor else "システム",
        "actor_name": (actor and actor.display_name) or "システム",
        "target_number": target.employee_number if target else "—",
        "target_name": (target and target.display_name) or after.get("name") or log.target_model,
        "reason": log.reason,
        "before_data": log.before_data,
        "after_data": log.after_data,
        "full_detail_url": reverse("management:audit_detail", args=[log.pk]),
        "detail_url": f"?{selected_query}#audit-selected",
        # 社員証の履歴だけで使う項目
        "card_action": ID_CARD_ACTIONS.get(log.action, action_label),
        "before_status": before.get("status") or "—",
        "after_status": after.get("status") or "—",
        "issue_id": details.get("issue_id") or "—",
        "result": details.get("result") or "—",
        # AI勤怠分析の履歴だけで使う項目
        **(_ai_fields(log, details) if log.action == AuditLog.Action.AI_ANALYSIS else {}),
    }


@register.simple_tag(takes_context=True)
def a05_audit(context):
    """操作履歴の一覧を取得する。テンプレートから {% a05_audit as audit %} のように呼び出す。"""

    request = context.get("request")
    if request is None or not is_active_business_admin(request.user):
        return {"allowed": False}

    filters = _read_filters(request)
    action_choices = [(ID_CARD_FILTER, "社員証（すべて）"), *AuditLog.Action.choices]

    date_from, date_to, period_error = _parse_period(filters)
    errors = [period_error] if period_error else []
    if filters["action"] and filters["action"] not in dict(action_choices):
        errors.append("操作種別を確認してください。")

    logs = AuditLog.objects.none() if errors else _search_logs(filters, date_from, date_to)
    logs = logs.select_related("actor", "target_employee").order_by("-occurred_at", "-pk")
    page_obj = Paginator(logs, 25).get_page(request.GET.get("page"))

    # 詳細を表示する1件。選択がなければ先頭にする。
    page_logs = list(page_obj)
    selected = page_logs[0] if page_logs else None
    for log in page_logs:
        if str(log.pk) == request.GET.get("selected"):
            selected = log

    return {
        "allowed": True,
        "card_view": filters["action"] == ID_CARD_FILTER,
        "ai_view": filters["action"] == AuditLog.Action.AI_ANALYSIS,
        "filters": filters,
        "errors": errors,
        "action_choices": action_choices,
        "total_count": page_obj.paginator.count,
        "page_obj": page_obj,
        "rows": [_audit_row(log, filters, page_obj.number) for log in page_logs],
        "selected_log": selected,
        **page_links(page_obj, filters),
    }


# ------------------------------------------------------------
# A05 詳細画面: 変更前後を読みやすい「項目・値」の一覧で表示する
# ------------------------------------------------------------

AUDIT_TARGET_LABELS = {
    "CorrectionRequest": "修正申請",
    "Employee": "社員",
    "EmploymentInfo": "雇用情報",
    "ExportBatch": "CSV出力",
    "NumberingLedger": "番号保全記録",
    "WorkSession": "勤務記録",
    "Department": "部署",
    "DepartmentRegistration": "部署登録",
    "MonthlyClosing": "月次確定",
    "IDCard": "社員証",
}

AUDIT_FIELD_LABELS = {
    "clock_in_at": "出勤",
    "clock_out_at": "退勤",
    "breaks": "休憩",
    "started_at": "開始",
    "ended_at": "終了",
    "status": "状態",
    "proposal": "修正案",
    "work_date": "勤務日",
    "target_work_date": "移動先の勤務日",
    "original_version": "元の版",
    "version": "版",
    "related_request_id": "関連する旧申請",
    "is_proxy": "代理申請",
    "proxy_reason": "本人申請ができない理由",
    "evidence": "確認資料",
    "reason": "理由",
    "return_reason": "差戻し理由",
    "employee_number": "社員番号",
    "name": "名称・氏名",
    "first_name": "名",
    "last_name": "姓",
    "department": "部署",
    "code": "採番用コード",
    "is_active": "利用中",
    "is_business_admin": "業務管理者権限",
    "hire_date": "入社日",
    "retirement_date": "退職日",
    "target_month": "対象月",
    "month": "対象月",
    "output_id": "出力ID",
    "operation_id": "操作ID",
    "authenticated": "認証",
    "ip": "接続元IPアドレス",
    "count": "件数",
    "kind": "種別",
    "scope": "対象範囲",
    # 修正申請・勤務記録
    "effective_values": "有効値",
    "review_status": "審査結果",
    "correction_id": "申請番号",
    "recorded_at": "記録日時",
    "work_seconds": "実働時間",
    "break_seconds": "休憩時間",
    "withdraw_reason": "取下げ理由",
    "unlock_reason": "解除理由",
    # 社員・在籍
    "leave_date": "退社日",
    "employee_id": "社員の内部ID",
    "employee": "社員",
    "department_choice": "部署",
    "credential_reset": "初期パスワードの再発行",
    "desired_role": "変更後の権限",
    "expected_role": "変更前の権限",
    "change_reason": "変更理由",
    # 月次確定・CSV
    "checked_no_record": "別管理資料との照合を確認",
    "no_record_count": "記録なしの日数",
    "integrity_check_result": "整合検査の結果",
    "snapshot": "確定時の記録",
    "downloaded": "取得したCSV",
    "format": "CSVの種類",
    "manifest": "対象社員と確定版",
    "closing_id": "確定版の番号",
    "actor_id": "実行者の内部ID",
    # 部署・社員番号の保全記録
    "legacy_migration": "旧データからの移行",
    "pending": "照合待ちの記録",
    "verified": "照合済み",
    "numbers": "社員番号の発行記録",
    "departments": "部署",
    "registrations": "部署登録の記録",
    "operations": "操作の記録",
    "department_audits": "部署の操作履歴",
    "ledger_path": "保全記録の保存先",
    "schema": "記録の形式",
    "signature": "署名",
    "payload": "記録内容",
    "value": "値",
    # 社員証・QR打刻
    "issue_id": "発行ID",
    "result": "結果",
    "route": "打刻経路",
    # AI勤怠分析
    "model": "モデル",
    "duration_seconds": "所要時間",
}

# 値が固定の語（英字の内部値）を項目ごとに日本語へ置き換える。
AUDIT_VALUE_LABELS = {
    "kind": {
        "clock_in": "出勤",
        "clock_out": "退勤",
        "break_start": "休憩開始",
        "break_end": "休憩終了",
    },
    "format": {"daily": "日次明細", "monthly": "月次集計"},
    "downloaded": {"daily": "日次明細", "monthly": "月次集計"},
    "scope": {"all": "全社員", "department": "部署別", "employee": "社員を指定", **AI_SCOPE_LABELS},
    "desired_role": {"admin": "業務管理者", "employee": "一般社員"},
    "expected_role": {"admin": "業務管理者", "employee": "一般社員"},
    "route": {"normal": "通常", "qr": "QR打刻"},
}

AUDIT_STATUS_LABELS = {
    "pending": "審査中",
    "approved": "承認済み",
    "returned": "差戻し",
    "withdrawn": "取り下げ済み",
    "finalized": "確定済み",
    "reopened": "確定解除",
    "completed": "完了",
    "working": "勤務中",
    "on_break": "休憩中",
    "no_record": "記録なし",
    "unlocked": "確定解除",
    "open": "未確定",
}

# 状態を表す項目（値を AUDIT_STATUS_LABELS で日本語にする）
AUDIT_STATUS_KEYS = {"status", "review_status"}


def _audit_label(key):
    """項目名を日本語にする。登録のない内部名は、英字のまま見せずに「その他の項目」とする。"""
    if key in AUDIT_FIELD_LABELS:
        return AUDIT_FIELD_LABELS[key]
    return f"その他の項目（{key}）"


def _format_seconds(seconds):
    hours, remainder = divmod(int(seconds), 3600)
    return f"{hours}時間{remainder // 60:02d}分"


def _audit_value(key, value):
    if value is None or value == "" or value == []:
        return "—"
    if isinstance(value, bool):
        return "はい" if value else "いいえ"
    if key in AUDIT_STATUS_KEYS and isinstance(value, str):
        return AUDIT_STATUS_LABELS.get(value, value)
    if key in AUDIT_VALUE_LABELS and isinstance(value, str):
        return AUDIT_VALUE_LABELS[key].get(value, value)
    if key == "duration_seconds":
        return f"{value}秒"
    if key.endswith("_seconds") and isinstance(value, (int, float)):
        return _format_seconds(value)
    if isinstance(value, str):
        parsed = parse_datetime(value) if "T" in value else None
        if parsed is not None:
            if timezone.is_naive(parsed):
                parsed = timezone.make_aware(parsed, JST)
            return timezone.localtime(parsed, JST).strftime("%Y/%m/%d %H:%M")
        parsed_day = parse_date(value) if len(value) == 10 else None
        if parsed_day is not None:
            return parsed_day.strftime("%Y/%m/%d")
        return value
    if isinstance(value, list):
        parts = []
        for entry in value:
            if isinstance(entry, dict) and ("started_at" in entry or "ended_at" in entry):
                parts.append(
                    f"{_audit_value('started_at', entry.get('started_at'))}〜{_audit_value('ended_at', entry.get('ended_at'))}"
                )
            elif isinstance(entry, dict):
                parts.append(
                    "・".join(
                        f"{_audit_label(child_key)}：{_audit_value(child_key, child_value)}"
                        for child_key, child_value in entry.items()
                    )
                )
            else:
                parts.append(_audit_value(key, entry))
        return "、".join(parts)
    if isinstance(value, dict):
        return "・".join(
            f"{_audit_label(child_key)}：{_audit_value(child_key, child_value)}"
            for child_key, child_value in value.items()
        )
    return str(value)


@register.filter
def audit_target_label(model_name):
    """対象の内部名（例: CorrectionRequest）を画面用の名称にする。"""
    return AUDIT_TARGET_LABELS.get(model_name or "", model_name or "—")


@register.filter
def audit_rows(data):
    """監査データ（dict）を [(項目名, 表示値), ...] に変換する。入れ子は1段だけ展開する。"""
    if not isinstance(data, dict) or not data:
        return []
    rows = []
    for key, value in data.items():
        label = _audit_label(key)
        if isinstance(value, dict):
            # 入れ子の項目は「有効値の出勤」のように親の名前を前に付ける。
            for child_key, child_value in value.items():
                rows.append(
                    (f"{label}の{_audit_label(child_key)}", _audit_value(child_key, child_value))
                )
        else:
            rows.append((label, _audit_value(key, value)))
    return rows
