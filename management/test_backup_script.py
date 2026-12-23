"""scripts/backup_sqlite.py のテスト（要件定義書 11章・T08）。

11章：SQLite のバックアップは Online Backup API を使い、DB と採番の保全記録（台帳）の
両方を対象とする。ここでは本物の db.sqlite3・台帳に触れないよう、一時フォルダの
SQLite と台帳だけを使う。
"""

import importlib.util
import io
import sqlite3
import tempfile
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase, override_settings

from management.models import Department
from management import numbering_ledger
from management.numbering_ledger import export_snapshot


def _load_backup_script():
    """scripts/ はパッケージではないため、ファイルパスから読み込む。"""

    path = Path(settings.BASE_DIR) / "scripts" / "backup_sqlite.py"
    spec = importlib.util.spec_from_file_location("backup_sqlite_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class BackupScriptLedgerTests(TestCase):
    def setUp(self):
        self.script = _load_backup_script()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.backup_dir = self.root / "backups"
        self.ledger_path = self.root / "numbering-ledger.json"

        # 本物の DB の代わりに使う、テーブルを1つ持つ SQLite。
        self.source_db = self.root / "source.sqlite3"
        with closing(sqlite3.connect(self.source_db)) as connection:
            connection.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY)")
            connection.commit()

        Department.objects.create(name="バックアップ部", code=4)
        export_snapshot(self.ledger_path)

        for item in (
            patch.object(self.script, "BACKUP_DIR", self.backup_dir),
            patch.object(self.script, "get_database_path", return_value=self.source_db),
        ):
            item.start()
            self.addCleanup(item.stop)
        ledger_setting = override_settings(NUMBERING_LEDGER_PATH=self.ledger_path)
        ledger_setting.enable()
        self.addCleanup(ledger_setting.disable)

    def run_main(self, *arguments):
        output, errors = io.StringIO(), io.StringIO()
        with patch("sys.argv", ["backup_sqlite.py", *arguments]), \
                redirect_stdout(output), redirect_stderr(errors):
            code = self.script.main()
        return code, output.getvalue(), errors.getvalue()

    def test_backup_saves_database_and_ledger_with_same_name(self):
        code, output, _errors = self.run_main("backup")

        self.assertEqual(code, 0)
        databases = list(self.backup_dir.glob("attendance_*.sqlite3"))
        self.assertEqual(len(databases), 1)
        ledger_copy = self.script.ledger_backup_path(databases[0])
        self.assertTrue(ledger_copy.is_file())
        self.assertEqual(ledger_copy.read_bytes(), self.ledger_path.read_bytes())
        self.assertIn("採番台帳の保全: OK", output)

    def test_backup_collision_preserves_existing_database(self):
        with patch.object(self.script, "datetime") as clock, patch.object(self.script, "uuid4") as uid:
            clock.now.return_value.strftime.return_value = "20261222_120000"
            uid.return_value.hex = "12345678"
            self.backup_dir.mkdir()
            existing = self.backup_dir / "attendance_20261222_120000_12345678.sqlite3"
            existing.write_bytes(b"previous backup")
            with self.assertRaises(FileExistsError):
                self.script.create_backup()
            self.assertEqual(existing.read_bytes(), b"previous backup")

    def test_backup_collision_preserves_existing_ledger(self):
        with patch.object(self.script, "ledger_backup_path", return_value=self.root / "old.json"):
            existing = self.root / "old.json"
            existing.write_bytes(b"previous ledger")
            code, _, _ = self.run_main("backup")
            self.assertEqual(code, 3)
            self.assertEqual(existing.read_bytes(), b"previous ledger")
            self.assertEqual(len(list(self.backup_dir.glob("attendance_*.sqlite3"))), 1)

    def test_restore_test_verifies_paired_ledger_signature(self):
        self.run_main("backup")

        code, output, _errors = self.run_main("restore-test")

        self.assertEqual(code, 0)
        self.assertIn("採番台帳の署名確認: OK", output)

    def test_backup_holds_same_lock_for_database_and_ledger(self):
        events = []
        original_lock = numbering_ledger._file_lock
        original_backup = self.script.create_backup
        original_read = numbering_ledger._read_locked

        @contextmanager
        def record_lock(path):
            with original_lock(path):
                events.append("lock")
                yield
                events.append("unlock")

        def record_backup():
            events.append("database")
            return original_backup()

        def record_read(path):
            events.append("ledger")
            return original_read(path)

        with (
            patch.object(numbering_ledger, "_file_lock", record_lock),
            patch.object(self.script, "create_backup", record_backup),
            patch.object(numbering_ledger, "_read_locked", record_read),
        ):
            self.assertEqual(self.run_main("backup")[0], 0)
        self.assertEqual(events, ["lock", "database", "ledger", "unlock"])

    def test_restore_requires_paired_ledger(self):
        self.ledger_path.unlink()
        self.assertEqual(self.run_main("backup")[0], 3)
        code, output, _ = self.run_main("restore-test")
        self.assertEqual(code, 3)
        self.assertNotIn("復元テスト成功", output)

    def test_restore_rejects_invalid_signature(self):
        self.run_main("backup")
        database = self.script.get_latest_backup()
        self.script.ledger_backup_path(database).write_text("{}", encoding="utf-8")
        code, output, _ = self.run_main("restore-test")
        self.assertEqual(code, 3)
        self.assertNotIn("復元テスト成功", output)

    def test_pending_ledger_is_preserved_but_incomplete(self):
        payload = numbering_ledger.read_snapshot()
        payload["pending"] = [{"kind": "department"}]
        with numbering_ledger._file_lock(self.ledger_path):
            numbering_ledger._write_locked(self.ledger_path, payload)
        self.assertEqual(self.run_main("backup")[0], 3)
        self.assertEqual(self.run_main("restore-test")[0], 3)
        database = self.script.get_latest_backup()
        self.assertEqual(self.script.ledger_backup_path(database).read_bytes(), self.ledger_path.read_bytes())

    def test_missing_ledger_keeps_database_backup_and_returns_failure_code(self):
        self.ledger_path.unlink()

        code, _output, errors = self.run_main("backup")

        # DB のバックアップは残し、監視で検知できる終了コードを返す。
        self.assertEqual(code, 3)
        self.assertEqual(len(list(self.backup_dir.glob("attendance_*.sqlite3"))), 1)
        self.assertIn("採番台帳が見つからない", errors)

    def test_tampered_ledger_is_copied_for_investigation_but_reported(self):
        self.ledger_path.write_text('{"payload": {}, "signature": "x"}', encoding="utf-8")

        code, _output, errors = self.run_main("backup")

        self.assertEqual(code, 3)
        database = next(self.backup_dir.glob("attendance_*.sqlite3"))
        self.assertTrue(self.script.ledger_backup_path(database).is_file())
        self.assertIn("検証できません", errors)
