"""実際の環境変数や DB を使用せずに本番用設定を検証する。"""

import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase


class ProductionSecurityTests(SimpleTestCase):
    def load(self, code="import config.settings_production", **overrides):
        with tempfile.TemporaryDirectory() as root:
            env = {
                **{k: v for k, v in os.environ.items() if not k.startswith("DJANGO_")},
                "PYTHON_DOTENV_DISABLED": "1",
                "DJANGO_SETTINGS_MODULE": "config.settings_production",
                "DJANGO_SECRET_KEY": secrets.token_urlsafe(64),
                "DJANGO_ALLOWED_HOSTS": "demo.example.invalid",
                "DJANGO_SQLITE_PATH": str(Path(root) / "test.sqlite3"),
                "NUMBERING_LEDGER_PATH": str(Path(root) / "ledger.json"),
                **overrides,
            }
            return subprocess.run(
                [sys.executable, "-c", code], env=env, cwd=settings.BASE_DIR,
                capture_output=True, timeout=60,
            )

    def test_insecure_settings_rejected(self):
        for overrides in (
            {"DJANGO_SECRET_KEY": ""},
            {"DJANGO_ALLOWED_HOSTS": "*"},
            {"DJANGO_TRUST_PROXY_SSL_HEADER": "invalid"},
            {"NUMBERING_LEDGER_PATH": str(settings.BASE_DIR / "static" / "ledger.json")},
            {"NUMBERING_LEDGER_PATH": str(settings.BASE_DIR / "staticfiles" / "ledger.json")},
            {"NUMBERING_LEDGER_PATH": str(settings.BASE_DIR / "db.sqlite3"),
             "DJANGO_SQLITE_PATH": str(settings.BASE_DIR / "db.sqlite3")},
        ):
            with self.subTest(setting=list(overrides)):
                result = self.load(**overrides)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"ImproperlyConfigured", result.stderr)

    def test_private_values_excluded_from_exception_report(self):
        result = self.load("""
import django
import sys
django.setup()
from django.test import RequestFactory
from django.views.debug import ExceptionReporter

request = RequestFactory().post("/", {"reason": "private-form-marker"})
request.COOKIES["saved_login"] = "private-cookie-marker"
request.META["CSRF_COOKIE"] = "private-csrf-marker"
try:
    local_value = "private-local-marker"
    raise RuntimeError("diagnostic-marker")
except RuntimeError:
    report = ExceptionReporter(request, *sys.exc_info()).get_traceback_text()
assert "diagnostic-marker" in report
assert "private-form-marker" not in report
assert "private-cookie-marker" not in report
assert "private-csrf-marker" not in report
assert "private-local-marker" not in report
assert request.POST["reason"] == "private-form-marker"
assert request.COOKIES["saved_login"] == "private-cookie-marker"
""")
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))

    def test_production_redirect_and_csrf_error_headers(self):
        result = self.load("""
import django
django.setup()
from django.conf import settings
from django.test import Client
from django.urls import reverse
client = Client(enforce_csrf_checks=True, HTTP_HOST='demo.example.invalid')
url = reverse('accounts:login')
assert not settings.DEBUG
assert client.get(url).status_code == 301
response = client.post(url, secure=True)
assert response.status_code == 403
assert 'no-store' in response.headers['Cache-Control']
assert "frame-ancestors 'none'" in response.headers['Content-Security-Policy']
assert response.headers['X-Frame-Options'] == 'DENY'
assert 'max-age=' in response.headers['Strict-Transport-Security']
assert response.headers['X-Content-Type-Options'] == 'nosniff'
assert response.headers['Referrer-Policy'] == 'same-origin'
assert settings.SESSION_COOKIE_SECURE and settings.CSRF_COOKIE_SECURE
assert settings.SESSION_COOKIE_HTTPONLY
""", DJANGO_DEBUG="True")
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
