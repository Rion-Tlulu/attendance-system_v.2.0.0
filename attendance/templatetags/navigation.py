"""左メニュー（21章 階層メニュー）の現在地を判定するテンプレートタグ。"""

from django import template
from django.conf import settings
from django.urls import reverse

register = template.Library()

# (グループ見出し, アイコン, [(リンク名, URL名, 現在地とみなすビュー名の集合, アイコン)])
MANAGEMENT_MENU = [
    ("勤怠管理", "fa-regular fa-calendar-days", [
        ("勤怠一覧", "management:attendance_list", {"management:attendance_list", "management:home"}, "fa-regular fa-file-lines"),
        ("申請一覧", "management:corrections", {"management:corrections", "management:correction_detail"}, "fa-regular fa-file-lines"),
    ]),
    ("月次管理", "fa-solid fa-chart-simple", [
        ("月次詳細と出力", "management:attendance_list", {
            "management:employee_month", "management:bulk_export",
            "management:batch_detail", "management:proxy_correction",
        }, "fa-regular fa-file-lines"),
    ]),
    ("社員・権限管理", "fa-solid fa-users", [
        ("社員管理", "management:employees", {
            "management:employees", "management:employee_create", "management:employee_edit",
            "management:employment_edit", "management:employee_password_reset",
            "management:employee_status", "management:qr_card_action", "management:qr_card_print",
        }, "fa-regular fa-user"),
        ("部署登録", "management:department_list", {
            "management:department_list", "management:department_create",
            "management:department_edit", "management:department_registration_result",
        }, "fa-solid fa-layer-group"),
        ("業務管理者の権限管理", "management:role_list", {"management:role_list", "management:employee_role"}, "fa-solid fa-shield-halved"),
    ]),
    ("運用メニュー", "fa-solid fa-clock-rotate-left", [
        ("操作履歴", "management:audit_history", {"management:audit_history", "management:audit_detail"}, "fa-regular fa-file-lines"),
        ("端末管理", "management:terminal_list", {
            "management:terminal_list", "management:terminal_create", "management:terminal_action",
        }, "fa-solid fa-desktop"),
        ("アカウントと使い方", "management:account", {
            "management:account", "management:guide", "management:password_change",
        }, "fa-regular fa-circle-question"),
    ]),
    ("AI勤怠分析", "fa-solid fa-magnifying-glass-chart", [
        ("AI勤怠分析一覧", "management:analysis_list", {
            "management:analysis_list", "management:analysis_detail", "management:analysis_reference",
        }, "fa-solid fa-chart-simple"),
        ("AI分析履歴", "management:analysis_history", {"management:analysis_history"}, "fa-solid fa-clock-rotate-left"),
        ("AI機能設定", "management:ai_settings", {
            "management:ai_settings", "management:ai_setting_edit", "management:ai_connection_test",
        }, "fa-solid fa-gear"),
    ]),
]

EMPLOYEE_MENU = [
    ("打刻メニュー", "fa-regular fa-clock", [
        ("打刻ホーム", "attendance:home", {"attendance:home"}, "fa-solid fa-house"),
    ]),
    ("勤怠メニュー", "fa-regular fa-calendar-days", [
        ("自分の勤怠", "attendance:monthly", {"attendance:monthly", "attendance:daily", "attendance:analysis", "corrections:*"}, "fa-regular fa-file-lines"),
    ]),
    ("アカウントメニュー", "fa-solid fa-gear", [
        ("アカウントと使い方", "accounts:overview", {"accounts:*"}, "fa-regular fa-circle-question"),
    ]),
]


def _matches(view_name, namespace, patterns):
    return view_name in patterns or f"{namespace}:*" in patterns


@register.simple_tag(takes_context=True)
def side_menu(context):
    """表示中の役割のメニューと、現在地・開いた中項目を返す。"""
    request = context.get("request")
    match = getattr(request, "resolver_match", None)
    view_name = getattr(match, "view_name", "") or ""
    namespace = getattr(match, "namespace", "") or ""
    is_management = namespace == "management"
    groups = []
    for index, (label, icon, links) in enumerate(MANAGEMENT_MENU if is_management else EMPLOYEE_MENU):
        items = []
        for link_label, url_name, patterns, link_icon in links:
            items.append({
                "label": link_label,
                "icon": link_icon,
                "url": reverse(url_name),
                "current": _matches(view_name, namespace, patterns),
                "note": "検証環境のみ" if url_name == "management:analysis_history"
                and settings.AI_DATA_MODE != "synthetic" else "",
            })
        groups.append({
            "id": f"side-group-{index}",
            "label": label,
            "icon": icon,
            "items": items,
            # デザインに合わせ、中項目は開いて表示する（現在地は side-link--current で示す）。
            "open": True,
        })
    if is_management and any(item["current"] for item in groups[-1]["items"]):
        # AI勤怠分析の画面では、現在地が画面内に入るよう、ほかの中項目を閉じておく。
        for group in groups[:-1]:
            group["open"] = False
    return {
        "title": "管理者メニュー" if is_management else "社員メニュー",
        "icon": "fa-solid fa-users" if is_management else "fa-solid fa-user",
        "groups": groups,
    }
