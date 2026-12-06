"""QR 社員証・QR 打刻・端末管理のテスト（要件定義書 22章 T20・T23）。"""

import io
import tempfile
import uuid
from datetime import date, timedelta
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from attendance.models import ClockEvent, WorkSession
from attendance.services import record_clock_action
from auditlog.models import AuditLog

from . import clocking, crypto, devices, ledger
from . import services as qr_services
from .models import ClockDevice, QrCard, QrScanOperation

PASSWORD = "TestOnly_2026!Password"
Employee = get_user_model()


class QrTestCase(TestCase):
    """失効台帳はテストごとに別のファイルを使う。"""

    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory(prefix="qr-ledger-test-")
        self.addCleanup(directory.cleanup)
        override = override_settings(QR_LEDGER_PATH=Path(directory.name) / "qr-ledger.json")
        override.enable()
        self.addCleanup(override.disable)

    def make_employee(self, number, **extra):
        extra.setdefault("hire_date", date(2020, 1, 1))
        return Employee.objects.create_user(employee_number=number, password=PASSWORD, **extra)

    def issue(self, employee):
        card, created = qr_services.ensure_initial_card(employee, actor=None)
        self.assertTrue(created)
        return card, qr_services.card_token(card)

    def open_scan(self, client=None, url_name="qrcards:scan"):
        client = client or self.client
        response = client.get(reverse(url_name))
        self.assertEqual(response.status_code, 200)
        return response.context["operation_id"]

    def scan(self, token, operation_id=None, client=None):
        client = client or self.client
        operation_id = operation_id or self.open_scan(client)
        return client.post(
            reverse("qrcards:submit"),
            {"operation_id": operation_id, "qr_value": token},
            HTTP_X_QR_MODE="fetch",
        )

    def age_events(self, employee, seconds=120):
        """記録済みの打刻を過去にずらす（60 秒ルール・時刻の前後関係の確認用）。"""
        past = timezone.now() - timedelta(seconds=seconds)
        ClockEvent.objects.filter(work_session__employee=employee).update(recorded_at=past)
        WorkSession.objects.filter(employee=employee, clock_in_at__isnull=False).update(clock_in_at=past)


class QrGreetingTests(TestCase):
    def test_greeting_changes_with_kind_and_time(self):
        from datetime import time
        self.assertTrue(clocking.greeting(ClockEvent.Kind.CLOCK_IN, time(8, 30)).startswith("おはようございます。"))
        self.assertTrue(clocking.greeting(ClockEvent.Kind.CLOCK_IN, time(13, 0)).startswith("こんにちは。"))
        self.assertTrue(clocking.greeting(ClockEvent.Kind.CLOCK_IN, time(22, 0)).startswith("こんばんは。"))
        self.assertEqual(clocking.greeting(ClockEvent.Kind.CLOCK_OUT, time(18, 0)),
                         "お疲れさまでした。気をつけてお帰りください。")


class QrClockingTests(QrTestCase):
    def setUp(self):
        super().setUp()
        self.employee = self.make_employee("10001", last_name="佐藤", first_name="花")
        self.card, self.token = self.issue(self.employee)

    def test_unregistered_browser_clocks_in_then_out_without_login_session(self):
        response = self.scan(self.token)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        event = ClockEvent.objects.get(work_session__employee=self.employee)
        self.assertEqual(event.kind, ClockEvent.Kind.CLOCK_IN)
        self.assertEqual(event.method, ClockEvent.Method.QR)
        self.assertFalse(event.device_registered)
        self.assertIsNone(event.device_id)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertIn("no-store", response["Cache-Control"])

        # C05 は一度だけ表示し、再読み込みではログイン画面へ戻す。
        result = self.client.get(reverse("qrcards:result"))
        self.assertContains(result, "出勤を記録しました", count=1)
        # 本人確認のため氏名とあいさつを表示する。社員番号・QR の値は表示しない。
        self.assertContains(result, "佐藤 花<span class=\"qr-result__honorific\">さん</span>", html=False)
        self.assertContains(result, "本日もよろしくお願いいたします。")
        self.assertNotContains(result, "10001")
        self.assertNotContains(result, self.token)
        # 結果の受け渡し用の値（種別|時刻）を共通の通知欄に出さない。JavaScript 有効時は meta refresh を使わない。
        self.assertNotContains(result, "記録しました|")
        self.assertNotContains(result, "flash-messages")
        self.assertContains(result, '<noscript><meta http-equiv="refresh"')
        self.assertRedirects(
            self.client.get(reverse("qrcards:result")), reverse("accounts:login"),
            fetch_redirect_response=False,
        )

        self.age_events(self.employee)
        response = self.scan(self.token)
        self.assertTrue(response.json()["ok"], response.json())
        session = WorkSession.objects.get(employee=self.employee)
        self.assertEqual(session.status, WorkSession.Status.COMPLETED)

    def test_rejects_second_scan_within_sixty_seconds(self):
        self.assertTrue(self.scan(self.token).json()["ok"])
        response = self.scan(self.token)
        self.assertEqual(response.status_code, 400)
        self.assertIn("60秒以内", response.json()["message"])
        self.assertEqual(ClockEvent.objects.filter(work_session__employee=self.employee).count(), 1)

    def test_sixty_second_rule_includes_normal_clock_in(self):
        record_clock_action(employee_id=self.employee.pk, kind=ClockEvent.Kind.CLOCK_IN, operation_id=uuid.uuid4())
        response = self.scan(self.token)
        self.assertFalse(response.json()["ok"])
        self.assertEqual(ClockEvent.objects.filter(kind=ClockEvent.Kind.CLOCK_OUT).count(), 0)

    def test_resend_of_same_operation_returns_original_result(self):
        operation_id = self.open_scan()
        first = self.scan(self.token, operation_id)
        second = self.scan(self.token, operation_id)
        self.assertTrue(first.json()["ok"])
        self.assertTrue(second.json()["ok"])
        self.assertEqual(ClockEvent.objects.count(), 1)
        # 別のカードで同じ操作 ID を使うことはできない。
        other = self.make_employee("10002")
        _, other_token = self.issue(other)
        self.assertFalse(self.scan(other_token, operation_id).json()["ok"])

    def test_operation_is_bound_to_issuing_browser(self):
        operation_id = self.open_scan()
        other_client = self.client_class()
        other_client.get(reverse("qrcards:scan"))
        response = self.scan(self.token, operation_id, client=other_client)
        self.assertFalse(response.json()["ok"])
        self.assertEqual(ClockEvent.objects.count(), 0)

    def test_on_break_and_finished_day_are_not_recorded(self):
        record_clock_action(employee_id=self.employee.pk, kind=ClockEvent.Kind.CLOCK_IN, operation_id=uuid.uuid4())
        self.age_events(self.employee, 600)
        record_clock_action(employee_id=self.employee.pk, kind=ClockEvent.Kind.BREAK_START, operation_id=uuid.uuid4())
        response = self.scan(self.token)
        self.assertIn("休憩", response.json()["message"])

        other = self.make_employee("10003")
        _, other_token = self.issue(other)
        record_clock_action(employee_id=other.pk, kind=ClockEvent.Kind.CLOCK_IN, operation_id=uuid.uuid4())
        self.age_events(other, 600)
        record_clock_action(employee_id=other.pk, kind=ClockEvent.Kind.CLOCK_OUT, operation_id=uuid.uuid4())
        self.age_events(other, 120)
        response = self.scan(other_token)
        self.assertIn("記録済み", response.json()["message"])
        self.assertEqual(ClockEvent.objects.filter(method=ClockEvent.Method.QR).count(), 0)

    def test_initial_password_inactive_and_revoked_cards_are_rejected(self):
        Employee.objects.filter(pk=self.employee.pk).update(must_change_password=True)
        self.assertIn("初回のパスワード変更", self.scan(self.token).json()["message"])
        Employee.objects.filter(pk=self.employee.pk).update(must_change_password=False)

        qr_services.revoke_card(self.employee, actor=None, reason="紛失")
        self.assertFalse(self.scan(self.token).json()["ok"])
        self.assertEqual(ClockEvent.objects.count(), 0)

    def test_reissue_rejects_old_card(self):
        new_card = qr_services.reissue_card(self.employee, actor=None, reason="破損")
        self.assertFalse(self.scan(self.token).json()["ok"])
        response = self.scan(qr_services.card_token(new_card))
        self.assertTrue(response.json()["ok"])
        self.assertEqual(QrCard.objects.filter(employee=self.employee, status="active").count(), 1)

    def test_failures_lock_the_browser_for_a_while(self):
        for _ in range(5):
            self.scan("KQR1-" + "x" * 40)
        response = self.scan(self.token)
        self.assertIn("しばらく", response.json()["message"])
        self.assertEqual(ClockEvent.objects.count(), 0)

    def test_retired_employee_card_expires_after_leave_date(self):
        info = self.employee.employment_info
        info.leave_date = timezone.localdate() - timedelta(days=1)
        info.save()
        self.assertFalse(self.scan(self.token).json()["ok"])
        self.card.refresh_from_db()
        self.assertEqual(self.card.status, QrCard.Status.REVOKED)
        with self.assertRaises(qr_services.QrCardError):
            qr_services.reissue_card(self.employee, actor=None, reason="再発行")

    def test_normal_login_expires_pending_qr_operation(self):
        operation_id = self.open_scan()
        self.client.post(reverse("accounts:login"), {"username": "10001", "password": PASSWORD})
        self.client.post(reverse("accounts:logout"))
        response = self.scan(self.token, operation_id)
        self.assertFalse(response.json()["ok"])
        self.assertEqual(ClockEvent.objects.count(), 0)

    def test_logged_in_user_cannot_use_qr_endpoints(self):
        self.client.force_login(self.employee)
        response = self.client.post(
            reverse("qrcards:submit"), {"operation_id": "x", "qr_value": self.token}, HTTP_X_QR_MODE="fetch",
        )
        self.assertEqual(response.status_code, 403)

    def test_suspension_after_restore_until_ledger_is_applied(self):
        qr_services.revoke_card(self.employee, actor=None, reason="紛失")
        ledger.sync_revocations()
        # バックアップからの復元で失効が巻き戻った状態を作る。
        QrCard.objects.filter(pk=self.card.pk).update(status=QrCard.Status.ACTIVE, revoked_at=None)
        self.assertTrue(qr_services.service_suspended())
        response = self.client.get(reverse("qrcards:scan"))
        self.assertTrue(response.context["blocked_message"])

        result = ledger.apply_to_database()
        self.assertEqual(result["cards"], 1)
        self.assertEqual(qr_services.service_suspended(), "")
        self.card.refresh_from_db()
        self.assertEqual(self.card.status, QrCard.Status.REVOKED)

    def test_audit_does_not_contain_qr_value(self):
        self.scan(self.token)
        for log in AuditLog.objects.filter(action=AuditLog.Action.QR_CLOCK):
            self.assertNotIn(self.token, str(log.details) + str(log.after_data) + log.reason)


class QrDeviceTests(QrTestCase):
    def setUp(self):
        super().setUp()
        self.owner = self.make_employee("20001")
        self.other = self.make_employee("20002")
        _, self.owner_token = self.issue(self.owner)
        _, self.other_token = self.issue(self.other)

    def activate(self, kind, assigned=None, client=None):
        device, code = devices.register_device(
            actor=None, name="受付 PC", kind=kind, assigned_employee=assigned, reason="設置",
        )
        client = client or self.client
        response = client.post(reverse("qrcards:device_setup"), {"setup_code": code})
        self.assertEqual(response.status_code, 200)
        device.refresh_from_db()
        self.assertEqual(device.status, ClockDevice.Status.ACTIVE)
        return device, code

    def test_dedicated_pc_accepts_only_assigned_employee(self):
        device, _ = self.activate(ClockDevice.Kind.DEDICATED, assigned=self.owner)
        self.assertFalse(self.scan(self.other_token).json()["ok"])
        self.assertTrue(self.scan(self.owner_token).json()["ok"])
        event = ClockEvent.objects.get()
        self.assertTrue(event.device_registered)
        self.assertEqual(event.device_id, device.pk)

    def test_setup_code_cannot_be_reused(self):
        _, code = self.activate(ClockDevice.Kind.SHARED)
        response = self.client_class().post(reverse("qrcards:device_setup"), {"setup_code": code})
        self.assertEqual(response.status_code, 400)

    def test_shared_entry_requires_registered_shared_browser(self):
        response = self.client.get(reverse("qrcards:shared_scan"))
        self.assertTrue(response.context["blocked_message"])
        self.assertEqual(response.context["operation_id"], "")
        self.activate(ClockDevice.Kind.SHARED)
        self.assertTrue(self.scan(self.other_token, self.open_scan(url_name="qrcards:shared_scan")).json()["ok"])

    def test_disabled_device_rejects_pending_request_and_normal_login(self):
        device, _ = self.activate(ClockDevice.Kind.SHARED)
        operation_id = self.open_scan()
        self.assertTrue(devices.disable_device(device, actor=None, reason="交換"))
        self.assertFalse(self.scan(self.owner_token, operation_id).json()["ok"])
        self.assertEqual(ClockEvent.objects.count(), 0)
        # 無効化された共用端末では通常認証も止める。
        response = self.client.post(reverse("accounts:login"), {"username": "20001", "password": PASSWORD})
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertContains(response, "共用端末の登録は無効", status_code=200)
        self.assertIn(str(device.pk), ledger.read_ledger()["devices"])

    def test_reassign_invalidates_old_browser_and_accepts_new_assignee(self):
        device, _ = self.activate(ClockDevice.Kind.DEDICATED, assigned=self.owner)
        old_operation = self.open_scan()
        device, code = devices.reassign_device(device, actor=None, assigned_employee=self.other, reason="異動")
        self.assertFalse(self.scan(self.owner_token, old_operation).json()["ok"])
        new_client = self.client_class()
        new_client.post(reverse("qrcards:device_setup"), {"setup_code": code})
        self.assertFalse(self.scan(self.owner_token, client=new_client).json()["ok"])
        self.assertTrue(self.scan(self.other_token, client=new_client).json()["ok"])

    def test_shared_browser_login_page_hides_saved_login(self):
        self.activate(ClockDevice.Kind.SHARED)
        response = self.client.get(reverse("accounts:login"))
        self.assertNotContains(response, 'name="remember_login"')
        self.assertContains(response, reverse("qrcards:shared_scan"))


class QrCardIssueTests(QrTestCase):
    def test_initial_issue_is_idempotent_and_skips_technical_accounts(self):
        employee = self.make_employee("30001")
        first, created = qr_services.ensure_initial_card(employee, actor=None)
        again, created_again = qr_services.ensure_initial_card(employee, actor=None)
        self.assertTrue(created)
        self.assertFalse(created_again)
        self.assertEqual(first.pk, again.pk)
        admin = Employee.objects.create_superuser(employee_number="99999", password=PASSWORD)
        self.assertIsNone(qr_services.try_initial_issue(admin, actor=None))

    def test_card_stores_only_hash_and_encrypted_token(self):
        employee = self.make_employee("30002")
        card, token = self.issue(employee)
        self.assertNotIn(token, card.token_encrypted)
        self.assertEqual(card.lookup_hash, crypto.lookup_hash(token))

    def test_deactivation_revokes_and_reactivation_issues_new_card(self):
        employee = self.make_employee("30003")
        card, _ = self.issue(employee)
        employee.is_active = False
        employee.save()
        card.refresh_from_db()
        self.assertEqual(card.status, QrCard.Status.REVOKED)
        with self.captureOnCommitCallbacks(execute=True):
            employee.is_active = True
            employee.save()
        active = qr_services.active_card(employee)
        self.assertIsNotNone(active)
        self.assertNotEqual(active.pk, card.pk)

    def test_migration_command_issues_once_and_skips_inactive_and_retired(self):
        active = self.make_employee("30004", is_business_admin=True)
        inactive = self.make_employee("30005", is_active=False)
        retired = self.make_employee("30006")
        info = retired.employment_info
        info.leave_date = timezone.localdate() - timedelta(days=3)
        info.save()
        call_command("qr_cards", "issue-missing", stdout=io.StringIO())
        call_command("qr_cards", "issue-missing", stdout=io.StringIO())
        self.assertEqual(QrCard.objects.filter(employee=active).count(), 1)
        self.assertFalse(QrCard.objects.filter(employee=inactive).exists())
        self.assertFalse(QrCard.objects.filter(employee=retired).exists())

    def test_eligibility_statuses(self):
        employee = self.make_employee("30007")
        self.assertEqual(qr_services.eligibility(employee).status, qr_services.ACTION_NEEDED)
        self.issue(employee)
        self.assertEqual(qr_services.eligibility(employee).status, qr_services.AVAILABLE)
        Employee.objects.filter(pk=employee.pk).update(must_change_password=True)
        employee.refresh_from_db()
        self.assertEqual(qr_services.eligibility(employee).status, qr_services.ACTION_NEEDED)
        future = self.make_employee("30008", hire_date=timezone.localdate() + timedelta(days=10))
        self.assertEqual(qr_services.eligibility(future).status, qr_services.NOT_APPLICABLE)


@override_settings(OPERATIONS_STAFF_NUMBERS=["40001"])
class QrCardManagementTests(QrTestCase):
    def setUp(self):
        super().setUp()
        self.ops = self.make_employee("40001", is_business_admin=True)
        self.manager = self.make_employee("40002", is_business_admin=True)
        self.approver = self.make_employee("40003", is_business_admin=True)
        self.employee = self.make_employee("40004")
        self.card, _ = self.issue(self.employee)

    def image_url(self, employee, card):
        return reverse("management:qr_card_image", args=[employee.pk]) + f"?card={card.pk}"

    def test_image_requires_business_admin(self):
        url = self.image_url(self.employee, self.card)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.client.force_login(self.employee)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.manager)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/png")
        self.assertIn("no-store", response["Cache-Control"])
        self.assertTrue(AuditLog.objects.filter(action=AuditLog.Action.QR_CARD_VIEW).exists())

    def test_revoked_card_image_is_not_returned(self):
        self.client.force_login(self.manager)
        old_url = self.image_url(self.employee, self.card)
        response = self.client.post(
            reverse("management:qr_card_action", args=[self.employee.pk]),
            {"action": "reissue", "reason": "紛失", "confirm": "1"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.get(old_url).status_code, 404)

    def test_manual_action_requires_reason_and_confirmation(self):
        self.client.force_login(self.manager)
        url = reverse("management:qr_card_action", args=[self.employee.pk])
        self.client.post(url, {"action": "revoke", "reason": "", "confirm": "1"})
        self.client.post(url, {"action": "revoke", "reason": "紛失"})
        self.card.refresh_from_db()
        self.assertEqual(self.card.status, QrCard.Status.ACTIVE)
        self.client.post(url, {"action": "revoke", "reason": "紛失", "confirm": "1"})
        self.card.refresh_from_db()
        self.assertEqual(self.card.status, QrCard.Status.REVOKED)

    def test_admin_card_is_handled_by_business_admin_with_approval(self):
        """業務管理者のカードは、運用担当でない業務管理者でも、別の業務管理者の承認があれば扱える。"""
        admin_card, _ = self.issue(self.manager)
        url = self.image_url(self.manager, admin_card)
        # 40003 は運用担当（OPERATIONS_STAFF_NUMBERS）ではない業務管理者。
        self.client.force_login(self.approver)
        self.assertEqual(self.client.get(url).status_code, 403)
        page = self.client.get(reverse("management:qr_card", args=[self.manager.pk]))
        self.assertContains(page, "承認者の社員番号")
        self.assertNotContains(page, "運用担当に依頼")

        approve = reverse("management:qr_card_approve", args=[self.manager.pk])
        # 対象者本人・操作する本人は承認者になれない。
        for number in ("40002", "40003"):
            self.client.post(approve, {"approver_number": number, "approver_password": PASSWORD, "reason": "手渡し"})
            self.assertEqual(self.client.get(url).status_code, 403)
        self.client.post(approve, {"approver_number": "40001", "approver_password": PASSWORD, "reason": "手渡し"})
        self.assertEqual(self.client.get(url).status_code, 200)
        log = AuditLog.objects.filter(action=AuditLog.Action.QR_CARD_VIEW).latest("pk")
        self.assertEqual(log.details["approver_id"], self.ops.pk)

        # 承認後は再発行もできる（発行元は「承認を得た業務管理者による発行」）。
        self.client.post(reverse("management:qr_card_action", args=[self.manager.pk]),
                         {"action": "reissue", "reason": "紛失", "confirm": "1"})
        admin_card.refresh_from_db()
        self.assertEqual(admin_card.status, QrCard.Status.REVOKED)

    def test_general_employee_card_needs_no_approval(self):
        self.client.force_login(self.approver)
        self.assertEqual(self.client.get(self.image_url(self.employee, self.card)).status_code, 200)

    def test_device_management_requires_operations_staff_and_reauth(self):
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(reverse("management:device_list")).status_code, 200)
        self.assertEqual(self.client.get(reverse("management:device_register")).status_code, 403)

        self.client.force_login(self.ops)
        data = {"name": "受付", "kind": "shared", "reason": "設置", "password": "wrong"}
        response = self.client.post(reverse("management:device_register"), data)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(ClockDevice.objects.exists())
        data["password"] = PASSWORD
        response = self.client.post(reverse("management:device_register"), data)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(ClockDevice.objects.get().status, ClockDevice.Status.PENDING)
        self.assertIn("no-store", response["Cache-Control"])

    def test_a03_qr_column_and_filter(self):
        self.make_employee("40005")
        self.client.force_login(self.manager)
        response = self.client.get(reverse("management:employees"), {"qr": "action_needed"})
        self.assertContains(response, "40005")
        self.assertNotContains(response, "40004")
        self.assertNotContains(response, qr_services.card_token(self.card))


class QrScanOperationExpiryTests(QrTestCase):
    def test_expired_operation_is_rejected(self):
        employee = self.make_employee("50001")
        _, token = self.issue(employee)
        operation_id = self.open_scan()
        QrScanOperation.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertFalse(self.scan(token, operation_id).json()["ok"])
        self.assertEqual(ClockEvent.objects.count(), 0)
