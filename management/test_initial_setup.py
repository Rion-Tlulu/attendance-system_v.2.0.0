"""新しい環境の初期セットアップ手順の検証。

初期セットアップの手順を、そのままの順番で再現する。
手順を変更した場合は、このテストも更新すること。

1. 初期設定用アカウントを manage.py shell で作成する（業務管理者権限あり）
2. 初期設定用アカウントでログインし、A07 で最初の部署を登録する
3. A03 で実際の管理者2人を社員登録し、A06 で業務管理者権限を付与する
4. 初期設定用アカウントの業務管理者権限を取り消し、利用停止にする
   （有効な業務管理者が2人以上残るため、03章の人数条件を満たす）
"""

import uuid
from datetime import date

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from management.models import Department, EmploymentInfo


@override_settings(AXES_ENABLED=False)
class InitialSetupProcedureTests(TestCase):

    def create_setup_account(self):
        """手順1：README.md「初期セットアップ」に記載した shell のコードと同じ内容。"""
        Employee = get_user_model()
        setup = Employee.objects.create_user(
            employee_number="setup01",
            password="Setup_2026!abcd",
            last_name="初期設定用",
            first_name="管理者",
            is_business_admin=True,
            hire_date=date(2026, 4, 1),  # 雇用情報（EmploymentInfo）も自動で作成される
        )
        self.assertEqual(EmploymentInfo.objects.get(employee=setup).hire_date, date(2026, 4, 1))
        return setup

    def register_employee(self, department, last_name):
        response = self.client.post(reverse("management:employee_create"), {
            "last_name": last_name,
            "first_name": "管理者",
            "department_choice": str(department.pk),
            "hire_date": "2026-04-01",
            "operation_id": str(uuid.uuid4()),
        })
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "management/employee_created.html")
        return response.context["employee"]

    def grant_admin(self, employee):
        response = self.client.post(reverse("management:employee_role", args=[employee.pk]), {
            "expected_role": "employee",
            "desired_role": "admin",
            "change_reason": "初期セットアップ（承認済み）",
        })
        self.assertIn(response.status_code, (200, 302))
        employee.refresh_from_db()
        self.assertTrue(employee.is_business_admin)

    def test_documented_initial_setup_procedure(self):
        Employee = get_user_model()
        setup = self.create_setup_account()

        # 手順2：ログインして A07 で最初の部署を登録する
        response = self.client.post(reverse("accounts:login"), {
            "username": "setup01", "password": "Setup_2026!abcd",
        })
        self.assertRedirects(response, reverse("attendance:home"), fetch_redirect_response=False)
        response = self.client.post(reverse("management:department_create"), {
            "name": "システム部", "code": "1", "is_active": "on",
            "operation_id": str(uuid.uuid4()),
        })
        self.assertEqual(response.status_code, 302)
        department = Department.objects.get(name="システム部")

        # 手順3：実際の管理者2人を登録し、権限を付与する
        first = self.register_employee(department, "管理A")
        second = self.register_employee(department, "管理B")
        self.assertEqual([first.employee_number, second.employee_number], ["10001", "10002"])
        self.grant_admin(first)
        self.grant_admin(second)

        # 手順4：初期設定用アカウントの権限を取り消し、利用停止にする
        setup.refresh_from_db()
        setup.is_business_admin = False
        setup.save(update_fields=["is_business_admin"])
        setup.is_active = False
        setup.save(update_fields=["is_active"])

        active_admins = Employee.objects.filter(
            is_active=True, is_business_admin=True, is_staff=False, is_superuser=False,
        )
        self.assertEqual(set(active_admins), {first, second})
        # 停止したアカウントの既存セッションは無効になる（03章）
        self.assertEqual(self.client.get(reverse("attendance:home")).status_code, 302)
