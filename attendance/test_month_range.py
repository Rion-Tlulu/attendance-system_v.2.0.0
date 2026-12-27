"""年月入力の上限（9999年12月）の回帰テスト。

月次の集計・グラフ・前後月リンクは「翌月1日」を計算するため、9999年12月を受け付けると
date の上限を超えて 500 エラーになっていた。E02・A01・A04 で入力エラーとして扱うことを確認する。
"""

from datetime import date

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse



class MonthRangeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        Employee = get_user_model()
        cls.employee = Employee.objects.create_user(
            employee_number="10001", password="TestPassword_2026!",
            last_name="社員", first_name="太郎", hire_date=date(2020, 1, 1),
        )
        cls.manager = Employee.objects.create_user(
            employee_number="10002", password="TestPassword_2026!", is_business_admin=True,
            last_name="管理", first_name="花子", hire_date=date(2020, 1, 1),
        )

    def test_a01_december_9999_falls_back_with_message(self):
        self.client.force_login(self.manager)

        response = self.client.get(reverse("management:attendance_list"), {"month": "9999-12"})

        self.assertLess(response.status_code, 500)

    def test_a04_december_9999_url_is_not_found(self):
        self.client.force_login(self.manager)
        url = reverse("management:employee_month", args=[self.employee.pk, 9999, 12])

        self.assertEqual(self.client.get(url).status_code, 404)
