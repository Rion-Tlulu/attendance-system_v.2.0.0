"""別のタブでログインし直して、開いたままの画面の CSRF トークンが古くなる場合のテスト。

ログインすると CSRF の値が作り直され、同じブラウザーの全タブで Cookie が入れ替わる。
画面側（static/js/app.js）は、ログアウトとログインだけ現在の値に合わせて送り、
打刻などのほかの送信は止める。ここでは、その前提となるサーバー側の動作を確認する。
"""

import re

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse

PASSWORD = "StalePage_2026!x"


def _form_token(html):
    return re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', html).group(1)


@override_settings(AXES_ENABLED=False)
class StalePageCsrfTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.employee = get_user_model().objects.create_user(
            employee_number="96301", password=PASSWORD, first_name="古い", last_name="画面",
        )

    def setUp(self):
        self.client = Client(enforce_csrf_checks=True)

    def _login(self):
        page = self.client.get(reverse("accounts:login"))
        response = self.client.post(reverse("accounts:login"), {
            "csrfmiddlewaretoken": _form_token(page.content.decode()),
            "username": "96301", "password": PASSWORD,
        })
        self.assertEqual(response.status_code, 302)

    def _open_home_then_login_again(self):
        """タブA で打刻ホームを開いた後、タブB でログインし直す。タブA のトークンを返す。"""
        self._login()
        old_token = _form_token(self.client.get(reverse("attendance:home")).content.decode())
        self._login()
        return old_token

    def test_old_token_is_rejected_with_japanese_guidance(self):
        old_token = self._open_home_then_login_again()
        response = self.client.post(reverse("accounts:logout"), {"csrfmiddlewaretoken": old_token})
        self.assertContains(response, "画面が古くなっています", status_code=403)
        self.assertContains(response, f'href="{reverse("attendance:home")}"', status_code=403)
        self.assertNotContains(response, "CSRF token", status_code=403)

    def test_only_login_and_logout_forms_are_synchronized(self):
        """値を自動で合わせる目印は、ログアウトとログインのフォームだけに付ける。"""
        marked = []
        for path in (settings.BASE_DIR / "templates").rglob("*.html"):
            for tag in re.findall(r"<form\b(?:\{%.*?%\}|[^>])*>", path.read_text(encoding="utf-8")):
                if "data-session-form" in tag:
                    marked.append((path.name, "logout" if "accounts:logout" in tag else
                                   "login" if "data-login-form" in tag else tag))
        self.assertEqual(sorted(marked), [
            ("base.html", "logout"), ("base.html", "logout"), ("login.html", "login"),
        ])
