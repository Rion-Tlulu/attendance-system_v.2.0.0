"""A03 社員管理の一覧・検索・権限制御のテスト。

旧 management/tests.py から分割（テスト内容は変更していない）。
"""

# A03 社員管理
"""A03 社員管理の一覧・検索・権限制御テスト。"""


from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase

from management.templatetags.a03_directory import (
    a03_directory,
)


class A03EmployeeDirectoryTests(TestCase):

    def setUp(self):
        Employee = get_user_model()

        self.manager = Employee.objects.create_user(
            employee_number="99501",
            password="A03ManagerTest_2026!",
            first_name="管理",
            last_name="担当",
            is_business_admin=True,
        )

        self.employee = Employee.objects.create_user(
            employee_number="99502",
            password="A03EmployeeTest_2026!",
            first_name="花子",
            last_name="山田",
        )

        self.inactive = Employee.objects.create_user(
            employee_number="99503",
            password="A03InactiveTest_2026!",
            first_name="退職",
            last_name="社員",
            is_active=False,
        )

        self.factory = RequestFactory()
        self.url = "/management/employees/"

        self.client.force_login(self.manager)

    def snapshot(self, user=None, **params):
        """一覧画面用のデータを取得。"""

        request = self.factory.get(
            self.url,
            params,
        )

        request.user = user if user is not None else self.manager

        return a03_directory(
            {
                "request": request,
            }
        )

    def test_03_search_employee_name(self):
        """氏名による検索。"""

        result = self.snapshot(
            q="山田",
        )

        self.assertEqual(
            result["total_count"],
            1,
        )

        self.assertEqual(
            result["rows"][0]["employee"].pk,
            self.employee.pk,
        )
