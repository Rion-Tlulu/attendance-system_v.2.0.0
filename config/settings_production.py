"""
勤怠管理システム：本番用Django設定。

使用方法：
    --settings=config.settings_production

注意：
- 開発用settings.pyを変更しない
- 秘密鍵とDBの配置先は環境変数から取得
- HTTPSでの運用を前提とする
- DB：ポートフォリオ版のため、開発と同じ SQLite だけを使う（PostgreSQL は使わない）。
  既定はプロジェクト直下の db.sqlite3。移す場合は DJANGO_SQLITE_PATH に絶対パスを指定する。
- バックアップ：scripts/backup_sqlite.py（SQLite Online Backup API）
"""

import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

from .settings import *  # noqa: F401,F403  共通設定を読み込み、以下で公開用に上書きする
from .settings import BASE_DIR, DATABASES, IDCARD_KEY_PATH, MIDDLEWARE, NUMBERING_LEDGER_PATH

# ==========================================
# 環境変数の取得
# ==========================================


def required_env(name):
    """必須の環境変数を取得する。"""

    value = os.environ.get(name, "").strip()

    if not value:
        raise ImproperlyConfigured(f"環境変数 {name} が設定されていません。")

    return value


def comma_separated_env(name):
    """カンマ区切りの設定値をリストへ変換。"""

    value = os.environ.get(name, "")

    return [item.strip() for item in value.split(",") if item.strip()]


# ==========================================
# 基本設定
# ==========================================

DEBUG = False
DEFAULT_EXCEPTION_REPORTER_FILTER = "config.security.PrivateExceptionReporterFilter"


# ==========================================
# シークレットキー
# ==========================================

SECRET_KEY = required_env("DJANGO_SECRET_KEY")

if len(SECRET_KEY) < 50 or SECRET_KEY.startswith("django-insecure-"):
    raise ImproperlyConfigured("安全なDJANGO_SECRET_KEYを設定してください。")


# ==========================================
# 許可ホスト
# ==========================================

ALLOWED_HOSTS = comma_separated_env("DJANGO_ALLOWED_HOSTS")

if not ALLOWED_HOSTS:
    raise ImproperlyConfigured("DJANGO_ALLOWED_HOSTSが未設定です。")

if "*" in ALLOWED_HOSTS:
    raise ImproperlyConfigured("本番環境ではワイルドカードを許可しません。")


# ==========================================
# CSRF
# ==========================================

CSRF_TRUSTED_ORIGINS = comma_separated_env("DJANGO_CSRF_TRUSTED_ORIGINS")


# ==========================================
# データベース
# ==========================================

# ポートフォリオ版のため、DB は開発と同じ SQLite だけを使う（PostgreSQL は使わない）。
# DB は単一ホストの永続ローカル領域に置き、公開先やネットワーク共有に置かない。
# トランザクション方式とロック待ちは settings.py と同じ値（IMMEDIATE・20秒）を使う。
# DJANGO_DB_ENGINE に別の DB が指定された場合の起動拒否は settings.py（共通設定）で行う。


def check_private_path(path):
    """DB と個人情報を含む採番台帳を、静的ファイルの配信対象から外す。"""
    public_roots = [(BASE_DIR / "staticfiles").resolve(), (BASE_DIR / "static").resolve()]
    if any(path == root or root in path.parents for root in public_roots):
        raise ImproperlyConfigured("DB・採番台帳・社員証の鍵を公開ディレクトリに置かないでください。")


def sqlite_database_path():
    """SQLite の配置先を検証して返す。"""

    raw = os.environ.get("DJANGO_SQLITE_PATH", "").strip() or str(BASE_DIR / "db.sqlite3")
    path = Path(raw)

    if not path.is_absolute():
        raise ImproperlyConfigured("DJANGO_SQLITE_PATH は絶対パスで指定してください。")

    if raw.startswith(("\\\\", "//")):
        raise ImproperlyConfigured("SQLite をネットワーク共有に置かないでください。")

    resolved = path.resolve()
    check_private_path(resolved)

    if not resolved.parent.is_dir():
        raise ImproperlyConfigured("DJANGO_SQLITE_PATH の親ディレクトリが存在しません。")

    return resolved


DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": sqlite_database_path(),
        "OPTIONS": dict(DATABASES["default"].get("OPTIONS", {})),
    }
}

if DATABASES["default"]["OPTIONS"].get("transaction_mode") != "IMMEDIATE":
    raise ImproperlyConfigured("SQLite は IMMEDIATE 方式で開始してください。")

check_private_path(NUMBERING_LEDGER_PATH.resolve())
if NUMBERING_LEDGER_PATH.resolve() == DATABASES["default"]["NAME"]:
    raise ImproperlyConfigured("DB と採番台帳は異なるファイルを指定してください。")

check_private_path(IDCARD_KEY_PATH.resolve())
if IDCARD_KEY_PATH.resolve() in (DATABASES["default"]["NAME"], NUMBERING_LEDGER_PATH.resolve()):
    raise ImproperlyConfigured("社員証の鍵は DB・採番台帳と別のファイルを指定してください。")


# ==========================================
# HTTPS
# ==========================================

SECURE_SSL_REDIRECT = True

SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True

SESSION_COOKIE_HTTPONLY = True
SECURE_CONTENT_TYPE_NOSNIFF = True

SECURE_REFERRER_POLICY = "same-origin"


# ==========================================
# Cookie
# ==========================================

SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"


# ==========================================
# クリックジャッキング対策
# ==========================================

X_FRAME_OPTIONS = "DENY"


# ==========================================
# HSTS
# ==========================================

# 本番環境は HTTPS 専用。初期値は短い期間とし、運用確認後に延長する。
SECURE_HSTS_SECONDS = int(os.environ.get("DJANGO_HSTS_SECONDS", "3600"))
if SECURE_HSTS_SECONDS < 0:
    raise ImproperlyConfigured("DJANGO_HSTS_SECONDS は0以上にしてください。")



def env_flag(name, default=False):
    """true / false の環境変数を真偽値で返す（未設定なら default）。"""

    value = os.environ.get(name, "").strip().lower()
    if not value:
        return default
    if value not in {"true", "false"}:
        raise ImproperlyConfigured(f"{name} は true または false を指定してください。")
    return value == "true"


# サブドメインを含めた HTTPS 化と、ブラウザーのプリロード一覧への登録は、
# 社内ドメインの運用方針が決まってから有効にする（既定は無効）。
# 有効にすると取り消しに時間がかかる（ブラウザーが長期間記憶する）ため、
# 全サブドメインが HTTPS で提供されていることを確認してから true にすること。
SECURE_HSTS_INCLUDE_SUBDOMAINS = env_flag("DJANGO_HSTS_INCLUDE_SUBDOMAINS")
SECURE_HSTS_PRELOAD = env_flag("DJANGO_HSTS_PRELOAD")

if SECURE_HSTS_PRELOAD and (not SECURE_HSTS_INCLUDE_SUBDOMAINS or SECURE_HSTS_SECONDS < 31536000):
    # プリロード一覧の登録条件（includeSubDomains と1年以上の max-age）を満たさない設定を防ぐ。
    raise ImproperlyConfigured(
        "DJANGO_HSTS_PRELOAD=true には DJANGO_HSTS_INCLUDE_SUBDOMAINS=true と "
        "DJANGO_HSTS_SECONDS=31536000 以上が必要です。"
    )

# CSRF 拒否や初回変更への案内など、ビューの前で返す応答にも適用する。
MIDDLEWARE = ["config.security.ContentSecurityPolicyMiddleware", *MIDDLEWARE]

if env_flag("DJANGO_TRUST_PROXY_SSL_HEADER"):
    # 信頼済みリバースプロキシが外部入力の同名ヘッダーを破棄する場合だけ設定。
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")


# ==========================================
# 静的ファイル
# ==========================================

STATIC_ROOT = BASE_DIR / "staticfiles"


# ==========================================
# ロギング
# ==========================================

# 11章：障害時に原因を追跡できるよう、日時・レベル・ロガー名を付けて標準エラー出力へ出す。
# ログファイルの保存先・ローテーション・保存期間はサーバー側（サービス管理や
# ログ収集の仕組み）で行う（運用ログは90日目安）。
# パスワード・セッション識別子・認証用秘密情報はログに出さないこと。
APP_LOG_LEVEL = os.environ.get("DJANGO_APP_LOG_LEVEL", "WARNING").strip().upper() or "WARNING"

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "standard": {
            "format": "%(asctime)s %(levelname)s %(name)s %(message)s",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "standard",
        },
    },
    # アプリ内のロガー（attendance.*・corrections.*・management.* など）は root へ伝わる。
    "root": {
        "handlers": ["console"],
        "level": APP_LOG_LEVEL,
    },
    "loggers": {
        "django.request": {
            "handlers": ["console"],
            "level": "ERROR",
            "propagate": False,
        },
        # CSRF 失敗・不正な Host ヘッダーなど
        "django.security": {
            "handlers": ["console"],
            "level": "WARNING",
            "propagate": False,
        },
    },
}
