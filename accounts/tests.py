

# 認証・アカウント

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse


@override_settings(AXES_ENABLED=False)
class AuthenticationFlowTests(TestCase):

    def setUp(self):
        Employee = get_user_model()

        self.password = "TestPassword_2026!"

        self.employee = Employee.objects.create_user(
            employee_number="90001",
            password=self.password,
            first_name="社員",
            last_name="テスト",
        )

        self.manager = Employee.objects.create_user(
            employee_number="90002",
            password=self.password,
            first_name="管理者",
            last_name="テスト",
            is_business_admin=True,
        )

    def test_successful_login(self):
        response = self.client.post(
            reverse("accounts:login"),
            {
                "username": "90001",
                "password": self.password,
            },
        )

        self.assertRedirects(
            response,
            reverse("attendance:home"),
        )

    def test_login_employee_number_accepts_half_width_digits_only(self):
        # 画面：数字キーボードを出し、数字以外は login.js が取り除く
        page = self.client.get(reverse("accounts:login")).content.decode()
        self.assertIn('inputmode="numeric"', page)
        self.assertIn('pattern="[0-9]*"', page)
        self.assertIn("data-digits-only", page)
        # サーバー：半角数字以外（英字・全角数字・空白入り）はログインさせない
        for value in ("abc01", "９０００１", "900 01"):
            with self.subTest(value=value):
                response = self.client.post(
                    reverse("accounts:login"),
                    {"username": value, "password": self.password},
                    HTTP_ACCEPT="application/json", HTTP_X_LOGIN_MODE="fetch",
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["errors"], ["社員番号：半角数字で入力してください。"])
                self.assertNotIn("_auth_user_id", self.client.session)

    def test_anonymous_cannot_access_home(self):
        response = self.client.get(
            reverse("attendance:home")
        )

        self.assertEqual(response.status_code, 302)
        self.assertIn(
            reverse("accounts:login"),
            response.url,
        )

    def test_employee_cannot_access_management(self):
        self.client.force_login(self.employee)

        response = self.client.get(
            reverse("management:home")
        )

        self.assertEqual(response.status_code, 403)

    def test_manager_can_access_management(self):
        self.client.force_login(self.manager)

        response = self.client.get(
            reverse("management:home")
        )

        self.assertRedirects(response, reverse("management:attendance_list"))

    def test_first_login_requires_password_change(self):
        self.employee.must_change_password = True
        self.employee.save(
            update_fields=["must_change_password"]
        )

        response = self.client.post(
            reverse("accounts:login"),
            {
                "username": "90001",
                "password": self.password,
            },
        )

        self.assertRedirects(
            response,
            reverse("accounts:password_change"),
        )

        response = self.client.get(
            reverse("attendance:home")
        )

        self.assertRedirects(
            response,
            reverse("accounts:password_change"),
        )

        response = self.client.post(
            reverse("accounts:password_change"),
            {
                "old_password": self.password,
                "new_password1": "Another_2026!x",
                "new_password2": "Another_2026!x",
            },
        )

        self.assertRedirects(
            response,
            reverse("attendance:home"),
        )

        self.employee.refresh_from_db()

        self.assertFalse(
            self.employee.must_change_password
        )

        self.assertTrue(
            self.employee.check_password(
                "Another_2026!x"
            )
        )

    def test_inactive_user_cannot_login(self):
        self.employee.is_active = False
        self.employee.save(
            update_fields=["is_active"]
        )

        response = self.client.post(
            reverse("accounts:login"),
            {
                "username": "90001",
                "password": self.password,
            },
        )

        self.assertEqual(response.status_code, 200)

        self.assertFalse(
            "_auth_user_id" in self.client.session
        )

    def test_logout_requires_post(self):
        self.client.force_login(self.employee)

        response = self.client.get(
            reverse("accounts:logout")
        )

        self.assertEqual(response.status_code, 405)

    def test_logout_success(self):
        self.client.force_login(self.employee)

        response = self.client.post(
            reverse("accounts:logout")
        )

        self.assertRedirects(
            response,
            reverse("accounts:login"),
        )

    def _issue_initial_password(self, hours_left):
        from datetime import timedelta
        from django.utils import timezone

        self.employee.must_change_password = True
        self.employee.initial_password_issued_at = timezone.now() - timedelta(hours=72 - hours_left)
        self.employee.initial_password_expires_at = timezone.now() + timedelta(hours=hours_left)
        self.employee.save()

    def test_initial_password_within_72_hours_only_allows_password_change(self):
        """T10・15章: 初回変更前は業務画面とAPIを利用できず、変更画面へ案内する。"""
        self._issue_initial_password(hours_left=1)
        response = self.client.post(reverse("accounts:login"), {"username": "90001", "password": self.password})
        self.assertRedirects(response, reverse("accounts:password_change"), fetch_redirect_response=False)
        self.assertRedirects(
            self.client.get(reverse("attendance:home")),
            reverse("accounts:password_change"), fetch_redirect_response=False,
        )
        self.assertEqual(
            self.client.get(reverse("notifications:panel"), HTTP_ACCEPT="application/json").status_code, 302,
        )
        self.assertEqual(self.client.post(reverse("attendance:clock_action")).status_code, 403)

    def test_expired_initial_password_cannot_log_in(self):
        """T10: 発行から72時間に達した初期パスワードではログインできない。"""
        self._issue_initial_password(hours_left=-1)
        response = self.client.post(reverse("accounts:login"), {"username": "90001", "password": self.password})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "初期パスワードの有効期限が切れています。")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_session_is_ended_when_initial_password_expires_before_change(self):
        """T10: 期限到達後は表示・保存のどちらでもログアウトし、変更を保存しない。"""
        from datetime import timedelta
        from django.utils import timezone

        self._issue_initial_password(hours_left=1)
        self.client.force_login(self.employee)
        type(self.employee).objects.filter(pk=self.employee.pk).update(
            initial_password_expires_at=timezone.now() - timedelta(seconds=1),
        )
        response = self.client.post(
            reverse("accounts:password_change"),
            {"old_password": self.password, "new_password1": "NewPass_2026!x", "new_password2": "NewPass_2026!x"},
        )
        self.assertRedirects(response, reverse("accounts:login"), fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.employee.refresh_from_db()
        self.assertTrue(self.employee.check_password(self.password))
        self.assertTrue(self.employee.must_change_password)

    def test_reactivation_does_not_revive_session_from_before_deactivation(self):
        """T01: 停止前のセッションは再有効化後も利用できない。"""
        from django.test import Client

        other_client = Client()
        other_client.force_login(self.manager)
        self.client.force_login(self.employee)
        self.assertEqual(self.client.get(reverse("attendance:home")).status_code, 200)

        self.employee.is_active = False
        self.employee.save()
        self.employee.is_active = True
        self.employee.save()

        response = self.client.get(reverse("attendance:home"))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith(reverse("accounts:login")))
        # 他の社員のセッションには影響しない。
        self.assertEqual(other_client.get(reverse("attendance:home")).status_code, 200)

        # 再有効化後に改めてログインすれば利用できる。
        self.client.force_login(self.employee)
        self.assertEqual(self.client.get(reverse("attendance:home")).status_code, 200)


class LoginRateLimitTests(TestCase):
    """ログイン試行回数制限を確認する。"""

    def setUp(self):
        Employee = get_user_model()

        Employee.objects.create_user(
            employee_number="90003",
            password="RateLimitTest_2026!",
        )

    def test_lockout_after_five_failures(self):
        login_url = reverse("accounts:login")

        for _ in range(5):
            self.client.post(
                login_url,
                {
                    "username": "90003",
                    "password": "IncorrectPassword",
                },
            )

        response = self.client.post(
            login_url,
            {
                "username": "90003",
                "password": "RateLimitTest_2026!",
            },
        )

        self.assertEqual(
            response.status_code,
            429,
        )
        # U07：日本語の共通案内を表示し、社員番号は表示しない。
        self.assertContains(response, "ログインを一時的に制限しています", status_code=429)
        self.assertContains(response, 'lang="ja"', status_code=429)
        self.assertNotContains(response, "90003", status_code=429)


# 初期パスワード・再発行
from django.test import TestCase


class Phase8AccountTests(TestCase):
    """アカウント情報・使い方ガイドのテスト。"""

    def setUp(self):
        Employee = get_user_model()

        self.employee = Employee.objects.create_user(
            employee_number="83001",
            password="Phase8Employee_2026!",
            first_name="花子",
            last_name="山田",
        )

        self.other = Employee.objects.create_user(
            employee_number="83002",
            password="Phase8Other_2026!",
            first_name="太郎",
            last_name="佐藤",
        )

        self.manager = Employee.objects.create_user(
            employee_number="83003",
            password="Phase8Manager_2026!",
            first_name="一郎",
            last_name="田中",
            is_business_admin=True,
        )

    def test_employee_overview_opens(self):
        """社員のアカウント画面を表示できる。"""

        self.client.force_login(self.employee)

        response = self.client.get(reverse("accounts:overview"))

        self.assertEqual(
            response.status_code,
            200,
        )

        self.assertContains(
            response,
            "アカウントと使い方",
        )

    def test_employee_information_is_displayed(self):
        """本人の社員情報を表示する。"""

        self.client.force_login(self.employee)

        response = self.client.get(reverse("accounts:overview"))

        self.assertContains(
            response,
            self.employee.employee_number,
        )

        self.assertContains(
            response,
            "山田",
        )

        self.assertContains(
            response,
            "花子",
        )

    def test_other_employee_is_not_displayed(self):
        """別の社員の情報を表示しない。"""

        self.client.force_login(self.employee)

        response = self.client.get(reverse("accounts:overview"))

        self.assertNotContains(
            response,
            self.other.employee_number,
        )

        self.assertNotContains(
            response,
            "佐藤",
        )

    def test_regular_employee_role(self):
        """一般社員は一般社員として表示される。"""

        self.client.force_login(self.employee)

        response = self.client.get(reverse("accounts:overview"))

        self.assertContains(
            response,
            "一般社員",
        )

        self.assertNotContains(
            response,
            "管理者権限あり",
        )

    def test_business_admin_role(self):
        """業務管理者の権限を正しく表示する。"""

        self.assertTrue(self.manager.is_business_admin)

        # 業務管理者とDjango管理サイト権限は別
        self.assertFalse(self.manager.is_staff)

        self.client.force_login(self.manager)

        response = self.client.get(reverse("accounts:overview"))

        self.assertEqual(
            response.status_code,
            200,
        )

        self.assertContains(
            response,
            "管理者権限あり",
        )

    def test_password_change_link(self):
        """既存のパスワード変更画面へ移動できる。"""

        self.client.force_login(self.employee)

        response = self.client.get(reverse("accounts:overview"))

        self.assertContains(
            response,
            reverse("accounts:password_change"),
        )

    def test_guide_page_opens(self):
        """使い方ガイドを表示できる。"""

        self.client.force_login(self.employee)

        response = self.client.get(reverse("accounts:guide"))

        self.assertEqual(
            response.status_code,
            200,
        )

        self.assertContains(
            response,
            "使い方ガイド",
        )

    def test_guide_explains_existing_features(self):
        """Phase 5〜7の主要機能を説明している。"""

        self.client.force_login(self.employee)

        response = self.client.get(reverse("accounts:guide"))

        for text in (
            "休憩開始",
            "休憩終了",
            "自分の勤怠",
            "記録なし",
            "修正申請",
            "取下げ",
            "500文字以内",
        ):
            with self.subTest(text=text):
                self.assertContains(
                    response,
                    text,
                )

    def test_sidebar_has_account_link(self):
        """共通メニューにアカウントへのリンクがある。"""

        self.client.force_login(self.employee)

        response = self.client.get(reverse("attendance:home"))

        self.assertContains(
            response,
            reverse("accounts:overview"),
        )

    def test_anonymous_access_is_blocked(self):
        """未ログインではアカウント情報を見られない。"""

        response = self.client.get(reverse("accounts:overview"))

        self.assertEqual(
            response.status_code,
            302,
        )

        response = self.client.get(reverse("accounts:guide"))

        self.assertEqual(
            response.status_code,
            302,
        )

    def test_pages_are_read_only(self):
        """POSTでアカウント情報を変更できない。"""

        self.client.force_login(self.employee)

        response = self.client.post(
            reverse("accounts:overview"),
            {
                "employee_number": "99999",
                "is_business_admin": "true",
            },
        )

        self.assertEqual(
            response.status_code,
            405,
        )

        response = self.client.post(
            reverse("accounts:guide"),
            {},
        )

        self.assertEqual(
            response.status_code,
            405,
        )

        self.employee.refresh_from_db()

        self.assertEqual(
            self.employee.employee_number,
            "83001",
        )

        self.assertFalse(self.employee.is_business_admin)

    def test_password_hash_is_not_rendered(self):
        """パスワードのハッシュをHTMLへ表示しない。"""

        self.client.force_login(self.employee)

        response = self.client.get(reverse("accounts:overview"))

        self.assertNotContains(
            response,
            self.employee.password,
        )


# ==================================================
# v1.5.7：パスワード 8〜16 文字・ヘッダー右上のログアウト・ログイン情報の保存
# ==================================================


@override_settings(AXES_ENABLED=False)
class PasswordLengthAndLoginOptionTests(TestCase):
    """T10・11・15章の追加要件。"""

    def setUp(self):
        Employee = get_user_model()
        # 既存パスワードは長さの条件外（18文字）。ログイン時は長さだけで拒否しない。
        self.password = "TestPassword_2026!"
        self.employee = Employee.objects.create_user(
            employee_number="91001", password=self.password,
            first_name="社員", last_name="長さ",
        )
        self.manager = Employee.objects.create_user(
            employee_number="91002", password=self.password,
            first_name="管理者", last_name="長さ", is_business_admin=True,
        )

    def change_password(self, new_password):
        self.client.force_login(self.employee)
        return self.client.post(reverse("accounts:password_change"), {
            "old_password": self.password,
            "new_password1": new_password,
            "new_password2": new_password,
        })

    def test_new_password_allows_8_12_16_characters(self):
        for new_password in ("Ab3$xY7!", "Ab3$xY7!Qw9#", "Ab3$xY7!Qw9#Er5%"):
            with self.subTest(length=len(new_password)):
                self.employee.set_password(self.password)
                self.employee.save()
                response = self.change_password(new_password)
                self.assertRedirects(response, reverse("attendance:home"), fetch_redirect_response=False)
                self.employee.refresh_from_db()
                self.assertTrue(self.employee.check_password(new_password))

    def test_new_password_rejects_7_and_17_characters_without_truncation(self):
        for new_password in ("Ab3$xY7", "Ab3$xY7!Qw9#Er5%T"):
            with self.subTest(length=len(new_password)):
                response = self.change_password(new_password)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "8〜16文字の範囲で入力してください")
                # 入力エラー時もパスワードを再表示しない。
                self.assertNotContains(response, new_password)
                self.employee.refresh_from_db()
                self.assertTrue(self.employee.check_password(self.password))
                self.assertFalse(self.employee.check_password(new_password[:16]))

    def test_password_change_shows_range_before_input(self):
        self.client.force_login(self.employee)
        response = self.client.get(reverse("accounts:password_change"))
        self.assertContains(response, "8〜16文字（両端を含む）")
        # 範囲の説明と、詳しい条件（help_text）の両方を読み上げの説明として関連付ける。
        self.assertRegex(
            response.content.decode(),
            r'aria-describedby="id_new_password1-range id_new_password1_helptext"',
        )
        self.assertContains(response, 'id="id_new_password1-range"')
        self.assertContains(response, 'id="id_new_password1_helptext"')

    def test_initial_password_is_16_characters(self):
        from management.initial_passwords import generate_initial_password

        for _ in range(20):
            self.assertEqual(len(generate_initial_password()), 16)

    def test_header_has_logout_for_employee_and_admin_screens(self):
        """04・05・21章：両画面のヘッダー右上に文字付きの「ログアウト」をPOSTで置く。"""
        self.client.force_login(self.manager)
        logout_url = reverse("accounts:logout")
        for url in (reverse("attendance:home"), reverse("management:home")):
            with self.subTest(url=url):
                response = self.client.get(url, follow=True)
                self.assertEqual(response.status_code, 200)
                html = response.content.decode()
                header = html[html.index('<header class="app-topbar"'):html.index("</header>")]
                self.assertIn(f'action="{logout_url}"', header)
                self.assertIn("ログアウト</span>", header)
                self.assertIn('method="post"', header)

    def test_logout_invalidates_session_and_blocks_protected_pages(self):
        self.client.force_login(self.employee)
        response = self.client.post(reverse("accounts:logout"))
        self.assertRedirects(response, reverse("accounts:login"), fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertEqual(self.client.get(reverse("attendance:home")).status_code, 302)
        panel = self.client.get(reverse("notifications:panel"), HTTP_ACCEPT="application/json")
        self.assertNotEqual(panel.status_code, 200)

    def test_login_has_remember_checkbox_off_by_default(self):
        response = self.client.get(reverse("accounts:login"))
        self.assertContains(response, "ログイン情報を保存する")
        self.assertContains(response, "自分専用の PC でのみ使用")
        html = response.content.decode()
        position = html.index('name="remember_login"')
        tag = html[html.rindex("<input", 0, position):html.index(">", position)]
        self.assertNotIn("checked", tag)
        for name in ("username", "password"):
            self.assertRegex(html, rf'<input[^>]*name="{name}"[^>]*autocomplete="off"')

    def script_login(self, password, remember=True):
        data = {"username": "91001", "password": password}
        if remember:
            data["remember_login"] = "on"
        return self.client.post(
            reverse("accounts:login"), data,
            HTTP_X_LOGIN_MODE="fetch", HTTP_ACCEPT="application/json",
        )

    def test_script_login_success_logs_in_and_returns_destination(self):
        for remember in (True, False):
            with self.subTest(remember=remember):
                self.client.logout()
                response = self.script_login(self.password, remember=remember)
                self.assertEqual(response.json(), {"ok": True, "redirect": reverse("attendance:home")})
                self.assertIn("_auth_user_id", self.client.session)

    def test_script_login_with_initial_password_goes_to_password_change(self):
        from datetime import timedelta
        from django.utils import timezone

        self.employee.must_change_password = True
        self.employee.initial_password_issued_at = timezone.now()
        self.employee.initial_password_expires_at = timezone.now() + timedelta(hours=72)
        self.employee.save()
        response = self.script_login(self.password)
        self.assertEqual(response.json()["redirect"], reverse("accounts:password_change"))
        self.assertIn("_auth_user_id", self.client.session)

    def test_script_login_failure_returns_common_error(self):
        response = self.script_login("WrongPassword1!")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["ok"], False)
        self.assertEqual(response.json()["errors"], ["社員番号またはパスワードを確認してください。"])
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_regular_login_with_remember_flag_logs_in(self):
        """通常送信（JavaScript が使えない場合）でも、通常どおりログインする。"""
        response = self.client.post(reverse("accounts:login"), {
            "username": "91001", "password": self.password, "remember_login": "on",
        })
        self.assertRedirects(response, reverse("attendance:home"), fetch_redirect_response=False)
