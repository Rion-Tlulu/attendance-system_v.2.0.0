"""管理機能の追加規則（在籍日・確定・申請）のテスト。

旧 management/tests.py から分割（テスト内容は変更していない）。
"""

# 分割前は前のセクションの import に依存していた名前を明示的に import する。
from django.test import RequestFactory

from management.services import finalize_month

# 管理機能の追加規則
from datetime import date

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from auditlog.models import AuditLog

from .models import EmploymentInfo


class ExportAndEmploymentTests(TestCase):

    def setUp(self):
        Employee = get_user_model()

        self.manager = Employee.objects.create_user(
            employee_number="98001",
            password="V2Manager_2026!",
            first_name="管理",
            last_name="担当",
            is_business_admin=True,
        )

        self.employee_a = Employee.objects.create_user(
            employee_number="98002",
            password="V2EmployeeA_2026!",
            first_name="営業",
            last_name="社員",
        )

        self.employee_b = Employee.objects.create_user(
            employee_number="98003",
            password="V2EmployeeB_2026!",
            first_name="総務",
            last_name="社員",
        )

        EmploymentInfo.objects.create(
            employee=self.employee_a,
            department="営業部",
            hire_date=date(2024, 4, 1),
        )

        EmploymentInfo.objects.create(
            employee=self.employee_b,
            department="総務部",
            hire_date=date(2024, 4, 1),
        )

    def csv_data(self, scope="all", mode="download"):
        return {
            "month": "2026-09",
            "scope": scope,
            "department": "営業部" if scope == "department" else "",
            "employee_number": (
                self.employee_a.employee_number if scope == "employee" else ""
            ),
            "output_format": "monthly",
            "mode": mode,
        }

    def finalize_employee(self, employee):
        finalize_month(
            manager_id=self.manager.pk,
            employee_id=employee.pk,
            target_month=date(2026, 9, 1),
            checked_no_record=True,
        )

    def test_02_unfinalized_all_export_blocked(self):
        self.finalize_employee(self.employee_a)
        self.client.force_login(self.manager)

        response = self.client.post(
            reverse("management:bulk_export"),
            self.csv_data(),
        )

        self.assertEqual(response.status_code, 400)

        self.assertFalse(
            AuditLog.objects.filter(action=AuditLog.Action.CSV_EXPORT).exists()
        )

    def test_04_department_export(self):
        self.finalize_employee(self.employee_a)
        self.client.force_login(self.manager)

        url = reverse("management:bulk_export")
        preview = self.client.post(url, self.csv_data(scope="department", mode="preview"))
        response = self.client.post(url, {
            **self.csv_data(scope="department"), "confirmation": preview.context["summary"]["confirmation"],
        })

        self.assertEqual(response.status_code, 302)
        from management.models import ExportBatch
        batch = ExportBatch.objects.latest("pk")
        response = self.client.post(reverse("management:batch_download", args=[batch.output_id, "monthly"]))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content.startswith(b"\xef\xbb\xbf"))

        text = response.content.decode("utf-8-sig")

        self.assertIn("98002", text)
        self.assertNotIn("98003", text)

    def test_05_invalid_employment_dates(self):
        self.client.force_login(self.manager)

        response = self.client.post(
            reverse(
                "management:employment_edit",
                args=[self.employee_a.pk],
            ),
            {
                "department": "営業部",
                "hire_date": "2026-10-20",
                "leave_date": "2026-10-01",
            },
        )

        self.assertEqual(response.status_code, 200)

        record = EmploymentInfo.objects.get(
            employee=self.employee_a,
        )

        self.assertIsNone(record.leave_date)

    def test_employment_update_rechecks_actor_inside_transaction(self):
        from django.core.exceptions import PermissionDenied
        from .employee_details import employment_edit
        request = RequestFactory().post("/", {"hire_date": "2024-04-01", "leave_date": ""})
        request.user = self.manager
        get_user_model().objects.filter(pk=self.manager.pk).update(is_business_admin=False)
        with self.assertRaises(PermissionDenied):
            employment_edit(request, self.employee_a.pk)
        self.assertFalse(AuditLog.objects.filter(target_model="EmploymentInfo").exists())

    def test_06_employment_edit_audited(self):
        self.client.force_login(self.manager)

        response = self.client.post(
            reverse(
                "management:employment_edit",
                args=[self.employee_a.pk],
            ),
            {
                "department": "営業部",
                "hire_date": "2024-04-01",
                "leave_date": "",
            },
        )

        self.assertEqual(response.status_code, 302)

        record = EmploymentInfo.objects.get(
            employee=self.employee_a,
        )

        self.assertEqual(
            record.department,
            "営業部",
        )

        self.assertTrue(
            AuditLog.objects.filter(
                target_model="EmploymentInfo",
                action=AuditLog.Action.EMPLOYEE_UPDATE,
            ).exists()
        )
        self.employee_a.refresh_from_db()
        self.assertEqual(self.employee_a.hire_date, record.hire_date)

    def test_employee_and_audit_detail_restore_list_filters(self):
        self.client.force_login(self.manager)
        filters = {"q": "98002", "status": "all", "page": "2"}
        self.client.get(reverse("management:employees"), filters)
        response = self.client.get(reverse("management:employment_edit", args=[self.employee_a.pk]))
        self.assertContains(response, '?q=98002&amp;status=all&amp;page=2')
        log = AuditLog.objects.create(actor=self.manager, action=AuditLog.Action.EMPLOYEE_UPDATE, target_model="Employee", target_id=str(self.employee_a.pk))
        self.client.get(reverse("management:audit_history"), {"q": "98002", "action": log.action, "page": "2"})
        response = self.client.get(reverse("management:audit_detail", args=[log.pk]))
        self.assertContains(response, f'?action={log.action}&amp;q=98002&amp;page=2')
