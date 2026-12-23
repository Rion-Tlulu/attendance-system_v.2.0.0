"""業務管理の対象範囲と初期パスワード再発行の競合を検証する。"""

import secrets
from datetime import date
from unittest.mock import patch

from django.test import Client, TestCase
from django.urls import reverse

from accounts.models import Employee
from auditlog.models import AuditLog
from corrections.models import CorrectionRequest
from . import views
from .export_batches import create_export_batch
from .models import Department
from .services import finalize_month


class ManagementSecurityTests(TestCase):
    def setUp(self):
        self.manager = Employee.objects.create_user(
            "70201", secrets.token_hex(8), is_business_admin=True,
        )
        self.employee = Employee.objects.create_user("70202", secrets.token_hex(8))
        self.client.force_login(self.manager)
        self.reset_url = reverse("management:employee_password_reset", args=[self.employee.pk])

    def test_former_manager_only_sees_personal_requests(self):
        self.employee.is_active = False
        self.employee.save(update_fields=["is_active"])
        proxy = CorrectionRequest.objects.create(
            employee=self.employee, requested_by=self.manager, work_date=date(2026, 1, 1),
            is_proxy=True, reason="代理申請の内容", proxy_reason="停止中", evidence="架空の資料",
        )
        own = CorrectionRequest.objects.create(
            employee=self.manager, requested_by=self.manager, work_date=date(2026, 1, 2),
            reason="本人申請の内容",
        )
        listing = reverse("corrections:list")
        self.assertContains(self.client.get(listing), proxy.reason)
        Employee.objects.filter(pk=self.manager.pk).update(is_business_admin=False)
        response = self.client.get(listing)
        self.assertContains(response, own.reason)
        self.assertNotContains(response, proxy.reason)
        for name in ("detail", "detail_legacy"):
            url = reverse("corrections:" + name, args=[proxy.pk])
            self.assertEqual(self.client.get(url).status_code, 404)
        url = reverse("corrections:withdraw", args=[proxy.pk])
        self.assertEqual(self.client.post(url).status_code, 404)
        proxy.refresh_from_db()
        self.assertEqual(proxy.status, CorrectionRequest.Status.PENDING)

    def test_technical_account_not_available_on_business_detail_pages(self):
        technical = Employee.objects.create_superuser("70203", secrets.token_hex(8))
        for name, args in (
            ("employee_month", [technical.pk, 2026, 1]),
            ("proxy_correction", [technical.pk, 2026, 1, 1]),
            ("employee_role", [technical.pk]),
        ):
            with self.subTest(name=name):
                response = self.client.get(reverse("management:" + name, args=args))
                self.assertNotContains(response, technical.employee_number, status_code=404)
        url = reverse("management:employee_month", args=[self.employee.pk, 2026, 1])
        self.assertEqual(self.client.get(url, {"employee": technical.pk, "month": "2026-01"}).status_code, 404)

    def confirmation(self):
        return {"ticket": self.client.get(self.reset_url).context["ticket"], "confirm": "yes"}

    def test_technical_account_is_excluded_from_review_and_filter(self):
        technical = Employee.objects.create_superuser("70204", secrets.token_hex(8))
        correction = CorrectionRequest.objects.create(
            employee=technical, requested_by=technical, work_date=date(2026, 1, 1),
            reason="技術用の申請",
        )
        listing = self.client.get(reverse("management:corrections"), {"employee": technical.pk})
        self.assertIsNone(listing.context["focus_employee"])
        self.assertEqual(listing.context["page_obj"].paginator.count, 0)
        detail = reverse("management:correction_detail", args=[correction.pk])
        self.assertEqual(self.client.get(detail).status_code, 404)
        review = reverse("management:correction_review", args=[correction.pk])
        self.client.post(review, {"action": "return", "return_reason": "確認"})
        correction.refresh_from_db()
        self.assertEqual(correction.status, CorrectionRequest.Status.PENDING)

    def test_csv_rechecks_target_after_batch_creation(self):
        month = date(2024, 1, 1)
        self.employee.hire_date = month
        self.employee.save(update_fields=["hire_date"])
        finalize_month(manager_id=self.manager.pk, employee_id=self.employee.pk,
                       target_month=month, checked_no_record=True)
        batch = create_export_batch(self.manager, [self.employee], month)
        Employee.objects.filter(pk=self.employee.pk).update(is_staff=True)
        for kind in ("daily", "monthly"):
            url = reverse("management:batch_download", args=[batch.output_id, kind])
            response = self.client.post(url)
            self.assertEqual(response.status_code, 409)
            self.assertFalse(response.has_header("Content-Disposition"))
        batch.refresh_from_db()
        self.assertIsNotNone(batch.invalidated_at)

    def assert_no_reset(self, expected_hash):
        self.employee.refresh_from_db()
        self.assertTrue(self.employee.password == expected_hash)
        self.assertFalse(self.employee.must_change_password)
        self.assertFalse(AuditLog.objects.filter(
            target_employee=self.employee, action=AuditLog.Action.EMPLOYEE_UPDATE,
        ).exists())

    def test_reset_rechecks_permissions_at_write(self):
        original = views._reissue_initial_password
        for user, changes, status in (
            (self.employee, {"is_business_admin": True}, 400),
            (self.employee, {"is_active": False}, 400),
            (self.employee, {"is_staff": True}, 400),
            (self.manager, {"is_business_admin": False}, 403),
        ):
            with self.subTest(changes=changes, status=status):
                Employee.objects.filter(pk=self.employee.pk).update(
                    is_active=True, is_business_admin=False, is_staff=False,
                )
                data = self.confirmation()

                def update_first(*args):
                    Employee.objects.filter(pk=user.pk).update(**changes)
                    return original(*args)

                with patch.object(views, "_reissue_initial_password", update_first):
                    response = self.client.post(self.reset_url, data)
                self.assertEqual(response.status_code, status)
                self.assert_no_reset(self.employee.password)

    def test_password_change_invalidates_open_confirmation(self):
        data = self.confirmation()
        self.employee.set_password(secrets.token_hex(8))
        self.employee.save(update_fields=["password"])
        self.assertEqual(self.client.post(self.reset_url, data).status_code, 400)
        self.assert_no_reset(self.employee.password)

    def assert_can_log_out_from(self, client, response):
        self.assertTemplateUsed(response, "management/employee_created.html")
        policy = response["Referrer-Policy"]
        # ブラウザーは no-referrer の画面からPOSTするとき、Origin を null にする。
        origin = "null" if policy == "no-referrer" else "http://testserver"
        logout = client.post(
            reverse("accounts:logout"),
            {"csrfmiddlewaretoken": str(response.context["csrf_token"])},
            HTTP_ORIGIN=origin,
        )
        self.assertEqual(logout.status_code, 302)
        self.assertNotIn("_auth_user_id", client.session)
        # 他のサイトへは参照元を送らない。
        self.assertEqual(policy, "same-origin")

    def csrf_client_and_token(self, url):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.manager)
        response = client.get(url)
        return client, response, str(response.context["csrf_token"])

    def test_can_log_out_from_employee_created_page(self):
        department = Department.objects.create(name="完了画面の確認部", code="7")
        url = reverse("management:employee_create")
        client, form_page, token = self.csrf_client_and_token(url)
        response = client.post(url, {
            "csrfmiddlewaretoken": token,
            "operation_id": form_page.context["operation_id"],
            "last_name": "確認", "first_name": "社員",
            "department_choice": str(department.pk), "hire_date": "2026-04-01",
        }, HTTP_ORIGIN="http://testserver")
        self.assert_can_log_out_from(client, response)

    def test_can_log_out_from_password_reissued_page(self):
        client, confirm_page, token = self.csrf_client_and_token(self.reset_url)
        response = client.post(self.reset_url, {
            "csrfmiddlewaretoken": token,
            "ticket": confirm_page.context["ticket"], "confirm": "yes",
        }, HTTP_ORIGIN="http://testserver")
        self.assert_can_log_out_from(client, response)

    def test_reset_without_csrf_has_no_effect(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.manager)
        self.assertEqual(client.post(self.reset_url, self.confirmation()).status_code, 403)
        self.assert_no_reset(self.employee.password)
