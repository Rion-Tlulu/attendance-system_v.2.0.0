"""A05 操作履歴の表示・権限制御のテスト。

旧 management/tests.py から分割（テスト内容は変更していない）。
"""

# A05 操作履歴
"""A05 操作履歴の表示・権限制御テスト。"""

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase

from management.templatetags.a05_audit import a05_audit


class A05AuditUiTests(TestCase):

    def setUp(self):
        Employee = get_user_model()

        self.manager = Employee.objects.create_user(
            employee_number="99601",
            password="A05ManagerTest_2026!",
            is_business_admin=True,
        )

        self.employee = Employee.objects.create_user(
            employee_number="99602",
            password="A05EmployeeTest_2026!",
        )

        self.factory = RequestFactory()
        self.url = "/management/audit/"

    def snapshot(self, user=None, **params):
        request = self.factory.get(
            self.url,
            params,
        )

        request.user = self.manager if user is None else user

        return a05_audit(
            {
                "request": request,
            }
        )

    def test_04_invalid_date_is_reported(self):
        for value in ("invalid", "2026-02-31", "2026-13-01"):
            with self.subTest(value=value):
                result = self.snapshot(from_date=value, to_date="2026-11-09")
                self.assertTrue(result["errors"])
                self.assertEqual(result["total_count"], 0)
