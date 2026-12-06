"""実ブラウザーによる画面検証（要件定義書 10・21章、T07・T19 の自動化できる部分）。

Chromium・WebKit（Safari と同じエンジン）・Firefox と、iPhone・Android の端末エミュレーションで実行できる。

確認する内容
- 主要画面を幅 320・375・768・1280px で表示し、ページ全体に横スクロールが出ないこと
- 社員画面・管理者画面のヘッダー右上に「ログアウト」が見えていること
- axe-core による WCAG 2.0/2.1/2.2 A・AA の自動検査で違反がないこと
- キーボード：スキップリンク、通知パネル（開く→見出しへフォーカス→Esc→起点へ戻る）、
  スマートフォン幅のメニュー（Esc で閉じて起点へ戻る）、キーボードでのログアウト
- 読み上げ名（アクセシビリティツリー）：スクリーンリーダーに渡る名前・状態
  （通知ボタン「通知 未読 n 件」と開閉状態、メニュー、ログアウト、打刻ボタン、見出し・ランドマーク）
- ログイン画面の「ログイン情報を保存する」：保存した社員番号とパスワードの入力、上書き、削除、
  別のブラウザーに表示しないこと、認証失敗・通信不可で保存しないこと、自動ログインしないこと、
  JavaScript から読める保存領域に認証情報がないこと、JavaScript が無効でも使えること

これは自動検査であり、実機の Safari やスクリーンリーダー（NVDA・VoiceOver）で聞いて確かめる確認や
目視確認の代わりにはならない。

準備（プロジェクトの仮想環境とは別の環境に入れる。requirements には追加しない）
    py -m venv %USERPROFILE%\\attendance-browser-check
    %USERPROFILE%\\attendance-browser-check\\Scripts\\python -m pip install playwright axe-playwright-python
    %USERPROFILE%\\attendance-browser-check\\Scripts\\python -m playwright install chromium webkit firefox

実行（開発サーバーを起動しておく。本番環境に対して実行しないこと）
    $env:CHECK_BASE_URL = "http://127.0.0.1:8000"
    $env:CHECK_EMPLOYEE_NUMBER = "一般社員の社員番号"
    $env:CHECK_ADMIN_NUMBER = "業務管理者の社員番号"
    $env:CHECK_PASSWORD = "両アカウントのパスワード（検証用アカウントを使う）"
    $env:CHECK_TARGET_EMPLOYEE_ID = "一般社員の社員 ID（数字。A08・A11 の確認に使う。未設定なら両画面を省く）"
    %USERPROFILE%\\attendance-browser-check\\Scripts\\python -X utf8 scripts/browser_check.py

ブラウザー・端末の切替（既定は Chromium・PC の4幅）
    $env:CHECK_BROWSER = "webkit"        # chromium / webkit / firefox
    $env:CHECK_DEVICE = "iPhone 13"      # Playwright の端末名（例 "iPhone SE"・"Pixel 7"）。指定時はその画面幅だけで検査
    $env:CHECK_CHANNEL = "chrome"        # chromium で導入済みの Chrome・Edge（"msedge"）を使う場合

結果は scripts/browser_check_output/<ブラウザー名または端末名>/（Git 管理外にすること）に
results.json とスクリーンショットとして保存し、問題があれば終了コード 1 で終わる。
"""

import json
import os
import re
import sys
from datetime import date
from pathlib import Path

from axe_playwright_python.sync_playwright import Axe
from playwright.sync_api import sync_playwright

BASE_URL = os.environ.get("CHECK_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
EMPLOYEE_NUMBER = os.environ.get("CHECK_EMPLOYEE_NUMBER", "")
ADMIN_NUMBER = os.environ.get("CHECK_ADMIN_NUMBER", "")
PASSWORD = os.environ.get("CHECK_PASSWORD", "")
BROWSER = os.environ.get("CHECK_BROWSER", "chromium").strip().lower()
CHANNEL = os.environ.get("CHECK_CHANNEL", "").strip()
DEVICE = os.environ.get("CHECK_DEVICE", "").strip()
RUN_LABEL = (DEVICE or BROWSER).replace(" ", "_")
OUTPUT_DIR = Path(os.environ.get(
    "CHECK_OUTPUT_DIR", Path(__file__).resolve().parent / "browser_check_output",
)) / RUN_LABEL

WIDTHS = [320, 375, 768, 1280]
# axe の検査は代表の2幅（スマートフォン・PC）で行う
AXE_WIDTHS = {320, 1280}
AXE_TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"]
TODAY = date.today()
MONTH = TODAY.strftime("%Y-%m")

EMPLOYEE_PAGES = {
    "E01_home": "/employee/",
    "E02_monthly": f"/employee/monthly/?month={MONTH}",
    "E03_daily": f"/employee/daily/{TODAY.year}/{TODAY.month}/{TODAY.day}/",
    "C02_overview": "/accounts/overview/",
    "C02_guide": "/accounts/guide/",
    "C03_notifications": "/notifications/",
    "password_change": "/accounts/password/change/",
    "E04_analysis": "/employee/analysis/",
}
ADMIN_PAGES = {
    "A01_attendance": f"/management/attendance/?month={MONTH}",
    "A02_corrections": "/management/corrections/",
    "A03_employees": "/management/employees/",
    "A03_create": "/management/employees/new/",
    "A04_select": "/management/months/",
    "A05_audit": "/management/audit/",
    "A06_roles": "/management/roles/",
    "A07_departments": "/management/departments/new/",
    "C02_admin_account": "/management/account/",
    "C02_admin_guide": "/management/account/guide/",
    "bulk_export": "/management/exports/",
    "A09_devices": "/management/devices/",
    "A09_register": "/management/devices/new/",
    "A10_analysis": "/management/analysis/",
    "A12_ai_history": "/management/analysis/history/",
    "A13_ai_settings": "/management/analysis/settings/",
}
# 社員を指定して開く画面（v2.0.0）。CHECK_TARGET_EMPLOYEE_ID の社員で確認する。
TARGET_EMPLOYEE_ID = os.environ.get("CHECK_TARGET_EMPLOYEE_ID", "").strip()
if TARGET_EMPLOYEE_ID.isdigit():
    ADMIN_PAGES.update({
        "A08_qr_card": f"/management/employees/{TARGET_EMPLOYEE_ID}/qr-card/",
        "A11_analysis": f"/management/analysis/employees/{TARGET_EMPLOYEE_ID}/",
        "A11_references": f"/management/analysis/employees/{TARGET_EMPLOYEE_ID}/references/",
    })
# ログイン前の画面（C04 はカメラを使えない状態の表示を確認する。読み取りは実機で確認する）
ANONYMOUS_PAGES = {
    "C01_login": "/accounts/login/",
    "C04_qr_scan": "/qr/",
}
# ヘッダー右上のログアウトを確認する画面（ログイン後の画面）
LOGGED_IN_PREFIXES = ("/employee", "/management", "/notifications", "/accounts/overview", "/accounts/guide")


def main():
    if not (EMPLOYEE_NUMBER and ADMIN_NUMBER and PASSWORD):
        sys.exit("CHECK_EMPLOYEE_NUMBER・CHECK_ADMIN_NUMBER・CHECK_PASSWORD を設定してください。")
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    results = {"run": RUN_LABEL, "overflow": [], "logout_hidden": [], "axe": {}, "keyboard": [],
               "accessible_names": [], "login_remember": [], "errors": []}
    axe = Axe()

    with sync_playwright() as playwright:
        if BROWSER not in {"chromium", "webkit", "firefox"}:
            sys.exit("CHECK_BROWSER は chromium・webkit・firefox のいずれかを指定してください。")
        browser = getattr(playwright, BROWSER).launch(**({"channel": CHANNEL} if CHANNEL else {}))
        context_options = {"locale": "ja-JP", "timezone_id": "Asia/Tokyo"}
        if DEVICE:
            if DEVICE not in playwright.devices:
                sys.exit(f"CHECK_DEVICE「{DEVICE}」は Playwright の端末一覧にありません。")
            device = dict(playwright.devices[DEVICE])
            device.pop("default_browser_type", None)
            context_options = {**device, **context_options}
        page = browser.new_context(**context_options).new_page()
        page.on("pageerror", lambda exc: results["errors"].append(f"JavaScript エラー: {exc}"))
        # 端末エミュレーションではその端末の画面幅だけで検査する。
        widths = [page.viewport_size["width"]] if DEVICE else WIDTHS

        for name, path in ANONYMOUS_PAGES.items():
            for width in widths:
                check_page(page, axe, results, "anonymous", name, path, width)

        check_login_remember(browser, context_options, results)

        login(page, EMPLOYEE_NUMBER)
        for name, path in EMPLOYEE_PAGES.items():
            for width in widths:
                check_page(page, axe, results, "employee", name, path, width)
        check_accessible_names(page, results, "employee")
        if not DEVICE:
            # タッチ端末ではキーボードを主な操作としないため、PC 表示でだけ確認する。
            check_keyboard(page, results)

        login(page, ADMIN_NUMBER)
        for name, path in ADMIN_PAGES.items():
            for width in widths:
                check_page(page, axe, results, "admin", name, path, width)
        check_accessible_names(page, results, "admin")
        browser.close()

    (OUTPUT_DIR / "results.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8",
    )
    problems = results["overflow"] + results["logout_hidden"] + list(results["axe"]) + results["errors"]
    problems += [item for item in results["accessible_names"] + results["login_remember"] if item.startswith("NG")]
    print(json.dumps(results, ensure_ascii=False, indent=1))
    print("問題なし" if not problems else f"問題 {len(problems)} 件（{OUTPUT_DIR / 'results.json'}）")
    sys.exit(1 if problems else 0)


def login(page, employee_number):
    page.goto(BASE_URL + "/accounts/login/")
    page.fill("#id_username", employee_number)
    page.fill("#id_password", PASSWORD)
    page.click("button.auth-submit")
    page.wait_for_url(lambda url: "/accounts/login/" not in url, timeout=10000)


def check_page(page, axe, results, role, name, path, width):
    if not DEVICE:
        page.set_viewport_size({"width": width, "height": 900})
    response = page.goto(BASE_URL + path)
    if response is None or response.status != 200:
        results["errors"].append(f"{role}:{name} {path} の応答 {response.status if response else '-'}")
        return

    overflow = page.evaluate(
        "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    if overflow > 1:
        results["overflow"].append(f"{role}:{name} 幅{width}px で横に {overflow}px はみ出し")

    if path.startswith(LOGGED_IN_PREFIXES):
        logout = page.locator(".topbar-logout__button")
        box = logout.bounding_box() if logout.count() else None
        if not box or not logout.is_visible() or box["x"] + box["width"] > width + 1 or box["y"] > 80:
            results["logout_hidden"].append(f"{role}:{name} 幅{width}px でログアウトが右上に見えない")

    if DEVICE or width in AXE_WIDTHS:
        page.screenshot(path=str(OUTPUT_DIR / f"{role}_{name}_{width}.png"))
        report = axe.run(page, options={"runOnly": {"type": "tag", "values": AXE_TAGS}})
        for violation in report.response["violations"]:
            key = f"{violation['id']}（{violation['impact']}）"
            entry = results["axe"].setdefault(key, {"説明": violation["help"], "画面": [], "例": []})
            entry["画面"].append(f"{role}:{name}@{width}")
            if len(entry["例"]) < 3:
                entry["例"].append(violation["nodes"][0]["target"])


def check_keyboard(page, results):
    page.set_viewport_size({"width": 1280, "height": 900})
    page.goto(BASE_URL + "/employee/")
    page.keyboard.press("Tab")
    first = page.evaluate("() => document.activeElement.classList.contains('skip-link')")
    results["keyboard"].append(f"最初の Tab がスキップリンク: {first}")
    if not first and BROWSER == "webkit":
        # WebKit（Safari）は既定で Tab がリンクに移動しない（Safari の「Tab キーで各項目を強調表示」
        # または Option＋Tab で移動する）。エンジンの既定動作のため、実機の Safari で設定を有効にして確認する。
        results["keyboard"].append("WebKit：既定では Tab がリンクを飛ばす（実機 Safari で設定を有効にして確認）")
    elif not first:
        results["errors"].append("最初の Tab でスキップリンクにフォーカスしない")

    page.focus("#notification-panel-open")
    page.keyboard.press("Enter")
    page.wait_for_selector("#notification-panel:not([hidden])", timeout=5000)
    page.wait_for_timeout(300)
    opened = page.evaluate("() => document.activeElement.id")
    page.keyboard.press("Escape")
    page.wait_for_timeout(300)
    closed = page.evaluate("() => document.activeElement.id")
    results["keyboard"].append(f"通知パネル：開いた直後={opened}／Esc 後={closed}")
    if opened != "notification-panel-title" or closed != "notification-panel-open":
        results["errors"].append("通知パネルのフォーカス移動が 14章の条件と異なる")

    page.set_viewport_size({"width": 320, "height": 800})
    page.goto(BASE_URL + "/employee/")
    page.focus(".app-menu-toggle")
    page.keyboard.press("Enter")
    page.wait_for_timeout(300)
    page.keyboard.press("Escape")
    page.wait_for_timeout(300)
    state = page.evaluate(
        "() => [document.activeElement.classList.contains('app-menu-toggle'),"
        " document.querySelector('.app-menu-toggle').getAttribute('aria-expanded')]"
    )
    results["keyboard"].append(f"メニュー（320px）：Esc 後に起点へ戻る={state[0]}／aria-expanded={state[1]}")
    if state != [True, "false"]:
        results["errors"].append("メニューが Esc で閉じない、または起点にフォーカスが戻らない（21章）")

    page.focus(".topbar-logout__button")
    page.keyboard.press("Enter")
    page.wait_for_url("**/accounts/login/**", timeout=10000)
    results["keyboard"].append("キーボードでログアウトできる: True")


UNREGISTERED_NUMBER = "0"  # 存在しない社員番号（失敗の確認用。実在の社員の失敗回数を増やさない）


def check_login_remember(browser, context_options, results):
    """「ログイン情報を保存する」（accounts/saved_login.py）の動作を確認する（11・15章）。"""

    def expect(ok, label):
        results["login_remember"].append(f"{'OK' if ok else 'NG'} {label}")

    login_url = BASE_URL + "/accounts/login/"
    checkbox = "#id_remember_login"
    context = browser.new_context(**context_options)
    page = context.new_page()

    def values():
        return (page.input_value("#id_username"), page.input_value("#id_password"), page.is_checked(checkbox))

    def submit(number, password, remember):
        page.fill("#id_username", number)
        page.fill("#id_password", password)
        page.set_checked(checkbox, remember)
        page.click("button.auth-submit")

    def logout():
        page.click(".topbar-logout__button")
        page.wait_for_url("**/accounts/login/**", timeout=10000)

    def saved_cookies():
        return [cookie for cookie in context.cookies() if cookie["name"] == "saved_login"]

    page.goto(login_url)
    expect(values() == ("", "", False) and not saved_cookies(), "初回の表示では何も入力されず、チェックがオフ")

    submit(UNREGISTERED_NUMBER, "wrong-password", True)
    page.wait_for_selector("#login-form-errors:not([hidden])")
    expect("/accounts/login/" in page.url and not saved_cookies() and page.input_value("#id_password") == "",
           "認証に失敗したときは保存せず、パスワードを再表示しない")

    # 通信できない場合は、認証の失敗とは別の案内を出す（保存もしない）。
    page.route("**/accounts/login/", lambda route: route.abort() if route.request.method == "POST" else route.fallback())
    submit(EMPLOYEE_NUMBER, PASSWORD, True)
    page.wait_for_function(
        "() => document.querySelector('[data-login-error-list]').textContent.includes('通信できませんでした')"
    )
    expect(not saved_cookies(), "通信できないときは通信の案内を表示し、保存しない")
    page.unroute("**/accounts/login/")

    submit(EMPLOYEE_NUMBER, PASSWORD, True)
    page.wait_for_url(lambda url: "/accounts/login/" not in url, timeout=10000)
    storages = page.evaluate("() => JSON.stringify([Object.entries(localStorage), Object.entries(sessionStorage)])")
    script_cookies = page.evaluate("() => document.cookie")
    expect(PASSWORD not in storages + script_cookies and EMPLOYEE_NUMBER not in storages
           and "saved_login" not in script_cookies,
           "JavaScript から読める保存領域に、認証情報と識別用の Cookie がない")

    logout()
    page.wait_for_timeout(500)
    expect(values() == (EMPLOYEE_NUMBER, PASSWORD, True), "ログアウト後は、社員番号・パスワード・チェックが入力されている")
    expect("/accounts/login/" in page.url, "入力されていても自動ログインしない")
    expect([cookie["httpOnly"] for cookie in saved_cookies()] == [True], "識別用の Cookie は HttpOnly で1件だけ")

    # 入力された内容のまま、ボタンを押すだけでログインできる。
    page.click("button.auth-submit")
    page.wait_for_url(lambda url: "/accounts/login/" not in url, timeout=10000)
    logout()
    expect(values() == (EMPLOYEE_NUMBER, PASSWORD, True), "入力された内容でログインでき、保存は残る")

    # 別の社員の内容を保存すると上書きする。
    submit(ADMIN_NUMBER, PASSWORD, True)
    page.wait_for_url(lambda url: "/accounts/login/" not in url, timeout=10000)
    logout()
    expect(values() == (ADMIN_NUMBER, PASSWORD, True) and len(saved_cookies()) == 1,
           "別の社員の内容を保存すると上書きする")

    # 別のブラウザー（Cookie がない）には表示しない。
    other = browser.new_context(**context_options)
    other_page = other.new_page()
    other_page.goto(login_url)
    expect(other_page.input_value("#id_username") == "" and other_page.input_value("#id_password") == "",
           "保存していないブラウザーには入力されない")
    other.close()

    page.set_checked(checkbox, False)
    page.click("button.auth-submit")
    page.wait_for_url(lambda url: "/accounts/login/" not in url, timeout=10000)
    logout()
    expect(values() == ("", "", False) and not saved_cookies(), "チェックを外してログインすると削除する")
    context.close()

    # JavaScript が無効でも、保存と入力ができる。
    context = browser.new_context(**context_options, java_script_enabled=False)
    page = context.new_page()
    page.goto(login_url)
    submit(EMPLOYEE_NUMBER, PASSWORD, True)
    page.wait_for_url(lambda url: "/accounts/login/" not in url, timeout=10000)
    logout()
    expect(values() == (EMPLOYEE_NUMBER, PASSWORD, True), "JavaScript が無効でも保存と入力ができる")
    context.close()

def check_accessible_names(page, results, role):
    """スクリーンリーダーに渡る名前・状態を、アクセシビリティツリー（role と accessible name）で確認する。"""

    def expect(ok, label):
        results["accessible_names"].append(f"{'OK' if ok else 'NG'} {role}: {label}")

    if not DEVICE:
        page.set_viewport_size({"width": 1280, "height": 900})
    page.goto(BASE_URL + ("/employee/" if role == "employee" else "/management/attendance/"))

    bell = page.get_by_role("button", name="通知")
    expect(bell.count() == 1, "通知ボタンの読み上げ名が「通知」で始まる")
    expect(page.get_by_role("button", name=re.compile(r"^通知\s*未読\s*\d+\s*件")).count() == 1,
           "通知ボタンの読み上げ名に未読件数を含む（通知 未読 n 件）")
    expect(bell.count() == 1 and bell.first.get_attribute("aria-expanded") == "false",
           "通知ボタンが閉じた状態（aria-expanded=false）を伝える")
    expect(page.get_by_role("button", name="ログアウト", exact=True).count() == 1, "「ログアウト」ボタンの読み上げ名")
    expect(page.get_by_role("main").count() == 1, "main ランドマークが1つある")
    expect(page.get_by_role("heading", level=1).count() == 1, "h1 見出しが1つある")
    expect(page.get_by_role("link", name="本文へ移動").count() == 1, "スキップリンク「本文へ移動」")

    if role == "employee":
        group = page.get_by_role("group", name="打刻操作")
        expect(group.count() == 1, "打刻ボタンが「打刻操作」グループにまとまっている")
        texts = [text.strip() for text in group.get_by_role("button").all_inner_texts()] if group.count() else []
        labels = ("出勤", "退勤", "休憩開始", "休憩終了")
        expect(bool(texts) and all(any(label in text for label in labels) for text in texts),
               f"打刻ボタンの読み上げ名に操作名を含む（{'、'.join(texts)}）")
    else:
        expect(page.get_by_role("search", name="勤怠一覧の検索").count() == 1, "A01 の検索フォームに名前がある")
        if page.viewport_size["width"] <= 768:
            # 10章：スマートフォン（幅 768px 以下）では社員単位のカード（項目名付きの定義リスト）に切り替える。
            cards = page.locator(".mobile-cards .record-card")
            expect(cards.count() >= 1 and cards.first.is_visible()
                   and cards.first.locator("dt").count() >= 1,
                   "A01 の一覧がスマートフォンでは項目名付きのカードで読み上げられる")
        else:
            expect(page.get_by_role("table").count() >= 1, "A01 の一覧が表として読み上げられる")

    # 狭い画面のメニュー：開閉状態を読み上げ可能にする（21章）。
    if not DEVICE:
        page.set_viewport_size({"width": 320, "height": 800})
        page.goto(page.url)
    menu = page.get_by_role("button", name="メニュー")
    if menu.count() and menu.first.is_visible():
        menu.first.click()
        page.wait_for_timeout(300)
        expect(menu.first.get_attribute("aria-expanded") == "true", "メニューを開くと aria-expanded=true になる")
        page.keyboard.press("Escape")
        page.wait_for_timeout(300)
        expect(menu.first.get_attribute("aria-expanded") == "false", "Esc で閉じると aria-expanded=false に戻る")
    else:
        expect(False, "狭い画面で「メニュー」ボタンが見える")
    if not DEVICE:
        page.set_viewport_size({"width": 1280, "height": 900})


if __name__ == "__main__":
    main()
