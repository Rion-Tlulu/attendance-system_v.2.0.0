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
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "")
if not SECRET_KEY.strip():
    raise ImproperlyConfigured("DJANGO_SECRET_KEY を設定してください。")

# 秘密鍵を作り直すときに、古い鍵をしばらく検証用に残す（カンマ区切り）。
# 署名付きの値（番号保全記録・確認チケットなど）が、鍵の交換直後も検証できるようにする。
SECRET_KEY_FALLBACKS = [
    key.strip()
    for key in os.environ.get("DJANGO_SECRET_KEY_FALLBACKS", "").split(",")
    if key.strip()
]

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = os.getenv("DJANGO_DEBUG", "False").lower() == "true"

ALLOWED_HOSTS = ["127.0.0.1", "localhost"]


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
    # デジタル社員証と QR 打刻
    "idcards.apps.IdcardsConfig",
    # AI勤怠分析（同じPCの Ollama）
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
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "accounts.middleware.InitialPasswordRequiredMiddleware",
    "notifications.middleware.NotificationDestinationMiddleware",
    "axes.middleware.AxesMiddleware",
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
            ]
        },
    }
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
        "OPTIONS": {"transaction_mode": "IMMEDIATE", "timeout": 20},
    }
}

NUMBERING_LEDGER_PATH = Path(
    os.getenv("NUMBERING_LEDGER_PATH", str(BASE_DIR / ".local" / "numbering-ledger.json"))
)

# 社員証の専用鍵。DB と別のファイルに置く（最初の発行時に自動で作る）。
IDCARD_KEY_PATH = Path(os.getenv("IDCARD_KEY_PATH", str(BASE_DIR / ".local" / "idcard.key")))

# AI勤怠分析（要件定義書 27〜31章）。送信先は analysis/ollama.py で 127.0.0.1:11434 に固定する。
# モデルの名称とダイジェストを登録し、架空データで試してから有効にする（docs/local-setup.md）。
AI_ANALYSIS_ENABLED = os.getenv("AI_ANALYSIS_ENABLED", "False").strip().lower() == "true"
AI_ANALYSIS_MODEL = os.getenv("AI_ANALYSIS_MODEL", "").strip()
AI_ANALYSIS_MODEL_DIGEST = os.getenv("AI_ANALYSIS_MODEL_DIGEST", "").strip().lower()
AI_ANALYSIS_TIMEOUT_SECONDS = 60
# 同時に1件だけ実行するためのロック。未設定なら一時フォルダーに置き、同じPCのサーバーで共有する。
AI_ANALYSIS_LOCK_PATH = os.getenv("AI_ANALYSIS_LOCK_PATH", "").strip()


# Password validation
# https://docs.djangoproject.com/en/5.2/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": ("django.contrib.auth.password_validation.UserAttributeSimilarityValidator")},
    {
        # 11・15章：本人が設定するパスワードは 8〜16 文字（両端を含む）。
        "NAME": "accounts.validators.PasswordLengthRangeValidator",
        "OPTIONS": {"min_length": 8, "max_length": 16},
    },
    {"NAME": ("django.contrib.auth.password_validation.CommonPasswordValidator")},
    {"NAME": ("django.contrib.auth.password_validation.NumericPasswordValidator")},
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

STATICFILES_DIRS = [BASE_DIR / "static"]

# Default primary key field type
# https://docs.djangoproject.com/en/5.2/ref/settings/#default-auto-field

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

AUTH_USER_MODEL = "accounts.Employee"

LOGIN_URL = "accounts:login"

LOGIN_REDIRECT_URL = "attendance:home"

LOGOUT_REDIRECT_URL = "accounts:login"

SESSION_ENGINE = "accounts.sessions"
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

AXES_LOCKOUT_PARAMETERS = [["username", "ip_address"]]

AXES_USERNAME_FORM_FIELD = "username"

# 試行記録（AccessAttempt）には登録済みの社員番号だけを残す。
# 社員番号欄に誤って入力したパスワードを記録しないため（accounts/login_identifiers.py）。
AXES_USERNAME_CALLABLE = "accounts.login_identifiers.axes_username"

# 失敗記録の送信値やログに認証情報・遷移先の検索条件を残さない。
# password は django-axes が常に伏せる。
AXES_SENSITIVE_PARAMETERS = [
    "username",
    "employee_number",
    "ip_address",
    "csrfmiddlewaretoken",
    "next",
    "old_password",
    "new_password1",
    "new_password2",
    "sessionid",
    "saved_login",
]

# U07：ロック中は日本語の共通案内を表示する（既定の英文テキストを使わない）。
# ログイン画面の login.js には同じ案内を JSON で返す（accounts/lockout.py）。
AXES_LOCKOUT_CALLABLE = "accounts.lockout.lockout_response"
