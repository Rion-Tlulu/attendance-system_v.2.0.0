"""scripts/serve_lan.py のテスト（同じ Wi-Fi のスマートフォンから使うための HTTPS サーバー）。"""

import importlib.util
import socket
import ssl
import tempfile
import threading

from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase


def _load_script():
    """scripts/ はパッケージではないため、ファイルパスから読み込む。"""

    path = Path(settings.BASE_DIR) / "scripts" / "serve_lan.py"
    spec = importlib.util.spec_from_file_location("serve_lan_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _scheme_application(environ, start_response):
    body = environ["wsgi.url_scheme"].encode()
    start_response("200 OK", [("Content-Length", str(len(body)))])
    return [body]


class ServeLanTests(SimpleTestCase):
    def setUp(self):
        self.script = _load_script()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def test_only_lan_addresses_are_accepted(self):
        self.assertEqual(self.script.check_lan_address("192.168.0.21"), "192.168.0.21")

        for value in ("0.0.0.0", "8.8.8.8", "example.com"):
            with self.subTest(value=value):
                with self.assertRaises(self.script.LanServerError):
                    self.script.check_lan_address(value)

    def test_certificate_is_reused_until_the_address_changes(self):
        certificate, key = self.script.ensure_certificate("192.168.0.21", self.directory)
        first = certificate.read_bytes()

        self.script.ensure_certificate("192.168.0.21", self.directory)
        self.assertEqual(certificate.read_bytes(), first)

        self.script.ensure_certificate("192.168.0.22", self.directory)
        self.assertNotEqual(certificate.read_bytes(), first)
        self.assertTrue(self.script.certificate_is_usable(certificate, key, "192.168.0.22"))
        self.assertFalse(self.script.certificate_is_usable(certificate, key, "192.168.0.21"))

    def test_requests_are_treated_as_https(self):
        certificate, key = self.script.ensure_certificate("127.0.0.1", self.directory)
        server = self.script.create_server(
            "127.0.0.1", 0, _scheme_application, certificate, key
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        context = ssl.create_default_context(cafile=str(certificate))
        response = b""

        # 接続が閉じるまで読むと、サーバー側のアクセスログの出力も終わっている。
        with self.assertLogs("django.server", "INFO"):
            with socket.create_connection(server.server_address, timeout=10) as raw:
                with context.wrap_socket(raw, server_hostname="127.0.0.1") as client:
                    client.sendall(
                        b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
                    )
                    while chunk := client.recv(4096):
                        response += chunk

        self.assertTrue(response.startswith(b"HTTP/1.1 200"))
        self.assertTrue(response.endswith(b"https"))
