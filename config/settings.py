"""
勤怠管理システムの共通設定（開発用。公開用は settings_production、テスト用は settings_test が読み込んで上書きする）。

秘密鍵などの秘密情報は環境変数（開発では .env）から読み込む。.env は Git に含めない。
設定項目の説明：https://docs.djangoproject.com/en/5.2/ref/settings/
"""

from datetime import timedelta

import os

from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

load_dotenv(BASE_DIR / ".env")


# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/5.2/howto/deployment/checklist/

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.environ["DJANGO_SECRET_KEY"]

# 秘密鍵を作り直すときに、古い鍵をしばらく検証用に残す（カンマ区切り）。
# 署名付きの値（番号保全記録・確認チケットなど）が、鍵の交換直後も検証できるようにする。
SECRET_KEY_FALLBACKS = [
    key.strip()
    for key in os.environ.get("DJANGO_SECRET_KEY_FALLBACKS", "").split(",")
    if key.strip()
]

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = os.getenv("DJANGO_DEBUG", "False").lower() == "true"

ALLOWED_HOSTS = [
    "127.0.0.1",
    "localhost",
]


# Application definition

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # ログイン失敗の回数制限
    "axes",
    # アプリケーション
    # アカウント関連
    "accounts",
    # 勤怠関連
    "attendance",
    # 修正申請関連
    "corrections",
    # 管理者向けの拡張機能
    "management",
    # 監査ログ
    "auditlog",
    # 通知関連
    "notifications.apps.NotificationsConfig",
    # QR 社員証・QR 打刻・打刻端末（22章）
    "qrcards.apps.QrcardsConfig",
    # 社員別勤怠分析・Gemini 連携（23章）
    "analysis.apps.AnalysisConfig",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "accounts.audit_context.AuditActorMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    # 無効化された共用端末のセッションを失効させる（11・22章）。
    "qrcards.middleware.SharedDeviceSessionMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",

    "accounts.middleware.InitialPasswordRequiredMiddleware",
    "notifications.middleware.NotificationDestinationMiddleware",
    "axes.middleware.AxesMiddleware"
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "notifications.context_processors.notification_counts",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

# 入力欄に Bootstrap のクラス（form-control など）を付ける
FORM_RENDERER = "config.form_renderer.BootstrapRenderer"


# Database
# https://docs.djangoproject.com/en/5.2/ref/settings/#databases
#
# ポートフォリオ版のため、DB は開発・公開とも SQLite（db.sqlite3）だけを使う。
# 要件定義書 v1.5.7 の11章に従い、SQLiteで書き込みを直列化する。
#
# 11章：公開用設定・開発・テストのどれでも、DJANGO_DB_ENGINE に別の DB が
# 指定されていれば起動を拒否し、黙って SQLite に切り替えない。
# 公開用（settings_production）・テスト用（settings_test）もこの設定を読み込むため、
# 判定はここ1か所で行う。

_DB_ENGINE = os.environ.get("DJANGO_DB_ENGINE", "sqlite").strip().lower() or "sqlite"

if _DB_ENGINE != "sqlite":
    raise ImproperlyConfigured(
        "このアプリは SQLite だけに対応しています。DJANGO_DB_ENGINE を外してください。"
    )

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
        # SQLite は select_for_update を無視し、書き込みは DB 全体で1つずつになる。
        # 既定の DEFERRED では「読んでから書く」処理が重なると、後続は待たずに
        # database is locked で失敗する。IMMEDIATE で開始時に書き込みロックを取り、
        # 後続を最大 timeout 秒待たせて順番に処理する。
        "OPTIONS": {
            "transaction_mode": "IMMEDIATE",
            "timeout": 20,
        },
    }
}

NUMBERING_LEDGER_PATH = Path(
    os.getenv("NUMBERING_LEDGER_PATH", str(BASE_DIR / ".local" / "numbering-ledger.json"))
)


# Password validation
# https://docs.djangoproject.com/en/5.2/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": (
            "django.contrib.auth.password_validation."
            "UserAttributeSimilarityValidator"
        ),
    },
    {
        # 11・15章：本人が設定するパスワードは 8〜16 文字（両端を含む）。
        "NAME": "accounts.validators.PasswordLengthRangeValidator",
        "OPTIONS": {
            "min_length": 8,
            "max_length": 16,
        },
    },
    {
        "NAME": ("django.contrib.auth.password_validation." "CommonPasswordValidator"),
    },
    {
        "NAME": ("django.contrib.auth.password_validation." "NumericPasswordValidator"),
    },
]


# Internationalization
# https://docs.djangoproject.com/en/5.2/topics/i18n/

LANGUAGE_CODE = "ja"

TIME_ZONE = "Asia/Tokyo"

USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/5.2/howto/static-files/

STATIC_URL = "static/"

STATICFILES_DIRS = [
    BASE_DIR / "static",
]

# Default primary key field type
# https://docs.djangoproject.com/en/5.2/ref/settings/#default-auto-field

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

AUTH_USER_MODEL = "accounts.Employee"

LOGIN_URL = "accounts:login"

LOGIN_REDIRECT_URL = "attendance:home"

LOGOUT_REDIRECT_URL = "accounts:login"

SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"

SESSION_COOKIE_AGE = 60 * 60 * 8
SESSION_EXPIRE_AT_BROWSER_CLOSE = True

SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG

AUTHENTICATION_BACKENDS = [
    "axes.backends.AxesStandaloneBackend",
    "django.contrib.auth.backends.ModelBackend",
]

AXES_FAILURE_LIMIT = 5

AXES_COOLOFF_TIME = timedelta(minutes=10)

AXES_USE_ATTEMPT_EXPIRATION = True

AXES_LOCKOUT_PARAMETERS = [
    ["username", "ip_address"],
]

AXES_USERNAME_FORM_FIELD = "username"

# 試行記録（AccessAttempt）には登録済みの社員番号だけを残す。
# 社員番号欄に誤って入力したパスワードを記録しないため（accounts/login_identifiers.py）。
AXES_USERNAME_CALLABLE = "accounts.login_identifiers.axes_username"

# 試行記録の POST 内容から社員番号欄の値も伏せる（password は django-axes が既定で伏せる）。
AXES_SENSITIVE_PARAMETERS = ["username"]

# U07：ロック中は日本語の共通案内を表示する（既定の英文テキストを使わない）。
# ログイン画面の login.js には同じ案内を JSON で返す（accounts/lockout.py）。
AXES_LOCKOUT_CALLABLE = "accounts.lockout.lockout_response"


# ---------------------------------------------------------------------------
# QR 社員証・QR 打刻（要件定義書 22章）
# ---------------------------------------------------------------------------


def _comma_list(name):
    return [value.strip() for value in os.environ.get(name, "").split(",") if value.strip()]


# QR 社員証の暗号鍵（Fernet 鍵。先頭が現在の鍵、2つ目以降は読み取り専用の旧鍵）。
# DB・Git とは別に、環境変数（開発では .env）で渡す。未設定なら QR の発行・表示・打刻を止める。
#   生成：python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
QR_CARD_ENCRYPTION_KEYS = _comma_list("QR_CARD_ENCRYPTION_KEY")

# QR 社員証の失効・端末の無効化を DB の外に残す台帳（復元対象外。11章）。
QR_LEDGER_PATH = Path(
    os.getenv("QR_LEDGER_PATH", str(BASE_DIR / ".local" / "qr-ledger.json"))
)

# 失敗回数の制限（既定は連続 5 回で 15 分）。
QR_FAILURE_LIMIT = int(os.getenv("QR_FAILURE_LIMIT", "5"))
QR_LOCKOUT_MINUTES = int(os.getenv("QR_LOCKOUT_MINUTES", "15"))

# 打刻端末の登録・無効化、AI 機能設定の変更ができる運用担当（社員番号のカンマ区切り）。
# 有効な業務管理者であることも必要。
OPERATIONS_STAFF_NUMBERS = _comma_list("OPERATIONS_STAFF_NUMBERS")


# ---------------------------------------------------------------------------
# 社員別勤怠分析・Gemini 連携（要件定義書 23章）
#
# 本番（settings_production）は常に無効。架空データ専用の開発・検証環境でだけ、
# AI_ANALYSIS_ENABLED=True と AI_DATA_MODE=synthetic を両方指定したときに Gemini を呼び出す。
# ---------------------------------------------------------------------------

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
# 許可リスト。指定値が許可リストにない場合は呼び出さない。
GEMINI_ALLOWED_MODELS = ["gemini-2.5-flash", "gemini-2.5-flash-lite"]
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
AI_ANALYSIS_ENABLED = os.environ.get("AI_ANALYSIS_ENABLED", "False").lower() == "true"
AI_DATA_MODE = os.environ.get("AI_DATA_MODE", "off").strip().lower() or "off"
# 開発・検証の日次上限（既定 10 回）。確認した無料枠の日次上限の小さい方を使う。
AI_DAILY_LIMIT = int(os.environ.get("AI_DAILY_LIMIT", "10"))
# Google AI Studio で確認した無料枠の日次上限。未設定（確認できない）なら呼び出さない。
AI_FREE_TIER_DAILY_LIMIT = int(os.environ.get("AI_FREE_TIER_DAILY_LIMIT", "0") or 0)
# 生成を許可した利用者（18歳以上の確認済み。社員番号のカンマ区切り）。
AI_ALLOWED_USERS = _comma_list("AI_ALLOWED_USERS")
# 生成結果の保有期間（日）。
AI_RESULT_RETENTION_DAYS = int(os.environ.get("AI_RESULT_RETENTION_DAYS", "180"))
# 環境の区分（画面の表示に使う）。本番では production。
APP_ENVIRONMENT = os.environ.get("APP_ENVIRONMENT", "development")
