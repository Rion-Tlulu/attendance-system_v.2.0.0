"""社員証QRコード打刻の受入条件（要件定義書 22章 T23）。"""

import json
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from io import StringIO
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import close_old_connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from attendance.models import ClockEvent, WorkSession
from attendance.services import record_clock_action
from auditlog.models import AuditLog
from management.models import Department

from . import keys, preservation, services, terminals
from .models import ClockTerminal, EmployeeQrCard, QrOperation, QrSystemState

Employee = get_user_model()
PASSWORD = "QrTest_2026!Password"
NOON = timezone.make_aware(datetime.combine(timezone.localdate(), time(12)))


def minutes_later(minutes):
    """同じ日の、少し後の時刻で処理する（60秒以内の連続読み取り防止を過ぎた状態）。"""
    return patch("django.utils.timezone.now", return_value=NOON + timedelta(minutes=minutes))


class QrFixture:
    """社員・業務管理者（運用担当）・共用PCを用意する。鍵と失効記録は一時フォルダーに置く。"""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        override = override_settings(
            QR_CARD_KEY_PATH=root / "key.json", QR_REVOCATION_LEDGER_PATH=root / "revoked.json",
            OPERATIONS_EMPLOYEE_NUMBERS=frozenset({"10001"}),
        )
        override.enable()
        self.addCleanup(override.disable)
        keys.create_key_file()
        self.admin = self.create("10001", is_business_admin=True)
        self.employee = self.create("20001")
        self.other = self.create("20002")
        self.terminal = self.create_terminal()

    def create(self, number, **extra):
        return Employee.objects.create_user(
            number, PASSWORD, last_name="試験", first_name=number, hire_date=date(2026, 4, 1), **extra,
        )

    def create_terminal(self, kind="shared", employee=None):
        terminal, self.setup_code = terminals.create_terminal(
            actor=self.admin, terminal_id=uuid.uuid4(), name="受付PC", kind=kind,
            assigned_employee=employee, reason="試験",
        )
        return terminal

    def activate(self):
        """設定コードで、テスト用のブラウザーを端末として登録する。"""
        response = self.client.post(reverse("qrclock:setup"), {"code": self.setup_code})
        self.assertRedirects(response, reverse("accounts:login"))
        self.terminal.refresh_from_db()

    def issue(self, employee):
        """(社員証, QRコードの中身)。中身は画像を読み取った場合と同じ文字列。"""
        card, _ = services.issue_card(employee_id=employee.pk, actor=self.admin, reason="試験")
        return card, services.QR_PREFIX + keys.decrypt(card.key_id, card.token_encrypted)

    def punch(self, code, operation=None, terminal=None):
        terminal = terminal or self.terminal
        terminal.refresh_from_db()
        operation = operation or services.start_operation(terminal)
        return services.punch(terminal_id=terminal.pk, operation_id=operation.pk, code=code)


class QrPunchTests(QrFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.activate()
        _, self.code = self.issue(self.employee)

    def test_first_read_clocks_in_and_next_read_clocks_out(self):
        with minutes_later(0):
            result = self.punch(self.code)
        self.assertEqual(result.kind_label, "出勤")
        self.assertEqual(
            result.greeting, "試験 20001さん。おはようございます。本日もよろしくお願いいたします。",
        )
        event = ClockEvent.objects.get()
        self.assertEqual((event.source, event.terminal), ("qr", self.terminal))
        with minutes_later(5):
            result = self.punch(self.code)
        self.assertEqual(result.kind_label, "退勤")
        self.assertEqual(
            result.greeting, "試験 20001さん。お疲れさまでした。次回もよろしくお願いいたします。",
        )
        self.assertEqual(WorkSession.objects.get().status, WorkSession.Status.COMPLETED)
        with minutes_later(10):
            self.assertFalse(self.punch(self.code).ok)
        self.assertEqual(ClockEvent.objects.count(), 2)

    def test_second_read_within_60_seconds_is_not_turned_into_clock_out(self):
        self.assertTrue(self.punch(self.code).ok)
        self.assertFalse(self.punch(self.code).ok)
        self.assertEqual(ClockEvent.objects.count(), 1)

    def test_resend_returns_first_result_only_for_same_card(self):
        operation = services.start_operation(self.terminal)
        first = self.punch(self.code, operation)
        again = self.punch(self.code, operation)
        self.assertEqual(first.recorded_at, again.recorded_at)
        _, other_code = self.issue(self.other)
        self.assertFalse(self.punch(other_code, operation).ok)
        self.assertEqual(ClockEvent.objects.count(), 1)

    def test_break_is_not_ended_by_qr(self):
        for minutes, kind in enumerate(("clock_in", "break_start")):
            with minutes_later(minutes):
                record_clock_action(employee_id=self.employee.pk, kind=kind, operation_id=uuid.uuid4())
        with minutes_later(5):
            self.assertIn("休憩", self.punch(self.code).message)
        self.assertEqual(ClockEvent.objects.count(), 2)

    def test_expired_operation_and_login_by_another_user_invalidate_old_screen(self):
        expired = services.start_operation(self.terminal)
        QrOperation.objects.filter(pk=expired.pk).update(expires_at=timezone.now())
        self.assertFalse(self.punch(self.code, expired).ok)
        old = services.start_operation(self.terminal)
        self.client.post(reverse("accounts:login"), {"username": "20002", "password": PASSWORD})
        self.assertIn("_auth_user_id", self.client.session)
        self.assertFalse(self.punch(self.code, old).ok)
        self.assertFalse(ClockEvent.objects.exists())

    def test_revoked_card_inactive_employee_and_unknown_code_are_rejected_alike(self):
        card, other_code = self.issue(self.other)
        with self.captureOnCommitCallbacks(execute=True):
            services.revoke_card(card, actor=self.admin, reason="紛失")
        unknown = services.QR_PREFIX + "A" * 43
        self.assertEqual(self.punch(other_code).message, self.punch(unknown).message)
        self.employee.is_active = False
        with self.captureOnCommitCallbacks(execute=True):
            self.employee.save()
        self.assertFalse(self.punch(self.code).ok)
        self.assertFalse(ClockEvent.objects.exists())

    def test_repeated_failures_lock_the_terminal(self):
        for _ in range(services.FAILURE_LIMIT):
            self.punch("https://example.com/")
        self.assertEqual(self.punch(self.code).message, services.LOCKED_MESSAGE)

    def test_dedicated_terminal_accepts_only_assigned_employee(self):
        terminal = self.create_terminal("dedicated", self.other)
        ClockTerminal.objects.filter(pk=terminal.pk).update(status=ClockTerminal.Status.ACTIVE)
        self.assertFalse(self.punch(self.code, terminal=terminal).ok)
        _, other_code = self.issue(self.other)
        self.assertTrue(self.punch(other_code, terminal=terminal).ok)

    def test_browser_flow_does_not_log_in_the_employee(self):
        page = self.client.get(reverse("qrclock:scan"))
        self.assertContains(page, "data-qr-scan")
        response = self.client.post(reverse("qrclock:punch"), {
            "operation_id": page.context["operation"].pk, "code": self.code,
        })
        self.assertEqual(response.json()["kind"], "出勤")
        self.assertEqual(response.json()["employee_number"], "20001")
        self.assertEqual(response.json()["employee_name"], "試験 20001")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_secret_is_not_kept_in_audit_log(self):
        self.punch(self.code)
        self.punch(self.code)
        secret = self.code.removeprefix(services.QR_PREFIX)
        for log in AuditLog.objects.all():
            self.assertNotIn(secret, json.dumps([log.before_data, log.after_data, log.details, log.reason]))


class QrTerminalTests(QrFixture, TestCase):
    def test_any_pc_can_scan_without_registration_by_default(self):
        _, code = self.issue(self.employee)
        _, other_code = self.issue(self.other)
        for value in (code, other_code):
            page = self.client.get(reverse("qrclock:scan"))
            response = self.client.post(reverse("qrclock:punch"), {
                "operation_id": page.context["operation"].pk, "code": value,
            })
            self.assertTrue(response.json()["ok"], response.json())
        # 同じブラウザーは1台のまま。ログイン画面の扱い（保存機能など）は変わらない。
        terminal = ClockTerminal.objects.get(kind=ClockTerminal.Kind.OPEN)
        self.assertContains(self.client.get(reverse("accounts:login")), "remember-login-help")
        # 無効にしたPCは、使えないままにする。
        terminals.disable_terminal(actor=self.admin, terminal_id=terminal.pk, reason="試験")
        self.client.get(reverse("accounts:login"))
        self.assertNotContains(self.client.get(reverse("qrclock:scan")), "data-qr-scan")

    @override_settings(QR_REQUIRE_TERMINAL_REGISTRATION=True)
    def test_login_page_links_to_qr_and_unregistered_browser_cannot_scan(self):
        self.assertContains(self.client.get(reverse("accounts:login")), "QRコード打刻はこちら")
        self.assertNotContains(self.client.get(reverse("qrclock:scan")), "data-qr-scan")
        self.assertFalse(self.client.post(reverse("qrclock:punch")).json()["ok"])

    def test_setup_code_works_once(self):
        self.activate()
        response = self.client_class().post(reverse("qrclock:setup"), {"code": self.setup_code})
        self.assertContains(response, "設定コードが正しくない")

    @override_settings(QR_REQUIRE_TERMINAL_REGISTRATION=True)
    def test_operator_registers_this_pc_from_scan_page(self):
        """QR画面の案内からログインし、このPCを登録して、すぐQR打刻を使える。"""
        create = reverse("management:terminal_create")
        self.assertContains(self.client.get(reverse("qrclock:scan")), create)
        login = self.client.get(create).url
        response = self.client.post(login, {
            "username": "10001", "password": PASSWORD, "next": create,
        })
        self.assertRedirects(response, create)
        response = self.client.post(create, {
            "terminal_id": str(uuid.uuid4()), "name": "共用PC", "kind": "shared",
            "reason": "試験", "current_password": PASSWORD,
        })
        self.assertContains(response, "このPCを打刻端末にする")
        code = response.content.decode().split('name="code" value="')[1].split('"')[0]
        response = self.client.post(reverse("qrclock:setup"), {"code": code})
        self.assertRedirects(response, reverse("accounts:login"))
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertContains(self.client.get(reverse("qrclock:scan")), "data-operation-id")

    def test_disabled_shared_terminal_blocks_login_and_ends_session(self):
        self.activate()
        login = {"username": "20001", "password": PASSWORD}
        self.client.post(reverse("accounts:login"), login)
        self.assertEqual(self.client.get(reverse("attendance:home")).status_code, 200)
        terminals.disable_terminal(actor=self.admin, terminal_id=self.terminal.pk, reason="故障")
        self.assertEqual(self.client.get(reverse("attendance:home")).status_code, 302)
        self.client.post(reverse("accounts:login"), login)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_shared_terminal_does_not_offer_saved_login(self):
        self.activate()
        self.assertNotContains(self.client.get(reverse("accounts:login")), 'name="remember_login"')

    def test_only_operator_with_password_can_change_terminals(self):
        manager = self.create("30001", is_business_admin=True)
        url = reverse("management:terminal_action", args=[self.terminal.pk, "disable"])
        self.client.force_login(manager)
        self.assertEqual(self.client.get(reverse("management:terminal_list")).status_code, 200)
        self.assertEqual(self.client.post(url, {"reason": "x", "current_password": PASSWORD}).status_code, 403)
        self.client.force_login(self.admin)
        self.client.post(url, {"reason": "x", "current_password": "wrong"})
        self.terminal.refresh_from_db()
        self.assertEqual(self.terminal.status, ClockTerminal.Status.PENDING)
        self.client.post(url, {"reason": "x", "current_password": PASSWORD})
        self.terminal.refresh_from_db()
        self.assertEqual(self.terminal.status, ClockTerminal.Status.DISABLED)
        self.client.force_login(self.employee)
        self.assertEqual(self.client.get(reverse("management:terminal_list")).status_code, 403)

    def test_restored_old_database_stays_stopped_until_reconciled(self):
        self.activate()
        _, code = self.issue(self.employee)
        terminals.disable_terminal(actor=self.admin, terminal_id=self.terminal.pk, reason="紛失")
        # 無効化する前のバックアップに戻した状態
        ClockTerminal.objects.update(status=ClockTerminal.Status.ACTIVE, preserved_at=None)
        self.assertFalse(preservation.is_ready())
        self.assertFalse(self.punch(code).ok)
        call_command("reconcile_qr_restore", operator_number="10001", reason="復元", stdout=StringIO())
        self.terminal.refresh_from_db()
        self.assertEqual(self.terminal.status, ClockTerminal.Status.DISABLED)
        self.assertTrue(preservation.is_ready())

    def test_hold_set_by_backup_stops_qr(self):
        self.activate()
        QrSystemState.objects.update_or_create(pk=1, defaults={"on_hold": True})
        self.assertNotContains(self.client.get(reverse("qrclock:scan")), "data-qr-scan")


class QrCardTests(QrFixture, TestCase):
    def test_bulk_issue_skips_inactive_and_previously_revoked_and_is_repeatable(self):
        self.create("20003", is_active=False)
        card, _ = self.issue(self.other)
        with self.captureOnCommitCallbacks(execute=True):
            services.revoke_card(card, actor=self.admin, reason="紛失")
        for _ in range(2):
            call_command("issue_qr_cards", stdout=StringIO())
        active = EmployeeQrCard.objects.filter(status=EmployeeQrCard.Status.ACTIVE)
        self.assertEqual({item.employee for item in active}, {self.admin, self.employee})

    def test_manager_can_check_who_can_use_qr(self):
        """社員一覧の「QR打刻」が、実際に打刻できるかと一致する。"""
        self.activate()
        self.create("20003", must_change_password=True)
        call_command("issue_qr_cards", stdout=StringIO())
        with self.captureOnCommitCallbacks(execute=True):
            services.revoke_card(services.active_card(self.other), actor=self.admin, reason="紛失")
        self.client.force_login(self.admin)
        url = reverse("management:employees")

        def listed(qr):
            response = self.client.get(url, {"qr": qr})
            return {
                number for number in ("10001", "20001", "20002", "20003")
                if f"<td>{number}</td>" in response.content.decode()
            }

        self.assertEqual(listed("ready"), {"10001", "20001"})
        self.assertEqual(listed("blocked"), {"20002", "20003"})
        response = self.client.get(url)
        self.assertContains(response, "（社員証なし）")
        self.assertContains(response, "（パスワード未変更）")
        self.assertNotContains(response, "使用中の共用PCがありません")

    def test_new_employee_gets_card_and_registration_survives_missing_key(self):
        department = Department.objects.create(name="試験部", code=4)
        self.client.force_login(self.admin)

        def register(name):
            response = self.client.post(reverse("management:employee_create"), {
                "last_name": "新人", "first_name": name, "department_choice": department.pk,
                "hire_date": "2026-11-27", "operation_id": str(uuid.uuid4()),
            })
            self.assertTemplateUsed(response, "management/employee_created.html")
            return response, Employee.objects.get(last_name="新人", first_name=name)

        response, employee = register("一郎")
        self.assertIsNotNone(services.active_card(employee))
        self.assertContains(response, reverse("management:qr_card_download", args=[employee.pk]))

        Path(settings.QR_CARD_KEY_PATH).unlink()
        response, employee = register("二郎")
        self.assertIsNone(services.active_card(employee))
        self.assertContains(
            response, reverse("management:qr_card_action", args=[employee.pk, "issue"]),
        )

    def test_same_image_can_be_shown_again_and_reissue_revokes_old_card(self):
        old, _ = self.issue(self.employee)
        self.client.force_login(self.admin)
        url = reverse("management:qr_card_image", args=[self.employee.pk])
        first, second = self.client.get(url), self.client.get(url)
        self.assertEqual(first["Content-Type"], "image/png")
        self.assertEqual(first.content, second.content)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                reverse("management:qr_card_action", args=[self.employee.pk, "reissue"]),
                {"reason": "破損", "confirmed": "on", "card_id": old.pk},
            )
        old.refresh_from_db()
        self.assertEqual(old.status, EmployeeQrCard.Status.REVOKED)
        self.assertNotEqual(self.client.get(url).content, first.content)

    def test_manager_can_print_but_not_revoke_own_card(self):
        manager = self.create("10002", is_business_admin=True)
        for person in (self.admin, manager):
            self.issue(person)
            self.client.force_login(person)
            for name in ("qr_card_image", "qr_card_download", "qr_card_print"):
                response = self.client.get(reverse(f"management:{name}", args=[person.pk]))
                self.assertEqual(response.status_code, 200)
            revoke = reverse("management:qr_card_action", args=[person.pk, "revoke"])
            self.assertEqual(self.client.get(revoke).status_code, 403)
            detail = self.client.get(reverse("management:employee_edit", args=[person.pk]))
            self.assertContains(detail, reverse("management:qr_card_print", args=[person.pk]))
            self.assertNotContains(detail, revoke)
        # 運用担当でない業務管理者は、ほかの業務管理者の社員証を表示できない。
        other = reverse("management:qr_card_image", args=[self.admin.pk])
        self.assertEqual(self.client.get(other).status_code, 403)

    def test_employee_cannot_get_cards(self):
        self.issue(self.employee)
        self.client.force_login(self.employee)
        for name in ("image", "download", "print"):
            url = reverse(f"management:qr_card_{name}", args=[self.employee.pk])
            self.assertEqual(self.client.get(url).status_code, 403, name)

    def test_manager_screens_show_clock_method(self):
        self.activate()
        _, code = self.issue(self.employee)
        self.punch(code)
        today = timezone.localdate()
        self.client.force_login(self.admin)
        page = self.client.get(reverse("management:attendance_list"), {"month": f"{today:%Y-%m}"})
        self.assertContains(page, "<td>QR</td>", html=True)
        page = self.client.get(
            reverse("management:employee_month", args=[self.employee.pk, today.year, today.month]),
        )
        self.assertContains(page, "<td>QR</td>", html=True)


class QrConcurrencyTests(QrFixture, TransactionTestCase):
    """SQLite の別接続から同時に読み取っても、打刻は1件だけ。"""

    def setUp(self):
        super().setUp()
        self.activate()
        _, self.code = self.issue(self.employee)

    def run_together(self, *functions):
        barrier = Barrier(len(functions))

        def run(function):
            close_old_connections()
            try:
                barrier.wait(timeout=15)
                return function()
            except Exception as exc:  # 結果として判定する
                return exc
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=len(functions)) as pool:
            futures = [pool.submit(run, function) for function in functions]
            return [future.result(timeout=60) for future in futures]

    def read(self, terminal):
        operation = services.start_operation(terminal)
        return lambda: services.punch(terminal_id=terminal.pk, operation_id=operation.pk, code=self.code)

    def test_two_terminals_read_the_same_card(self):
        second = self.create_terminal()
        ClockTerminal.objects.filter(pk=second.pk).update(status=ClockTerminal.Status.ACTIVE)
        second.refresh_from_db()
        results = self.run_together(self.read(self.terminal), self.read(second))
        self.assertEqual(sorted(item.ok for item in results), [False, True])
        self.assertEqual(ClockEvent.objects.get().kind, ClockEvent.Kind.CLOCK_IN)

    def test_qr_and_normal_clock_in_compete(self):
        self.run_together(self.read(self.terminal), lambda: record_clock_action(
            employee_id=self.employee.pk, kind="clock_in", operation_id=uuid.uuid4(),
        ))
        self.assertEqual(ClockEvent.objects.get().kind, ClockEvent.Kind.CLOCK_IN)

    def test_concurrent_issue_keeps_one_active_card(self):
        self.run_together(*[lambda: self.issue(self.other)] * 2)
        self.assertEqual(EmployeeQrCard.objects.filter(
            employee=self.other, status=EmployeeQrCard.Status.ACTIVE,
        ).count(), 1)

    def test_ledger_failure_keeps_terminal_disabled(self):
        with patch("qrclock.preservation._write_locked", side_effect=OSError):
            _, preserved = terminals.disable_terminal(
                actor=self.admin, terminal_id=self.terminal.pk, reason="故障",
            )
        self.assertFalse(preserved)
        self.terminal.refresh_from_db()
        self.assertEqual(self.terminal.status, ClockTerminal.Status.DISABLED)
        self.assertTrue(preservation.preserve_revocations())
