"""テスト専用設定。

manage.py test では DJANGO_SETTINGS_MODULE が未指定の場合に自動で使用する。
本番と同じ DATABASES（OPTIONS を含む）を引き継ぎ、テスト用 DB だけをファイルにする。

- インメモリのテスト DB は共有キャッシュでテーブル単位にロックされ、
  busy timeout も効かないため、本番の SQLite と同じロック挙動を検証できない。
- DB と番号保全台帳は実行ごとの一時フォルダに置く。
  別プロセスのテストや、開発用の DB・台帳と衝突しないようにする。
"""

import copy
import tempfile
from pathlib import Path

from .settings import *  # noqa: F401,F403
from .settings import DATABASES as _BASE_DATABASES

DATABASES = copy.deepcopy(_BASE_DATABASES)
_TEST_DIRECTORY = tempfile.TemporaryDirectory(prefix="attendance-v157-test-")
_TEST_ROOT = Path(_TEST_DIRECTORY.name)
DATABASES["default"]["NAME"] = _TEST_ROOT / "unused.sqlite3"
DATABASES["default"]["TEST"] = {"NAME": str(_TEST_ROOT / "test_attendance.sqlite3")}
NUMBERING_LEDGER_PATH = _TEST_ROOT / "numbering-ledger.json"

# テストでは検証の速さを優先する（本番の PBKDF2 は重く、ユーザー作成のたびに時間がかかる）。
# パスワードのハッシュ化そのものを検証するテストは、使用中のハッシャー名ではなく
# 「平文で保存されていない」ことを確認しているため影響しない。
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

# QR 社員証の暗号鍵・失効台帳もテスト専用（開発用の .env・台帳と分ける）。
QR_CARD_ENCRYPTION_KEYS = ["Y2iIbz6JqOhb8b0g2hYH4v2W1m0VnQb5k7nbYz2s3qQ="]
QR_LEDGER_PATH = _TEST_ROOT / "qr-ledger.json"
# AI は既定で無効。送信するテストは設定を上書きし、Gemini は模擬 API に置き換える。
AI_ANALYSIS_ENABLED = False
AI_DATA_MODE = "off"
GEMINI_API_KEY = ""
AI_ALLOWED_USERS = []
OPERATIONS_STAFF_NUMBERS = []
APP_ENVIRONMENT = "test"
