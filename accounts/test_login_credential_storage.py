"""「ログイン情報を保存する」（要件定義書 11・15章、U07）。

社員番号とパスワードはアプリで保存する（accounts/saved_login.py）。
ブラウザーでの入力・ログインの操作は scripts/browser_check.py で確認する。
"""

from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import OperationalError
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts import saved_login
from accounts.lockout import lockout_messages
from accounts.models import SavedLogin

PASSWORD = "Remember-Pass-26"
LOCKOUT_LIMIT = 5
COOKIE = saved_login.COOKIE_NAME


class LoginLockoutResponseTests(TestCase):
    """一時制限（ロック）中も、login.js に日本語の案内を返す（U07）。"""

    @classmethod
    def setUpTestData(cls):
        get_user_model().objects.create_user(employee_number="93001", password=PASSWORD)

    def lock_account(self):
        for _ in range(LOCKOUT_LIMIT):
            self.client.post(reverse("accounts:login"), {"username": "93001", "password": "Wrong-Pass-00"})

    def test_script_login_while_locked_returns_lockout_message_as_json(self):
        self.lock_account()

        response = self.client.post(
            reverse("accounts:login"), {"username": "93001", "password": PASSWORD, "remember_login": "on"},
            HTTP_X_LOGIN_MODE="fetch", HTTP_ACCEPT="application/json",
        )

        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json(), {"ok": False, "locked": True, "errors": lockout_messages()})
        # 社員番号を返さず、ログイン情報も保存しない。キャッシュさせない。
        self.assertNotIn("93001", response.content.decode())
        self.assertIn("no-store", response["Cache-Control"])
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertFalse(SavedLogin.objects.exists())
        self.assertNotIn(COOKIE, response.cookies)


class LoginPageGuidanceTests(TestCase):

    def test_inactive_employee_gets_common_error_without_saving(self):
        get_user_model().objects.create_user(employee_number="93002", password=PASSWORD, is_active=False)

        response = self.client.post(
            reverse("accounts:login"), {"username": "93002", "password": PASSWORD, "remember_login": "on"},
            HTTP_X_LOGIN_MODE="fetch", HTTP_ACCEPT="application/json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["errors"], ["社員番号またはパスワードを確認してください。"])
        self.assertFalse(SavedLogin.objects.exists())


@override_settings(AXES_ENABLED=False)
class SavedLoginTests(TestCase):
    """アプリで保存するログイン情報。ブラウザーごとに1件、有効期限は30日。"""

    def setUp(self):
        Employee = get_user_model()
        self.employee = Employee.objects.create_user(employee_number="93201", password=PASSWORD)
        self.other = Employee.objects.create_user(employee_number="93202", password="Other-Pass-26")

    def login(self, client=None, number="93201", password=PASSWORD, remember=True, script=True):
        client = client or self.client
        data = {"username": number, "password": password}
        if remember:
            data["remember_login"] = "on"
        headers = {"HTTP_X_LOGIN_MODE": "fetch"} if script else {}
        return client.post(reverse("accounts:login"), data, **headers)

    def logout(self, client=None):
        (client or self.client).post(reverse("accounts:logout"))

    def page(self, client=None):
        return (client or self.client).get(reverse("accounts:login"))

    def assert_filled(self, response, number, password):
        form = response.context["form"]
        self.assertEqual(form["username"].value(), number)
        self.assertIn(f'value="{number}"', str(form["username"]))
        self.assertIn(f'value="{password}"', str(form["password"]))
        self.assertIn("checked", str(form["remember_login"]))

    def assert_empty(self, response):
        form = response.context["form"]
        self.assertNotIn("value=", str(form["username"]))
        self.assertNotIn("value=", str(form["password"]))
        self.assertNotIn("checked", str(form["remember_login"]))
        self.assertNotContains(response, PASSWORD)

    def test_filled_after_logout_without_automatic_login(self):
        for script in (True, False):
            with self.subTest(script=script):
                self.login(script=script)
                self.logout()

                response = self.page()

                self.assert_filled(response, "93201", PASSWORD)
                self.assertNotIn("_auth_user_id", self.client.session)
                self.assertIn("no-store", response["Cache-Control"])

    def test_password_is_not_stored_in_plain_text(self):
        response = self.login()

        record = SavedLogin.objects.get()
        token = response.cookies[COOKIE].value
        self.assertEqual(record.employee_number, "93201")
        self.assertNotIn(PASSWORD, record.password_encrypted)
        self.assertNotEqual(record.token_hash, token)
        self.assertNotIn(PASSWORD, token)

    def test_each_browser_keeps_its_own_record(self):
        second = Client()
        self.login()
        self.login(client=second, number="93202", password="Other-Pass-26")
        self.logout()
        self.logout(second)

        self.assertEqual(SavedLogin.objects.count(), 2)
        self.assert_filled(self.page(), "93201", PASSWORD)
        self.assert_filled(self.page(second), "93202", "Other-Pass-26")
        # 保存していないブラウザーには表示しない。
        self.assert_empty(self.page(Client()))

    def test_unchecked_login_deletes_the_record(self):
        self.login()
        self.logout()

        self.login(remember=False)
        self.logout()

        self.assertFalse(SavedLogin.objects.exists())
        self.assert_empty(self.page())

    def test_initial_password_is_not_saved(self):
        self.employee.must_change_password = True
        self.employee.initial_password_issued_at = timezone.now()
        self.employee.initial_password_expires_at = timezone.now() + timedelta(hours=72)
        self.employee.save()

        response = self.login()

        self.assertTrue(response.json()["ok"])
        self.assertFalse(SavedLogin.objects.exists())
        self.assertNotIn(COOKIE, response.cookies)

    def assert_discarded(self):
        response = self.page()
        self.assert_empty(response)
        self.assertEqual(response.cookies[COOKIE].value, "")
        self.assertFalse(SavedLogin.objects.exists())

    def test_expired_record_is_not_used(self):
        self.login()
        self.logout()
        SavedLogin.objects.update(expires_at=timezone.now() - timedelta(seconds=1))

        self.assert_discarded()

    def test_password_change_deletes_records_of_all_browsers(self):
        second = Client()
        self.login()
        self.login(client=second)

        self.client.post(reverse("accounts:password_change"), {
            "old_password": PASSWORD, "new_password1": "Changed-Pass-27", "new_password2": "Changed-Pass-27",
        })

        self.assertFalse(SavedLogin.objects.exists())

    def test_deactivation_deletes_the_record(self):
        self.login()
        self.employee.refresh_from_db()
        self.employee.is_active = False
        self.employee.save(update_fields=["is_active"])

        self.assertFalse(SavedLogin.objects.exists())

    def test_changes_without_signals_are_detected_when_reading(self):
        """queryset.update() はシグナルを通らないため、読み出すときに確認する。"""
        from django.contrib.auth.hashers import make_password

        changes = {
            "password": make_password("Changed-Pass-27"),
            "is_active": False,
            "must_change_password": True,
            "employee_number": "93299",
        }
        for name, value in changes.items():
            with self.subTest(changed=name):
                employee = get_user_model().objects.create_user(
                    employee_number=f"933{len(name):02d}", password=PASSWORD,
                )
                client = Client()
                self.login(client=client, number=employee.employee_number)
                self.logout(client)
                get_user_model().objects.filter(pk=employee.pk).update(**{name: value})

                self.assert_empty(self.page(client))
                self.assertFalse(SavedLogin.objects.filter(employee=employee).exists())

    def test_cannot_be_decrypted_with_another_secret_key(self):
        self.login()
        self.logout()

        with override_settings(SECRET_KEY="another-secret-key-for-test", SECRET_KEY_FALLBACKS=[]):
            self.assert_empty(self.page())

    def test_login_continues_when_saving_fails(self):
        with mock.patch.object(SavedLogin.objects, "create", side_effect=OperationalError("locked")):
            with self.assertLogs("attendance.db", level="ERROR") as logs:
                response = self.login()

        self.assertTrue(response.json()["ok"])
        self.assertIn("_auth_user_id", self.client.session)
        self.assertNotIn(COOKIE, response.cookies)
        self.assertNotIn(PASSWORD, "\n".join(logs.output))


class PasswordChangeFormForPasswordManagerTests(TestCase):
    """パスワード変更後に、ブラウザーが保存済みのパスワードを更新できる形にする（15章）。"""

    def setUp(self):
        self.employee = get_user_model().objects.create_user(employee_number="93101", password=PASSWORD)
        self.client.force_login(self.employee)

    def test_failed_change_keeps_the_old_password(self):
        response = self.client.post(reverse("accounts:password_change"), {
            "old_password": "Wrong-Pass-00", "new_password1": "Changed-Pass-27", "new_password2": "Changed-Pass-27",
        })

        self.assertEqual(response.status_code, 200)
        # 入力したパスワードを画面に再表示しない。
        self.assertNotContains(response, "Changed-Pass-27")
        self.employee.refresh_from_db()
        self.assertTrue(self.employee.check_password(PASSWORD))
