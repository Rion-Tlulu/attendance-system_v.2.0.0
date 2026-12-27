"""要件定義書 v1.5.7 との照合で見つかった差異の修正と、本番設定（DB・HSTS）のテスト。

旧 management/tests.py から分割（テスト内容は変更していない）。
"""

# 要件定義書 v1.5.7 との照合で見つかった差異の修正

import csv as _csv
import io as _io
import os as _os
import subprocess as _subprocess
import sys as _sys
import tempfile as _tempfile
from datetime import date as _date, datetime as _datetime
from zoneinfo import ZoneInfo as _ZoneInfo

from django.conf import settings as _settings
from django.contrib.auth import get_user_model as _get_user_model
from django.test import SimpleTestCase as _SimpleTestCase, TestCase as _TestCase
from django.urls import reverse as _reverse

from attendance.models import WorkSession as _WorkSession
from management.models import ExportBatch as _ExportBatch
from management.role_management import (
    RoleChangeError as _RoleChangeError,
    change_business_admin_role as _change_business_admin_role,
)
from management.services import finalize_month as _finalize_month


class RequirementV157ConformanceTests(_TestCase):
    password = "TestPassword_2026!"

    def setUp(self):
        Employee = _get_user_model()
        self.manager = Employee.objects.create_user(
            employee_number="91001", password=self.password, is_business_admin=True,
        )
        self.second_manager = Employee.objects.create_user(
            employee_number="91002", password=self.password, is_business_admin=True,
        )
        # 技術管理用アカウント（業務管理者権限が付いていても人数に含めない）。
        self.technical = Employee.objects.create_superuser(
            employee_number="99001", password=self.password, is_business_admin=True,
        )

    # ---- 差異1：A04 の CSV は出力IDを発行し、確定版から日次・月次を取得する ----

    def test_a04_csv_button_issues_output_id_and_monthly_totals_header(self):
        employee = _get_user_model().objects.create_user(
            employee_number="10001", password=self.password, hire_date=_date(2026, 1, 1),
        )
        jst = _ZoneInfo("Asia/Tokyo")
        _WorkSession.objects.create(
            employee=employee, work_date=_date(2026, 9, 15),
            clock_in_at=_datetime(2026, 9, 15, 9, tzinfo=jst),
            clock_out_at=_datetime(2026, 9, 15, 18, tzinfo=jst),
            status=_WorkSession.Status.COMPLETED,
        )
        _finalize_month(manager_id=self.manager.pk, employee_id=employee.pk,
                        target_month=_date(2026, 9, 1), checked_no_record=True)
        self.client.force_login(self.manager)

        detail = self.client.get(_reverse("management:employee_month", args=[employee.pk, 2026, 9]))
        response = self.client.post(
            _reverse("management:month_csv", args=[employee.pk, 2026, 9]),
            {"confirmation": detail.context["csv_confirmation"]},
        )
        batch = _ExportBatch.objects.get()
        self.assertRedirects(response, _reverse("management:batch_detail", args=[batch.output_id]))

        monthly = self.client.post(_reverse("management:batch_download", args=[batch.output_id, "monthly"]))
        self.assertIn(str(batch.output_id), monthly["Content-Disposition"])
        rows = list(_csv.reader(_io.StringIO(monthly.content.decode("utf-8-sig"))))
        self.assertEqual(rows[0], [
            "社員番号", "氏名", "部署", "対象月", "勤務記録日数", "実働秒数合計",
            "休憩秒数合計", "未完了件数", "確定日時", "データ版",
        ])
        self.assertEqual(rows[1][5], "32400")

    # ---- 差異6：技術管理用アカウントは有効な業務管理者の人数に含めない ----

    def test_role_revocation_does_not_count_technical_account(self):
        with self.assertRaises(_RoleChangeError):
            _change_business_admin_role(
                actor_id=self.manager.pk, employee_id=self.second_manager.pk,
                grant=False, expected_role=True, reason="交代",
            )
        self.second_manager.refresh_from_db()
        self.assertTrue(self.second_manager.is_business_admin)


class ProductionSQLiteSettingsTests(_SimpleTestCase):
    """SQLite（IMMEDIATE）だけを使い、配置先を検証する（ポートフォリオ版。PostgreSQL は使わない）。"""

    def load(self, sqlite_path=None):
        env = {
            **_os.environ,
            "DJANGO_SETTINGS_MODULE": "config.settings_production",
            "DJANGO_SECRET_KEY": "s" * 60,
            "DJANGO_ALLOWED_HOSTS": "example.com",
            "PYTHONIOENCODING": "utf-8",
        }
        env.pop("DJANGO_SQLITE_PATH", None)
        env.pop("DJANGO_DB_ENGINE", None)
        if sqlite_path is not None:
            env["DJANGO_SQLITE_PATH"] = sqlite_path
        code = (
            "import django; django.setup(); from django.conf import settings as s; "
            "d = s.DATABASES['default']; "
            "print(d['ENGINE'], d['OPTIONS']['transaction_mode'], d['OPTIONS']['timeout']); "
            "print(d['NAME'])"
        )
        return _subprocess.run(
            [_sys.executable, "-c", code], cwd=_settings.BASE_DIR, env=env,
            capture_output=True, text=True, encoding="utf-8", timeout=60,
        )

    def test_valid_local_path_uses_sqlite_immediate(self):
        with _tempfile.TemporaryDirectory() as directory:
            result = self.load(_os.path.join(directory, "attendance.sqlite3"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[0].split(),
                         ["django.db.backends.sqlite3", "IMMEDIATE", "20"])

    def test_default_is_project_db_sqlite3(self):
        result = self.load()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[0].split(),
                         ["django.db.backends.sqlite3", "IMMEDIATE", "20"])
        self.assertEqual(result.stdout.splitlines()[1],
                         str((_settings.BASE_DIR / "db.sqlite3").resolve()))

    def test_rejects_unsafe_locations(self):
        with _tempfile.TemporaryDirectory() as directory:
            cases = [
                "attendance.sqlite3",
                "//fileserver/share/attendance.sqlite3",
                str(_settings.BASE_DIR / "static" / "attendance.sqlite3"),
                _os.path.join(directory, "missing", "attendance.sqlite3"),
            ]
            for path in cases:
                with self.subTest(path=path):
                    result = self.load(path)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("ImproperlyConfigured", result.stderr)

    def test_rejects_other_database_engines(self):
        """以前の DJANGO_DB_ENGINE=postgresql が残っていても、黙って SQLite で起動しない。"""
        for engine in ("postgresql", "mysql"):
            with self.subTest(engine=engine):
                result = self.load_with_engine(engine)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("ImproperlyConfigured", result.stderr)

    def load_with_engine(self, engine, settings_module="config.settings_production"):
        env = {
            **_os.environ,
            "DJANGO_SETTINGS_MODULE": settings_module,
            "DJANGO_SECRET_KEY": "s" * 60,
            "DJANGO_ALLOWED_HOSTS": "example.com",
            "PYTHONIOENCODING": "utf-8",
            "DJANGO_DB_ENGINE": engine,
        }
        env.pop("DJANGO_SQLITE_PATH", None)
        code = "import django; django.setup()"
        return _subprocess.run(
            [_sys.executable, "-c", code], cwd=_settings.BASE_DIR, env=env,
            capture_output=True, text=True, encoding="utf-8", timeout=60,
        )

    def load_hsts(self, **overrides):
        env = {
            **_os.environ,
            "DJANGO_SETTINGS_MODULE": "config.settings_production",
            "DJANGO_SECRET_KEY": "s" * 60,
            "DJANGO_ALLOWED_HOSTS": "example.com",
            "PYTHONIOENCODING": "utf-8",
        }
        for key in ("DJANGO_DB_ENGINE", "DJANGO_SQLITE_PATH", "DJANGO_HSTS_SECONDS",
                    "DJANGO_HSTS_INCLUDE_SUBDOMAINS", "DJANGO_HSTS_PRELOAD"):
            env.pop(key, None)
        env.update(overrides)
        code = (
            "import django; django.setup(); from django.conf import settings as s; "
            "print(s.SECURE_HSTS_SECONDS, s.SECURE_HSTS_INCLUDE_SUBDOMAINS, s.SECURE_HSTS_PRELOAD)"
        )
        return _subprocess.run(
            [_sys.executable, "-c", code], cwd=_settings.BASE_DIR, env=env,
            capture_output=True, text=True, encoding="utf-8", timeout=60,
        )

    def test_hsts_subdomains_and_preload_are_off_by_default(self):
        """HSTS のサブドメイン適用・プリロードは、ドメイン方針の決定まで既定で無効。"""
        result = self.load_hsts()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), ["3600", "False", "False"])

    def test_hsts_preload_requires_subdomains_and_one_year(self):
        for overrides in (
            {"DJANGO_HSTS_PRELOAD": "true"},
            {"DJANGO_HSTS_PRELOAD": "true", "DJANGO_HSTS_INCLUDE_SUBDOMAINS": "true"},
            {"DJANGO_HSTS_INCLUDE_SUBDOMAINS": "yes"},
        ):
            with self.subTest(overrides=overrides):
                result = self.load_hsts(**overrides)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("ImproperlyConfigured", result.stderr)
