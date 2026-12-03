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
    # 社員証QRコード打刻
    "qrclock",
    # 社員ごとの勤怠状況AI分析
    "analysis",
    # 監査ログ
    "auditlog",
    # 通知関連
    "notifications.apps.NotificationsConfig",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "accounts.audit_context.AuditActorMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "qrclock.middleware.SharedTerminalSessionMiddleware",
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


# ==========================================
# 社員証QRコード打刻（22章）
# ==========================================

# 社員証の識別子を暗号化する鍵と、端末・社員証の失効記録。どちらも DB の外に置く。
QR_CARD_KEY_PATH = Path(
    os.getenv("QR_CARD_KEY_PATH", str(BASE_DIR / ".local" / "qr-card-keys.json"))
)
QR_REVOCATION_LEDGER_PATH = Path(
    os.getenv("QR_REVOCATION_LEDGER_PATH", str(BASE_DIR / ".local" / "qr-revocations.json"))
)

# True にすると、運用担当が登録した端末だけで QRコード打刻を使える。
# 既定では登録を求めず、どの PC でも QR画面を開いたときに自動で登録する。
QR_REQUIRE_TERMINAL_REGISTRATION = (
    os.getenv("QR_REQUIRE_TERMINAL_REGISTRATION", "False").strip().lower() == "true"
)

# 端末管理（A09）と AI機能設定（A13）を変更できる運用担当の社員番号（カンマ区切り）。
# 業務管理者の権限も必要。未設定なら、だれも変更できない。
OPERATIONS_EMPLOYEE_NUMBERS = frozenset(
    number.strip()
    for number in os.getenv("OPERATIONS_EMPLOYEE_NUMBERS", "").split(",")
    if number.strip()
)


# ==========================================
# 勤怠状況のAI分析（23章）
# ==========================================

# Gemini は架空データ専用の検証環境だけで使う。既定は無効で、集計と定型要約だけを表示する。
# 本番（settings_production）では、環境変数にかかわらず無効にする。
AI_PRODUCTION = False
AI_DATA_MODE = os.getenv("AI_DATA_MODE", "off").strip().lower()
AI_ANALYSIS_ENABLED = os.getenv("AI_ANALYSIS_ENABLED", "False").strip().lower() == "true"
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL_ALLOWLIST = ("gemini-3.5-flash-lite", "gemini-3.6-flash")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", GEMINI_MODEL_ALLOWLIST[0]).strip()
GEMINI_BASE_URL = ""  # テストで模擬APIに接続するときだけ使う
AI_REGION = os.getenv("AI_REGION", "").strip().upper()

if AI_DATA_MODE not in {"off", "synthetic"}:
    raise ImproperlyConfigured("AI_DATA_MODE は off または synthetic を指定してください。")


def _non_negative_int(name, default):
    value = os.getenv(name, "").strip() or str(default)
    if not value.isascii() or not value.isdecimal():
        raise ImproperlyConfigured(f"{name} は0以上の整数を指定してください。")
    return int(value)


AI_DAILY_LIMIT = _non_negative_int("AI_DAILY_LIMIT", 10)
# Google AI Studio で確認した、無料枠の1日の上限。未確認（0）のままでは送信しない。
AI_FREE_TIER_DAILY_LIMIT = _non_negative_int("AI_FREE_TIER_DAILY_LIMIT", 0)
# 生成結果を残す日数（最長180日）。
AI_RESULT_RETENTION_DAYS = min(180, _non_negative_int("AI_RESULT_RETENTION_DAYS", 180))
# AI分析の実行を許可した、18歳以上の業務管理者の社員番号（カンマ区切り）。
AI_ALLOWED_EMPLOYEE_NUMBERS = frozenset(
    number.strip()
    for number in os.getenv("AI_ALLOWED_EMPLOYEE_NUMBERS", "").split(",")
    if number.strip()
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
