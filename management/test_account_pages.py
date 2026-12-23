"""社員画面と管理者画面の「アカウントと使い方」が分かれていることを確認する。"""

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse


@override_settings(AXES_ENABLED=False)
class SeparatedAccountPagesTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.password = "Account_2026!x"
        cls.manager = get_user_model().objects.create_user(
            employee_number="96201", password=cls.password,
            first_name="管理", last_name="確認", is_business_admin=True,
        )

    def setUp(self):
        self.client.force_login(self.manager)

    def test_each_side_stays_in_its_own_screen(self):
        """各画面の本文とメニューは、同じ側の「アカウント」「使い方」だけにリンクする。"""
        employee_urls = [reverse("accounts:overview"), reverse("accounts:guide")]
        management_urls = [reverse("management:account"), reverse("management:guide")]
        for url, own_label, other_urls in (
            (employee_urls[0], "社員画面", management_urls),
            (employee_urls[1], "社員画面", management_urls),
            (management_urls[0], "管理者画面", employee_urls),
            (management_urls[1], "管理者画面", employee_urls),
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                html = response.content.decode()
                identity = html[html.index('class="topbar-identity__role"'):]
                self.assertIn(own_label, identity[:200])
                for other in other_urls:
                    self.assertNotIn(f'href="{other}', html)

    def test_management_usage_is_not_on_employee_pages(self):
        """管理業務の使い方は、管理者権限があっても社員画面には出さない。"""
        for name in ("accounts:overview", "accounts:guide"):
            response = self.client.get(reverse(name))
            self.assertNotContains(response, "月次勤怠を確定して出力する")
            self.assertNotContains(response, "業務管理者の権限を管理する")
        for name in ("management:account", "management:guide"):
            response = self.client.get(reverse(name))
            self.assertContains(response, "月次勤怠を確定して出力する")
            self.assertContains(response, "業務管理者の権限を管理する")
            self.assertNotContains(response, "出勤・休憩・退勤を記録する")

    def test_password_forms_post_to_own_side(self):
        self.assertContains(
            self.client.get(reverse("accounts:overview")),
            f'action="{reverse("accounts:password_change")}"',
        )
        self.assertContains(
            self.client.get(reverse("management:account")),
            f'action="{reverse("management:password_change")}"',
        )

    def test_password_change_returns_to_management_account(self):
        response = self.client.post(reverse("management:password_change"), {
            "old_password": self.password,
            "new_password1": "Changed_2026!y",
            "new_password2": "Changed_2026!y",
        }, follow=True)
        self.assertRedirects(response, reverse("management:account"))
        self.assertContains(response, "パスワードを変更しました。")
        self.manager.refresh_from_db()
        self.assertTrue(self.manager.check_password("Changed_2026!y"))

    def test_password_error_stays_on_management_screen(self):
        response = self.client.post(reverse("management:password_change"), {
            "old_password": "wrong",
            "new_password1": "Changed_2026!y",
            "new_password2": "Changed_2026!y",
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'class="btn btn--md" href="{reverse("management:account")}"')
