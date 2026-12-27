"""管理画面の表示と操作のテスト。

旧 management/tests.py から分割（テスト内容は変更していない）。
"""

# 管理画面の表示と操作
"""新デザインV2の表示・権限テスト。"""

from datetime import date, datetime
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from attendance.models import WorkSession
from corrections.models import CorrectionRequest
from corrections.services import current_values


class ManagementPageTests(TestCase):

    def setUp(self):
        Employee = get_user_model()

        self.manager = Employee.objects.create_user(
            employee_number="96001",
            password="UiManagerTest_2026!",
            first_name="管理",
            last_name="担当",
            is_business_admin=True,
        )

        self.employee = Employee.objects.create_user(
            employee_number="96002",
            password="UiEmployeeTest_2026!",
            first_name="一般",
            last_name="社員",
        )

        self.day = date(2026, 9, 15)
        self.jst = ZoneInfo("Asia/Tokyo")

        self.session = WorkSession.objects.create(
            employee=self.employee,
            work_date=self.day,
            clock_in_at=self.dt(9),
            clock_out_at=self.dt(18),
            status=WorkSession.Status.COMPLETED,
        )

        self.client.force_login(self.manager)

    def dt(self, hour, minute=0):
        return datetime(
            2026,
            9,
            15,
            hour,
            minute,
            tzinfo=self.jst,
        )

    def create_correction(self, session=None):
        session = session or self.session

        proposal = current_values(session)

        proposal["clock_out_at"] = self.dt(18, 30).isoformat()

        return CorrectionRequest.objects.create(
            work_session=session,
            requested_by=session.employee,
            original_version=session.version,
            proposal=proposal,
            reason="退勤時刻の修正",
            status=CorrectionRequest.Status.PENDING,
        )

    def test_month_selector_changes_employee_and_month(self):
        url = reverse("management:employee_month", args=[self.employee.pk, 2026, 9])
        response = self.client.get(url, {"employee": self.manager.pk, "month": "2026-10"})
        self.assertRedirects(response, reverse("management:employee_month", args=[self.manager.pk, 2026, 10]))
        self.assertEqual(self.client.get(url, {"employee": "invalid", "month": "2026-10"}).status_code, 404)

    def test_invalid_review_preserves_reason_and_field_error(self):
        correction = self.create_correction()
        response = self.client.post(reverse("management:correction_review", args=[correction.pk]), {
            "action": "return", "return_reason": "確認" * 251,
        })
        self.assertTemplateUsed(response, "management/correction_review.html")
        self.assertContains(response, "確認" * 251)
        self.assertTrue(response.context["form"].errors)
        correction.refresh_from_db()
        self.assertEqual(correction.status, CorrectionRequest.Status.PENDING)
