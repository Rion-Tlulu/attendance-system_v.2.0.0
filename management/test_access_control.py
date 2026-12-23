"""管理画面（/management/）の全URLに対する権限外アクセス拒否の網羅テスト（T01・T18・T19）。

management/urls.py に登録された全URLを自動で列挙し、次の利用者による
GET・POST がすべて拒否されることを確認する。

- 未ログイン：ログイン画面へのリダイレクト、または 403
- 一般社員：403（405 は「そのメソッド自体を受け付けない」ため拒否扱い）
- 業務管理者権限を取り消された社員：一般社員と同じ

新しい管理画面のURLを追加したときに、権限チェックの付け忘れをこのテストで検出できる。
URL の引数は存在しないダミー値で組み立てる。権限チェックは対象データの取得より前に
行う設計のため、ダミー値でも「データがない（404）」ではなく「権限がない（403）」になる。
"""

import secrets
import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import URLPattern, URLResolver, reverse

from management import urls as management_urls

# ダミー引数（存在しない対象を指す値）
_DUMMY_BY_CONVERTER = {
    "IntConverter": 999999,
    "UUIDConverter": uuid.UUID("00000000-0000-4000-8000-000000000000"),
    "StringConverter": "daily",
    "SlugConverter": "daily",
    "PathConverter": "x",
}

# 権限外の利用者に返してよいステータスコード
_DENIED_STATUSES_FOR_LOGGED_IN = {403, 405}


def _management_url_names():
    """management 名前空間の全URLについて (name, kwargs) を返す。"""

    results = []
    for pattern in management_urls.urlpatterns:
        if isinstance(pattern, URLResolver) or not isinstance(pattern, URLPattern):
            continue
        if not pattern.name:
            continue
        kwargs = {}
        for key, converter in pattern.pattern.converters.items():
            dummy = _DUMMY_BY_CONVERTER.get(type(converter).__name__, "x")
            # 年・月を受け取るURLは実在する年月にする（年月の検証で 404 にならないように）
            if key == "year":
                dummy = 2026
            elif key == "month":
                dummy = 10
            elif key == "day":
                dummy = 1
            kwargs[key] = dummy
        results.append((pattern.name, kwargs))
    return results


@override_settings(AXES_ENABLED=False)
class ManagementAccessControlTests(TestCase):
    """管理画面の全URLで、権限外アクセスを拒否する。"""

    @classmethod
    def setUpTestData(cls):
        Employee = get_user_model()
        cls.employee = Employee.objects.create_user(
            employee_number="96001", password="Access_2026!x",
            first_name="一般", last_name="社員",
        )
        cls.revoked = Employee.objects.create_user(
            employee_number="96002", password="Access_2026!x",
            first_name="取消", last_name="社員",
        )
        cls.urls = [
            (name, reverse(f"management:{name}", kwargs=kwargs))
            for name, kwargs in _management_url_names()
        ]

    def test_url_list_is_not_empty(self):
        """列挙に失敗して0件のまま合格しないことを確認する。"""
        self.assertGreaterEqual(len(self.urls), 25)

    def test_anonymous_user_is_redirected_to_login_or_denied(self):
        login_url = reverse("accounts:login")
        for name, url in self.urls:
            for method in ("get", "post"):
                with self.subTest(name=name, method=method):
                    response = getattr(self.client, method)(url)
                    if response.status_code == 302:
                        self.assertTrue(
                            response["Location"].startswith(login_url),
                            f"{name} が未ログインでログイン画面以外へ移動しました: {response['Location']}",
                        )
                    else:
                        self.assertIn(response.status_code, {403, 405})

    def test_anonymous_get_leads_to_login_page_on_every_screen(self):
        """未ログインで画面を開いたときは、部署登録（A07）を含め全画面でログイン画面へ案内する。

        以前は A07 だけ 403（アクセスできません）になり、再ログインの導線がなかった。
        """
        login_url = reverse("accounts:login")
        for name, url in self.urls:
            with self.subTest(name=name):
                response = self.client.get(url)
                if response.status_code == 405:
                    continue  # POST 専用の URL
                self.assertEqual(response.status_code, 302, name)
                self.assertTrue(response["Location"].startswith(login_url), name)

    def test_general_employee_is_denied(self):
        self.client.force_login(self.employee)
        self._assert_all_denied()

    def test_technical_permissions_do_not_grant_business_access(self):
        technical = get_user_model().objects.create_superuser("96003", secrets.token_hex(8))
        self.client.force_login(technical)
        self._assert_all_denied()
        technical.refresh_from_db()
        self.assertFalse(technical.is_business_admin)

    def test_employee_whose_admin_role_was_revoked_is_denied(self):
        """管理権限を取り消された社員は、管理操作を直ちに拒否される（03章）。"""
        Employee = get_user_model()
        Employee.objects.filter(pk=self.revoked.pk).update(is_business_admin=True)
        self.client.force_login(Employee.objects.get(pk=self.revoked.pk))
        Employee.objects.filter(pk=self.revoked.pk).update(is_business_admin=False)
        self._assert_all_denied()

    def _assert_all_denied(self):
        for name, url in self.urls:
            for method in ("get", "post"):
                with self.subTest(name=name, method=method):
                    response = getattr(self.client, method)(url)
                    self.assertIn(
                        response.status_code,
                        _DENIED_STATUSES_FOR_LOGGED_IN,
                        f"{name}（{method.upper()} {url}）が権限外の社員に {response.status_code} を返しました",
                    )
