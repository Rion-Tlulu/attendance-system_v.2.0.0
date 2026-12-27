"""A01 の過去月表示と A04 の確定前動線（05章・07章 F08・T05・T11）。"""

from datetime import date

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from attendance.models import MonthlyClosing
from corrections.models import CorrectionRequest
from management.templatetags.a01_dashboard import a01_snapshot


class _Base(TestCase):
    def setUp(self):
        Employee = get_user_model()
        self.manager = Employee.objects.create_user(
            employee_number="99801", password="NavManager_2026!",
            first_name="管理", last_name="担当", is_business_admin=True,
        )
        self.employee = Employee.objects.create_user(
            employee_number="99802", password="NavEmployee_2026!",
            first_name="花子", last_name="山田",
        )
        self.client.force_login(self.manager)

    def a01(self, **params):
        request = RequestFactory().get("/management/attendance/", params)
        request.user = self.manager
        return a01_snapshot({"request": request})


class A01FinalizedIdentityTests(_Base):
    """T11：確定済み月は確定版、未確定月は現行の社員情報で検索・表示する。"""

    def setUp(self):
        super().setUp()
        MonthlyClosing.objects.create(
            employee=self.employee, target_month=date(2025, 10, 1),
            status=MonthlyClosing.Status.FINALIZED,
            finalized_by=self.manager, finalized_at=timezone.now(),
            snapshot={
                "employee_number": "10007", "name": "山田 花子",
                "department": "旧部署", "daily": [],
            },
        )
        # 確定後に番号・氏名が変わった（異動・改姓）
        self.employee.employee_number = "20003"
        self.employee.last_name = "佐藤"
        self.employee.save()

    def test_finalized_month_department_filter_uses_frozen_department(self):
        result = self.a01(month="2025-10", department="旧部署")
        self.assertIn("旧部署", result["departments"])
        self.assertEqual(result["employee_count"], 1)

    def test_unfinalized_month_uses_current_identity(self):
        result = self.a01(month="2025-11", q="20003")
        rows = list(result["page_obj"].object_list)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["display_name"], "佐藤 花子")
        self.assertFalse(rows[0]["identity_frozen"])
        self.assertEqual(self.a01(month="2025-11", q="10007")["employee_count"], 0)


class CrossMonthPendingTests(_Base):
    """07章：月をまたぐ勤務日の移動申請は両月の件数・一覧に反映し、両月の確定を止める。"""

    def setUp(self):
        super().setUp()
        self.correction = CorrectionRequest.objects.create(
            employee=self.employee, requested_by=self.employee,
            work_date=date(2025, 10, 31),
            proposal={
                "clock_in_at": "2025-11-01T09:00:00+09:00",
                "clock_out_at": "2025-11-01T18:00:00+09:00",
                "breaks": [],
            },
            reason="勤務日の訂正",
        )

    def test_a01_counts_move_in_both_months(self):
        for month in ("2025-10", "2025-11"):
            with self.subTest(month=month):
                self.assertEqual(self.a01(month=month)["pending_count"], 1)
        self.assertEqual(self.a01(month="2025-09")["pending_count"], 0)

    def test_a04_blocks_both_months_and_links_to_scoped_lists(self):
        for year, month in ((2025, 10), (2025, 11)):
            with self.subTest(month=month):
                response = self.client.get(
                    reverse("management:employee_month", args=[self.employee.pk, year, month])
                )
                self.assertEqual(response.context["pending_count"], 1)
                self.assertFalse(response.context["can_finalize"])
                self.assertEqual(
                    [item.pk for item in response.context["pending_corrections"]],
                    [self.correction.pk],
                )
                pending_link = next(
                    item["url"] for item in response.context["finalize_blockers"]
                    if "審査中" in item["text"]
                )
                self.assertIn(reverse("management:corrections"), pending_link)
                self.assertIn(f"employee={self.employee.pk}", pending_link)
                self.assertIn(f"month={year}-{month:02d}", pending_link)
                self.assertContains(response, "月をまたぐ移動")

    def test_a02_month_filter_includes_source_and_destination(self):
        url = reverse("management:corrections")
        for month, expected in (("2025-10", 1), ("2025-11", 1), ("2025-09", 0)):
            with self.subTest(month=month):
                response = self.client.get(url, {
                    "status": "pending", "employee": self.employee.pk, "month": month,
                })
                self.assertEqual(response.context["page_obj"].paginator.count, expected)


class A01EmployeeScopeTests(_Base):
    """07章 F08：未完了は A01 へ対象社員・月で絞って開き、A04 へ戻れる。"""

    def test_employee_scope_lists_one_employee_with_return_link(self):
        result = self.a01(month="2025-11", employee=str(self.employee.pk))
        self.assertEqual(result["employee_count"], 1)
        self.assertEqual(
            result["focus"]["a04_url"],
            reverse("management:employee_month", args=[self.employee.pk, 2025, 11]),
        )
        self.assertIn(f"employee={self.employee.pk}", result["current_query"])
