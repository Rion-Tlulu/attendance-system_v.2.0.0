"""A01 勤怠一覧の表示・集計のテスト。

旧 management/tests.py から分割（テスト内容は変更していない）。
"""

# 分割前は前のセクションの import に依存していた名前を明示的に import する。
from django.urls import reverse

# A01 勤怠一覧
"""A01 管理者勤怠一覧の表示・集計テスト。"""

from datetime import date

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase
from django.utils import timezone

from attendance.models import WorkSession
from corrections.models import CorrectionRequest
from management.templatetags.a01_dashboard import (
    a01_snapshot,
)


class A01ManagerAttendanceUiTests(TestCase):

    def setUp(self):
        Employee = get_user_model()

        self.manager = Employee.objects.create_user(
            employee_number="99401",
            password="A01ManagerTest_2026!",
            first_name="管理",
            last_name="担当",
            is_business_admin=True,
        )

        self.employee = Employee.objects.create_user(
            employee_number="99402",
            password="A01EmployeeTest_2026!",
            first_name="花子",
            last_name="山田",
        )

        self.factory = RequestFactory()
        self.month = date(2026, 11, 1)

        self.client.force_login(self.manager)

    def snapshot(self, **params):
        """対象月でA01の集計を取得する。"""

        query = {
            "month": "2026-11",
            **params,
        }

        request = self.factory.get(
            "/management/attendance/",
            query,
        )

        request.user = self.manager

        return a01_snapshot(
            {
                "request": request,
            }
        )

    def test_detail_back_link_restores_search_and_page(self):
        url = reverse("management:employee_month", args=[self.employee.pk, 2026, 11])
        response = self.client.get(url, {
            "back": "month=2026-11&q=99402&department=%E5%96%B6%E6%A5%AD%E9%83%A8&page=2"
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["back_query"],
            "month=2026-11&q=99402&department=%E5%96%B6%E6%A5%AD%E9%83%A8&page=2",
        )
        self.assertEqual(self.client.get(url).context["back_query"], response.context["back_query"])

    def test_02_employee_search(self):
        """社員番号で絞り込みできる。"""

        result = self.snapshot(
            q="99402",
        )

        self.assertTrue(result["allowed"])
        self.assertEqual(
            result["employee_count"],
            1,
        )

        rows = list(result["page_obj"].object_list)

        self.assertEqual(
            rows[0]["employee"].pk,
            self.employee.pk,
        )

    def test_05_pending_correction(self):
        """審査待ち申請の件数を表示する。"""

        session = WorkSession.objects.create(
            employee=self.employee,
            work_date=date(2026, 11, 5),
            clock_in_at=timezone.now(),
            status=WorkSession.Status.WORKING,
        )

        CorrectionRequest.objects.create(
            work_session=session,
            requested_by=self.employee,
            original_version=session.version,
            proposal={},
            reason="勤務時刻の修正",
            status=CorrectionRequest.Status.PENDING,
        )

        result = self.snapshot(
            q="99402",
            status="pending",
        )

        self.assertEqual(
            result["employee_count"],
            1,
        )

        self.assertEqual(
            result["pending_count"],
            1,
        )
