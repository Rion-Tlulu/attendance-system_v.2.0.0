"""雇用情報の正本と、U02 の照合用に保持する社員側の値を確認する。"""

from datetime import date

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase

from management.models import Department, EmploymentInfo


class EmploymentStorageTests(TestCase):

    def test_assignment_updates_employment_and_retained_values_without_touching_other_fields(self):
        employee = get_user_model().objects.create_user(
            employee_number="97302", password="Storage_2026!", first_name="元の名",
            department="総務部", hire_date=date(2026, 4, 1),
        )
        employee.first_name = "保存しない名"
        employee.department = "営業部"
        employee.save(update_fields=["department"])
        fresh = get_user_model().objects.get(pk=employee.pk)
        self.assertEqual(fresh.department, "営業部")
        self.assertEqual(fresh.retained_department, "営業部")
        self.assertEqual(fresh.first_name, "元の名")  # update_fields にない列は更新しない
        self.assertEqual(EmploymentInfo.objects.filter(employee=employee).count(), 1)

    def test_failed_employee_save_does_not_save_employment_values(self):
        """社員の保存が拒否された場合、同じ save() で代入した部署名も保存しない（同一トランザクション）。"""
        Employee = get_user_model()
        first = Employee.objects.create_user(
            employee_number="97303", password="Storage_2026!", is_business_admin=True,
            department="総務部",
        )
        Employee.objects.create_user(employee_number="97304", password="Storage_2026!", is_business_admin=True)
        first.is_business_admin = False
        first.department = "営業部"
        with self.assertRaises(ValidationError):
            first.save()
        self.assertEqual(EmploymentInfo.objects.get(employee=first).department, "総務部")


class EmploymentStorageMigrationTests(TransactionTestCase):
    """accounts 0003：旧データの移行と、取り消し時の書き戻し。"""

    before = [("accounts", "0002_employee_initial_password_expires_at_and_more"),
              ("management", "0007_rename_employment_related_name_and_constraint"),
              ("auditlog", "0004_alter_auditlog_action")]
    after = [("accounts", "0003_move_employment_fields_to_employmentinfo")]

    def migrate(self, targets):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(targets)
        return executor.loader.project_state(targets).apps

    def tearDown(self):
        # 後続のテストのために最新の状態へ戻す。
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_forward_moves_values_and_records_discarded_legacy_values(self):
        old_apps = self.migrate(self.before)
        Employee = old_apps.get_model("accounts", "Employee")
        OldEmploymentInfo = old_apps.get_model("management", "EmploymentInfo")

        # 1) 雇用情報がない社員：社員側の値から雇用情報を作る
        only_legacy = Employee.objects.create(
            employee_number="97311", password="x", department="総務部",
            hire_date=date(2025, 4, 1), retirement_date=None,
        )
        # 2) 値が食い違う社員：雇用情報を正本として残し、社員側の旧値を操作履歴に記録する
        conflicting = Employee.objects.create(
            employee_number="97312", password="x", department="旧部署", hire_date=date(2020, 1, 1),
        )
        OldEmploymentInfo.objects.create(employee_id=conflicting.pk, department="営業部",
                                         hire_date=date(2025, 4, 1))
        # 3) 値のない技術管理用アカウント：雇用情報を作らない
        technical = Employee.objects.create(employee_number="97313", password="x", is_staff=True)

        from config.db_errors import pending_migrations
        self.assertTrue(pending_migrations())  # 0003 未適用を検出できる

        new_apps = self.migrate(self.after)
        NewEmploymentInfo = new_apps.get_model("management", "EmploymentInfo")
        NewAuditLog = new_apps.get_model("auditlog", "AuditLog")

        created = NewEmploymentInfo.objects.get(employee_id=only_legacy.pk)
        self.assertEqual((created.department, created.hire_date), ("総務部", date(2025, 4, 1)))
        kept = NewEmploymentInfo.objects.get(employee_id=conflicting.pk)
        self.assertEqual((kept.department, kept.hire_date), ("営業部", date(2025, 4, 1)))
        record = NewAuditLog.objects.get(target_employee_id=conflicting.pk)
        self.assertEqual(record.before_data, {"department": "旧部署", "hire_date": "2020-01-01"})
        self.assertEqual(record.after_data, {"department": "営業部", "hire_date": "2025-04-01"})
        self.assertFalse(NewEmploymentInfo.objects.filter(employee_id=technical.pk).exists())
        self.assertEqual(NewAuditLog.objects.count(), 1)


class EmployeeSaveFailureMessageTests(TestCase):
    """社員登録で DB の保存に失敗したときの記録と案内（2026-11-27 の不具合の再発防止）。

    コードだけ更新して migrate を実行しないと、社員テーブルに古い NOT NULL 列が残り、
    社員登録が「登録が競合しました」と表示されて失敗していた（原因がログにも残らなかった）。
    """

    def setUp(self):
        import uuid

        from django.test import override_settings


        self.override = override_settings(AXES_ENABLED=False)
        self.override.enable()
        self.addCleanup(self.override.disable)
        Employee = get_user_model()
        self.admin = Employee.objects.create_user(
            employee_number="97401", password="Storage_2026!", is_business_admin=True,
        )
        self.department = Department.objects.create(name="システム", code=4)
        self.client.force_login(self.admin)
        self.data = {
            "last_name": "テスト", "first_name": "三郎",
            "department_choice": str(self.department.pk), "hire_date": "2026-11-27",
            "operation_id": str(uuid.uuid4()),
        }

    def post_with_database_error(self, pending):
        from unittest.mock import patch

        from django.db import IntegrityError
        from django.urls import reverse

        error = IntegrityError("NOT NULL constraint failed: accounts_employee.department")
        with patch("accounts.models.Employee.save", side_effect=error), \
                patch("config.db_errors.pending_migrations", return_value=pending), \
                self.assertLogs("attendance.db", level="ERROR") as logs:
            response = self.client.post(reverse("management:employee_create"), self.data)
        return response, "\n".join(logs.output)

    def test_pending_migration_is_shown_and_logged(self):
        from config.db_errors import MIGRATION_PENDING_MESSAGE

        response, log = self.post_with_database_error(pending=True)
        self.assertContains(response, MIGRATION_PENDING_MESSAGE)
        self.assertNotContains(response, "登録が競合しました")
        self.assertIn("NOT NULL constraint failed", log)  # 本当の原因がログに残る
        self.assertIn("未適用のマイグレーション", log)
        self.assertFalse(get_user_model().objects.filter(last_name="テスト").exists())

    def test_real_conflict_keeps_conflict_message_and_is_logged(self):
        response, log = self.post_with_database_error(pending=False)
        self.assertContains(response, "登録が競合しました")
        self.assertIn("employee_create", log)
