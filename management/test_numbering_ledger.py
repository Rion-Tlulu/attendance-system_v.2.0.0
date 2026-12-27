"""DB 外の番号保全記録とバックアップ復元時の停止条件のテスト（20章）。

旧 management/tests.py から分割（テスト内容は変更していない）。
"""

# DB外の番号保全記録

"""番号保全記録とバックアップ復元の停止条件。"""

import tempfile
import uuid
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError
from django.test import TestCase, override_settings
from django.urls import reverse

from auditlog.models import AuditLog
from management.models import Department, DepartmentRegistration, EmployeeNumberHistory
from management.numbering_ledger import (
    NumberingLedgerError, export_snapshot, read_snapshot, reconcile_pending,
    require_numbering_ready, reserve_pending, restore_departments, verify_snapshot,
)


class NumberingLedgerTests(TestCase):
    def setUp(self):
        Employee = get_user_model()
        self.manager = Employee.objects.create_user(
            employee_number="90001", password="TestPassword_2026!", is_business_admin=True,
        )
        self.department = Department.objects.create(name="新部署", code=3)
        self.operation_id = uuid.uuid4()
        self.registration = DepartmentRegistration.objects.create(
            department=self.department, actor=self.manager, operation_id=self.operation_id,
            name=self.department.name, code=self.department.code, is_active=True,
        )
        self.audit = AuditLog.objects.create(
            actor=self.manager, action=AuditLog.Action.DEPARTMENT_CREATE,
            target_model=Department._meta.label, target_id=str(self.department.pk),
            before_data={}, after_data={"name": "新部署", "code": 3, "is_active": True},
            details={"operation_id": str(self.operation_id)},
        )
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "numbering-ledger.json"
        export_snapshot(self.path)

    def test_tampered_or_missing_ledger_stops_issuance(self):
        with override_settings(NUMBERING_LEDGER_PATH=self.path), patch(
            "management.numbering_ledger._test_database", return_value=False
        ):
            require_numbering_ready()
            self.path.write_text("{}", encoding="utf-8")
            with self.assertRaises(ValidationError):
                require_numbering_ready()
            self.path.unlink()
            with self.assertRaises(ValidationError):
                require_numbering_ready()

    def test_restores_same_department_id_registration_and_a05_then_replay(self):
        department_id = self.department.pk
        self.audit.delete()
        self.registration.delete()
        self.department.delete()
        with self.assertRaises(NumberingLedgerError):
            verify_snapshot(self.path)
        restore_departments(path=self.path, actor=self.manager)
        verify_snapshot(self.path)
        self.assertEqual(Department.objects.get(pk=department_id).name, "新部署")
        self.assertEqual(DepartmentRegistration.objects.get(department_id=department_id).operation_id,
                         self.operation_id)
        self.assertEqual(AuditLog.objects.filter(action=AuditLog.Action.DEPARTMENT_CREATE).count(), 1)
        self.client.force_login(self.manager)
        create_form = self.client.get(reverse("management:employee_create"))
        self.assertContains(create_form, "新部署")
        response = self.client.post(reverse("management:department_create"), {
            "name": "新部署", "code": "3", "is_active": "on", "operation_id": str(self.operation_id),
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Department.objects.count(), 1)
        self.assertEqual(DepartmentRegistration.objects.count(), 1)

    def test_restores_old_number_history_after_department_transfer(self):
        new_department = Department.objects.create(name="異動先", code=4)
        employee = get_user_model().objects.create_user(
            employee_number="40001", password="TestPassword_2026!", department="異動先",
        )
        old_history = EmployeeNumberHistory.objects.create(
            employee=employee, department=self.department, employee_number="30001",
        )
        current_history = EmployeeNumberHistory.objects.create(
            employee=employee, department=new_department, employee_number="40001",
        )
        export_snapshot(self.path)
        old_history_id = old_history.pk
        old_history.delete()

        restore_departments(path=self.path, actor=self.manager)

        verify_snapshot(self.path)
        self.assertEqual(
            EmployeeNumberHistory.objects.get(pk=old_history_id).employee_number, "30001"
        )
        self.assertTrue(EmployeeNumberHistory.objects.filter(pk=current_history.pk).exists())

    def test_a07_updates_external_ledger_after_commit(self):
        self.client.force_login(self.manager)
        with override_settings(NUMBERING_LEDGER_PATH=self.path), patch(
            "management.numbering_ledger._test_database", return_value=False
        ):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(reverse("management:department_create"), {
                    "name": "第2部署", "code": "4", "is_active": "on",
                    "operation_id": str(uuid.uuid4()),
                })
            self.assertEqual(response.status_code, 302)
            verify_snapshot(self.path)
            self.assertEqual(len(verify_snapshot(self.path)["departments"]), 2)

    def test_unfinished_reservation_stops_new_numbering(self):
        with override_settings(NUMBERING_LEDGER_PATH=self.path), patch(
            "management.numbering_ledger._test_database", return_value=False
        ):
            reserve_pending(kind="department_create", value=4,
                            actor_id=self.manager.pk, operation_id=uuid.uuid4())
            self.assertEqual(read_snapshot(self.path)["pending"][0]["value"], "4")
            with self.assertRaises(ValidationError):
                require_numbering_ready()
            with self.assertRaisesRegex(NumberingLedgerError, "確定結果"):
                reconcile_pending(path=self.path, actor=self.manager, reason="復旧確認")

    def test_a07_audit_failure_rolls_back_pending_reservation(self):
        self.client.force_login(self.manager)
        with override_settings(NUMBERING_LEDGER_PATH=self.path), patch(
            "management.numbering_ledger._test_database", return_value=False
        ), patch("management.department_views.AuditLog.objects.create",
                 side_effect=IntegrityError("simulated audit failure")):
            response = self.client.post(reverse("management:department_create"), {
                "name": "第2部署", "code": "4", "is_active": "on",
                "operation_id": str(uuid.uuid4()),
            })
        self.assertEqual(response.status_code, 409)
        verify_snapshot(self.path)
        self.assertEqual(Department.objects.count(), 1)

    def test_committed_operation_with_pending_reservation_can_be_reconciled(self):
        self.client.force_login(self.manager)
        operation_id = uuid.uuid4()
        with override_settings(NUMBERING_LEDGER_PATH=self.path), patch(
            "management.numbering_ledger._test_database", return_value=False
        ), patch("management.department_views.sync_after_commit"):
            response = self.client.post(reverse("management:department_create"), {
                "name": "第2部署", "code": "4", "is_active": "on",
                "operation_id": str(operation_id),
            })
            self.assertEqual(response.status_code, 302)
            with self.assertRaises(ValidationError):
                require_numbering_ready()
            with self.captureOnCommitCallbacks(execute=True):
                reconcile_pending(path=self.path, actor=self.manager,
                                  reason="DBの登録結果と保全記録を照合して再開")
            verify_snapshot(self.path)
            self.assertTrue(AuditLog.objects.filter(
                target_model="NumberingLedger", reason="DBの登録結果と保全記録を照合して再開",
            ).exists())

    def test_committed_employee_number_with_pending_reservation_can_be_reconciled(self):
        self.client.force_login(self.manager)
        operation_id = uuid.uuid4()
        with override_settings(NUMBERING_LEDGER_PATH=self.path), patch(
            "management.numbering_ledger._test_database", return_value=False
        ), patch("management.employee_views.sync_after_commit"):
            response = self.client.post(reverse("management:employee_create"), {
                "first_name": "太郎", "last_name": "佐藤",
                "department_choice": str(self.department.pk),
                "hire_date": "2026-04-01", "operation_id": str(operation_id),
            })
            self.assertEqual(response.status_code, 200)
            self.assertTrue(EmployeeNumberHistory.objects.filter(
                employee_number="30001"
            ).exists())
            with self.assertRaises(ValidationError):
                require_numbering_ready()
            with self.captureOnCommitCallbacks(execute=True):
                reconcile_pending(path=self.path, actor=self.manager,
                                  reason="発行済み社員番号をDBと照合して再開")
            verify_snapshot(self.path)


class NumberingLedgerMismatchReportTests(TestCase):
    """照合に失敗した場合、照合コマンドが食い違いの内容と考えられる原因を表示する。"""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "ledger.json"
        self.department = Department.objects.create(name="秘密の部署名", code=1)
        export_snapshot(self.path)
        self.saved_bytes = self.path.read_bytes()

    def _verify(self):
        stderr = StringIO()
        with self.assertRaisesRegex(CommandError, "一致しません"):
            call_command("numbering_ledger", "verify", path=str(self.path), stderr=stderr)
        report = stderr.getvalue()
        # 部署名などの内容は表示せず、保全記録も書き換えない。
        self.assertNotIn("秘密の部署名", report)
        self.assertNotIn("別の名前", report)
        self.assertEqual(self.path.read_bytes(), self.saved_bytes)
        return report

    def test_older_database_is_reported(self):
        self.department.delete()
        report = self._verify()
        self.assertIn("保全記録だけ 1件", report)
        self.assertIn("DB が保全記録より古い", report)

    def test_older_ledger_is_reported(self):
        added = Department.objects.create(name="追加部署", code=2)
        report = self._verify()
        self.assertIn(f"DBだけ 1件（ID {added.pk}）", report)
        self.assertIn("保全記録が DB より古い", report)


class NumberingLedgerKeyRotationTests(TestCase):
    """秘密鍵を交換しても採番を止めない（SECRET_KEY_FALLBACKS と resign）。"""

    OLD_KEY = "old-secret-key-" + "a" * 50
    NEW_KEY = "new-secret-key-" + "b" * 50

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "ledger.json"
        Department.objects.create(name="総務部", code=1)
        with override_settings(SECRET_KEY=self.OLD_KEY):
            from management.numbering_ledger import export_snapshot
            export_snapshot(self.path)

    def test_new_key_alone_rejects_old_signature(self):
        from management.numbering_ledger import NumberingLedgerError, verify_snapshot
        with override_settings(SECRET_KEY=self.NEW_KEY, SECRET_KEY_FALLBACKS=[]):
            with self.assertRaisesMessage(NumberingLedgerError, "署名が一致しません"):
                verify_snapshot(self.path)

    def test_old_key_in_fallbacks_keeps_numbering_available(self):
        from management.numbering_ledger import verify_snapshot
        with override_settings(SECRET_KEY=self.NEW_KEY, SECRET_KEY_FALLBACKS=[self.OLD_KEY]):
            self.assertEqual(len(verify_snapshot(self.path)["departments"]), 1)

    def test_resign_rewrites_with_current_key_without_changing_content(self):
        from management.numbering_ledger import read_snapshot, resign_snapshot, verify_snapshot
        with override_settings(SECRET_KEY=self.NEW_KEY, SECRET_KEY_FALLBACKS=[self.OLD_KEY]):
            before = read_snapshot(self.path)
            resign_snapshot(self.path)
        # 古い鍵を外しても検証できる（現在の鍵で署名し直された）
        with override_settings(SECRET_KEY=self.NEW_KEY, SECRET_KEY_FALLBACKS=[]):
            self.assertEqual(verify_snapshot(self.path), before)
