"""部署登録（A07）と部署別の社員番号自動採番のテスト（20章・T18）。

旧 management/tests.py から分割（テスト内容は変更していない）。
"""

# 部署登録・社員番号

"""部署登録・部署別自動採番・部署コード再利用防止の受入テスト。"""

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
import uuid
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.db import IntegrityError, OperationalError, transaction
from django.test import TestCase
from django.core.management import call_command
from django.urls import reverse

from management.department_rules import (
    available_department_codes,
    normalize_department_name,
)
from management.numbering import next_employee_number
from auditlog.models import AuditLog
from management.models import (
    Department,
    DepartmentRegistration,
    EmployeeNumberHistory,
    EmploymentInfo,
    EmployeeNumberOperation,
)


class DepartmentRulesTests(TestCase):
    def test_normalize_department_name(self):
        self.assertEqual(normalize_department_name("  営業部  "), "営業部")
        with self.assertRaises(ValidationError):
            normalize_department_name("  ")
        with self.assertRaises(ValidationError):
            normalize_department_name("あ" * 101)

    def test_code_exhaustion_stops_only_new_departments(self):
        Employee = get_user_model()
        for code in range(2, 10):
            Employee.objects.create_user(
                employee_number=f"{code}0001", password="TestPassword_2026!",
            )
        department = Department.objects.create(name="既存部署", code=1)
        self.assertEqual(available_department_codes(), [])
        self.assertEqual(next_employee_number(department), "10001")

    def test_number_history_reserves_its_prefix(self):
        Employee = get_user_model()
        employee = Employee.objects.create_user(
            employee_number="91001", password="TestPassword_2026!"
        )
        department = Department.objects.create(name="旧開発部", code=6, is_active=False)
        EmployeeNumberHistory.objects.create(
            employee=employee, department=department, employee_number="60001"
        )
        self.assertNotIn(6, available_department_codes())

    def test_department_code_must_be_between_one_and_nine(self):
        for code in (0, 10):
            with self.subTest(code=code):
                department = Department(name=f"範囲外{code}", code=code)
                with self.assertRaises(ValidationError):
                    department.full_clean()

    def test_duplicate_department_code_is_rejected(self):
        Department.objects.create(name="営業部", code=1)
        with self.assertRaises(ValidationError):
            Department(name="総務部", code=1).full_clean()

    def test_database_rejects_duplicate_department_code(self):
        Department.objects.create(name="営業部", code=1)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Department.objects.create(name="総務部", code=1)


class LegacyNumberingMigrationTests(TestCase):
    def test_migration_preserves_old_numbers_and_is_repeatable(self):
        Employee = get_user_model()
        manager = Employee.objects.create_user(
            employee_number="90001", password="TestPassword_2026!",
            department="営業部", is_business_admin=True,
        )
        old = Employee.objects.create_user(
            employee_number="00999", password="TestPassword_2026!",
            department="開発部", is_active=False,
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mapping.json"
            path.write_text(json.dumps({"開発部": 1, "営業部": 2}), encoding="utf-8")
            options = {"mapping_file": str(path), "actor_number": manager.employee_number}
            call_command("migrate_legacy_numbering", dry_run=True, **options)
            self.assertFalse(Department.objects.exists())
            call_command("migrate_legacy_numbering", **options)
            call_command("migrate_legacy_numbering", **options)
        self.assertEqual(Department.objects.count(), 2)
        self.assertEqual(DepartmentRegistration.objects.count(), 2)
        self.assertEqual(EmployeeNumberHistory.objects.count(), 2)
        self.assertEqual(AuditLog.objects.filter(action=AuditLog.Action.DEPARTMENT_CREATE).count(), 2)
        self.assertEqual(EmployeeNumberHistory.objects.get(employee=old).department.code, 1)
        self.assertNotIn(9, available_department_codes())
        self.assertEqual(next_employee_number(Department.objects.get(code=2)), "20001")


class EmployeeDepartmentSelectionTests(TestCase):
    def setUp(self):
        Employee = get_user_model()
        self.manager = Employee.objects.create_user(
            employee_number="91001", password="TestPassword_2026!", is_business_admin=True
        )
        self.employee = Employee.objects.create_user(
            employee_number="91002", password="TestPassword_2026!"
        )
        self.department = Department.objects.create(
            name="ITソリューション部", code=3, is_active=True
        )
        self.client.force_login(self.manager)

    def test_employee_preview_does_not_issue_number_until_confirmed(self):
        data = {
            "first_name": "太郎", "last_name": "佐藤",
            "department_choice": str(self.department.pk),
            "hire_date": "2026-04-01", "operation_id": str(uuid.uuid4()),
        }
        response = self.client.post(reverse("management:employee_create"), {
            **data, "preview": "1",
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "社員登録内容の確認")
        self.assertContains(response, "30001")
        self.assertFalse(EmployeeNumberHistory.objects.exists())
        response = self.client.post(reverse("management:employee_create"), data)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(EmployeeNumberHistory.objects.get().employee_number, "30001")

    def test_employee_creation_saves_selected_department(self):
        response = self.client.post(
            reverse("management:employee_create"),
            {
                "first_name": "太郎",
                "last_name": "佐藤",
                "department_choice": str(self.department.pk),
                "hire_date": "2026-04-01",
            },
        )
        self.assertEqual(response.status_code, 200)
        Employee = get_user_model()
        created = Employee.objects.filter(employee_number="30001").first()
        self.assertIsNotNone(created, getattr(response.context.get("form"), "errors", None) if response.context else None)
        self.assertEqual(created.department, "ITソリューション部")
        self.assertEqual(EmploymentInfo.objects.get(employee=created).department, "ITソリューション部")
        self.assertTrue(EmployeeNumberHistory.objects.filter(
            employee=created, department=self.department, employee_number="30001"
        ).exists())

    def test_create_replay_does_not_issue_second_number_or_password(self):
        data = {
            "first_name": "太郎", "last_name": "佐藤",
            "department_choice": str(self.department.pk),
            "hire_date": "2026-04-01", "operation_id": str(uuid.uuid4()),
        }
        url = reverse("management:employee_create")
        first = self.client.post(url, data)
        self.assertEqual(first.status_code, 200)
        replay = self.client.post(url, data)
        self.assertEqual(replay.status_code, 302)
        self.assertEqual(EmployeeNumberHistory.objects.filter(department=self.department).count(), 1)
        self.assertEqual(EmployeeNumberOperation.objects.filter(kind="create").count(), 1)
        different = self.client.post(url, {**data, "first_name": "次郎"})
        self.assertEqual(different.status_code, 409)

    def test_department_transfer_keeps_old_number_in_history(self):
        url = reverse("management:employee_edit", args=[self.employee.pk])
        state = self.client.get(url).context["edit_state"]
        response = self.client.post(
            url,
            {
                "first_name": "更新", "last_name": "社員",
                "department_choice": str(self.department.pk),
                "is_active": "on", "change_reason": "部署異動",
                "edit_state": state,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.employee_number, "30001")
        self.assertTrue(EmployeeNumberHistory.objects.filter(employee_number="91002").exists())
        self.assertTrue(EmployeeNumberHistory.objects.filter(employee_number="30001").exists())
        self.client.logout()
        login_url = reverse("accounts:login")
        old_login = self.client.post(login_url, {
            "username": "91002", "password": "TestPassword_2026!"
        })
        self.assertEqual(old_login.status_code, 200)
        new_login = self.client.post(login_url, {
            "username": "30001", "password": "TestPassword_2026!"
        })
        self.assertEqual(new_login.status_code, 302)

    def test_candidate_api_and_number_limit(self):
        candidate_url = reverse("management:employee_number_candidate")
        response = self.client.get(candidate_url, {"department": self.department.pk})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["number"], "30001")
        EmployeeNumberHistory.objects.create(
            employee=self.employee, department=self.department, employee_number="39999"
        )
        response = self.client.get(candidate_url, {"department": self.department.pk})
        self.assertEqual(response.status_code, 400)
        self.assertIn("上限", response.json()["error"])
        create = self.client.post(reverse("management:employee_create"), {
            "first_name": "花子", "last_name": "山田",
            "department_choice": str(self.department.pk), "hire_date": "2026-04-01",
        })
        self.assertContains(create, "上限")
        self.assertFalse(get_user_model().objects.filter(employee_number__startswith="3").exists())

    def test_inactive_department_cannot_be_selected_for_new_employee(self):
        self.department.is_active = False
        self.department.save(update_fields=["is_active"])
        response = self.client.post(
            reverse("management:employee_create"),
            {
                "first_name": "太郎",
                "last_name": "佐藤",
                "department_choice": str(self.department.pk),
                "hire_date": "2026-04-01",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(get_user_model().objects.filter(employee_number="30001").exists())
        self.assertTrue(response.context["form"].errors)

    def test_stale_employee_edit_is_rejected(self):
        url = reverse("management:employee_edit", args=[self.employee.pk])
        state = self.client.get(url).context["edit_state"]
        get_user_model().objects.filter(pk=self.employee.pk).update(first_name="別の更新")
        response = self.client.post(url, {
            "first_name": "古い入力", "last_name": "社員",
            "department_choice": str(self.department.pk),
            "is_active": "on", "change_reason": "部署異動",
            "edit_state": state,
        })
        self.assertContains(response, "別の操作で変更", status_code=200)
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.first_name, "別の更新")
        self.assertEqual(self.employee.employee_number, "91002")


class DepartmentManagementAcceptanceTests(TestCase):
    def setUp(self):
        Employee = get_user_model()
        self.manager = Employee.objects.create_user(
            employee_number="91011", password="TestPassword_2026!", is_business_admin=True
        )
        self.employee = Employee.objects.create_user(
            employee_number="91012", password="TestPassword_2026!"
        )
        self.client.force_login(self.manager)
        self.create_url = reverse("management:department_create")

    def create_data(self, operation_id=None, **changes):
        data = {
            "name": "営業部",
            "code": "1",
            "is_active": "on",
            "operation_id": str(operation_id or uuid.uuid4()),
        }
        data.update(changes)
        return data

    def test_department_preview_does_not_register_until_confirmed(self):
        data = self.create_data()
        response = self.client.post(self.create_url, {**data, "preview": "1"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "部署登録内容の確認")
        self.assertFalse(Department.objects.exists())
        response = self.client.post(self.create_url, data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Department.objects.get().name, "営業部")

    def test_create_writes_one_audit_and_replay_does_not_duplicate_it(self):
        data = self.create_data(name="  営業部  ")
        first_response = self.client.post(self.create_url, data)
        self.assertEqual(first_response.status_code, 302)
        department = Department.objects.get(code=1)
        self.assertEqual(first_response.url, reverse(
            "management:department_registration_result",
            args=[data["operation_id"]],
        ))
        result = self.client.get(first_response.url)
        self.assertContains(result, f"<dd>{department.pk}</dd>", html=True)
        self.assertContains(result, "営業部")
        registration = DepartmentRegistration.objects.get(department=department)
        self.assertEqual(registration.name, "営業部")
        self.assertTrue(registration.is_active)
        audit = AuditLog.objects.get(action=AuditLog.Action.DEPARTMENT_CREATE)
        self.assertEqual(audit.actor, self.manager)
        self.assertEqual(audit.target_id, str(department.pk))
        self.assertEqual(audit.before_data, {})
        self.assertEqual(
            audit.after_data, {"name": "営業部", "code": 1, "is_active": True}
        )
        self.assertEqual(audit.details["operation_id"], data["operation_id"])

        replay = self.client.post(self.create_url, data)
        self.assertEqual(replay.status_code, 302)
        self.assertEqual(replay.url, first_response.url)
        self.assertEqual(Department.objects.count(), 1)
        self.assertEqual(DepartmentRegistration.objects.count(), 1)
        self.assertEqual(AuditLog.objects.filter(action=AuditLog.Action.DEPARTMENT_CREATE).count(), 1)

    def test_reused_operation_with_changed_name_code_or_status_is_rejected(self):
        data = self.create_data()
        self.assertEqual(self.client.post(self.create_url, data).status_code, 302)
        for changes in ({"name": "総務部"}, {"code": "2"}, {"is_active": ""}):
            with self.subTest(changes=changes):
                response = self.client.post(self.create_url, {**data, **changes})
                self.assertEqual(response.status_code, 409)
                self.assertContains(response, "同じ操作IDで異なる内容", status_code=409)
        self.assertEqual(Department.objects.count(), 1)
        self.assertEqual(AuditLog.objects.filter(action=AuditLog.Action.DEPARTMENT_CREATE).count(), 1)

    def test_edit_audits_changes_and_rejects_submitted_code_change(self):
        department = Department.objects.create(name="営業部", code=1)
        url = reverse("management:department_edit", args=[department.pk])
        response = self.client.post(url, {"name": "総務部", "is_active": ""})
        self.assertEqual(response.status_code, 302)
        department.refresh_from_db()
        self.assertEqual((department.name, department.code, department.is_active), ("総務部", 1, False))
        audit = AuditLog.objects.get(action=AuditLog.Action.DEPARTMENT_UPDATE)
        self.assertEqual(audit.actor, self.manager)
        self.assertEqual(audit.target_id, str(department.pk))
        self.assertEqual(audit.before_data, {"name": "営業部", "code": 1, "is_active": True})
        self.assertEqual(audit.after_data, {"name": "総務部", "code": 1, "is_active": False})

        response = self.client.post(url, {"name": "改ざん", "code": "2", "is_active": "on"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "部署コードは変更できません")
        department.refresh_from_db()
        self.assertEqual((department.name, department.code), ("総務部", 1))
        self.assertEqual(AuditLog.objects.filter(action=AuditLog.Action.DEPARTMENT_UPDATE).count(), 1)

    def test_department_name_cannot_change_while_employees_use_it(self):
        department = Department.objects.create(name="営業部", code=1)
        # 所属部署は雇用情報（EmploymentInfo）に保存する（accounts 0003 以降）。
        EmploymentInfo.objects.update_or_create(
            employee=self.employee, defaults={"department": department.name},
        )
        response = self.client.post(
            reverse("management:department_edit", args=[department.pk]),
            {"name": "新営業部", "is_active": "on"},
        )
        self.assertContains(response, "所属社員がいる部署名は変更できません")
        department.refresh_from_db()
        self.assertEqual(department.name, "営業部")

    def test_stale_code_choice_and_database_lock_do_not_leave_partial_registration(self):
        data = self.create_data()
        with patch("management.department_views.available_department_codes", return_value=[]):
            response = self.client.post(self.create_url, data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "この部署コードは既に使用されています")
        self.assertFalse(Department.objects.exists())

        with patch("management.department_views.DepartmentForm.save", side_effect=OperationalError("database is locked")):
            response = self.client.post(self.create_url, data)
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "登録が競合しました", status_code=409)
        self.assertFalse(Department.objects.exists())
        self.assertFalse(DepartmentRegistration.objects.exists())
        self.assertFalse(AuditLog.objects.filter(action=AuditLog.Action.DEPARTMENT_CREATE).exists())
