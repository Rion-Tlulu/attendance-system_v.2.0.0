"""
同じ Wi-Fi（LAN）内のスマートフォンやタブレットから使うための HTTPS サーバー。

対応コマンド：
    python scripts/serve_lan.py
    python scripts/serve_lan.py --port 9443
    python scripts/serve_lan.py --host 192.168.0.10   # IP を自動で選べない場合

目的：
    1. この PC の LAN 内 IP アドレスだけで待ち受ける（インターネットには公開しない）
    2. スマートフォンのカメラは HTTPS でしか使えないため、自己署名の証明書を作って使う
    3. 公開用の設定（config.settings_production）で動かし、DEBUG は無効にする

データ：
    PC で使っている DB・採番台帳・社員証の鍵をそのまま使う。
    証明書と秘密鍵は .local/lan-https/ に作る（Git の管理対象外）。

注意：
    社内・自宅の信頼できるネットワークで、確認やデモに使うための簡易サーバー。
    常時の運用や外部への公開には使わない。
"""

import argparse
import datetime
import ipaddress
import os
import socket
import ssl
import sys

from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
CERTIFICATE_DIR = PROJECT_ROOT / ".local" / "lan-https"
DEFAULT_PORT = 8443
# iOS が受け付ける期間の範囲に収める。期限が近づいたら起動時に作り直す。
CERTIFICATE_DAYS = 397


class LanServerError(Exception):
    """利用者に原因をそのまま表示して終了する。"""


def detect_lan_address():
    """外部への接続に使うネットワークの IPv4 アドレスを返す（パケットは送らない）。"""

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 80))  # 文書用の予約アドレス
            return probe.getsockname()[0]
        except OSError as error:
            raise LanServerError(
                "ネットワークに接続されていません。Wi-Fi に接続してから実行してください。"
            ) from error


def check_lan_address(value):
    """LAN 内のアドレスだけを許可する。全アドレスやグローバル IP では待ち受けない。"""

    try:
        address = ipaddress.IPv4Address(value)
    except ValueError as error:
        raise LanServerError(f"IPv4 アドレスを指定してください: {value}") from error

    if address.is_unspecified or not address.is_private:
        raise LanServerError(
            f"{value} は LAN 内のアドレスではないため、待ち受けを開始しません。"
        )

    return str(address)


def certificate_is_usable(certificate_path, key_path, host):
    """保存済みの証明書を、この IP アドレスでそのまま使えるかを返す。"""

    from cryptography import x509

    try:
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(certificate_path, key_path)
        certificate = x509.load_pem_x509_certificate(certificate_path.read_bytes())
        names = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    except (OSError, ValueError, x509.ExtensionNotFound):
        return False

    tomorrow = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1)

    return (
        ipaddress.ip_address(host) in names.value.get_values_for_type(x509.IPAddress)
        and certificate.not_valid_after_utc > tomorrow
    )


def ensure_certificate(host, directory=CERTIFICATE_DIR):
    """証明書と秘密鍵のパスを返す。無い・期限切れ・IP が変わった場合は作り直す。"""

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    certificate_path = directory / "cert.pem"
    key_path = directory / "key.pem"

    if certificate_is_usable(certificate_path, key_path, host):
        return certificate_path, key_path

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "attendance-lan")])
    now = datetime.datetime.now(datetime.timezone.utc)

    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=CERTIFICATE_DAYS))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(host))]),
            critical=False,
        )
        # この証明書で別の証明書に署名できないようにする。
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .sign(key, hashes.SHA256())
    )

    directory.mkdir(parents=True, exist_ok=True)
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    certificate_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))

    return certificate_path, key_path


def configure_environment(host):
    """公開用の設定を、この IP アドレス向けに読み込むための環境変数を用意する。"""

    os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings_production"
    os.environ["DJANGO_ALLOWED_HOSTS"] = host
    os.environ["DJANGO_CSRF_TRUSTED_ORIGINS"] = ""
    os.environ["DJANGO_TRUST_PROXY_SSL_HEADER"] = "false"
    # 自己署名の証明書では HSTS を使わない。ブラウザーに記憶させると警告を越えられなくなる。
    os.environ["DJANGO_HSTS_SECONDS"] = "0"


def create_server(host, port, application, certificate_path, key_path):
    """HTTPS で待ち受けるサーバーを作る。"""

    from django.core.servers.basehttp import ThreadedWSGIServer, WSGIRequestHandler

    class HttpsRequestHandler(WSGIRequestHandler):
        def get_environ(self):
            environ = super().get_environ()
            # request.is_secure() と CSRF の Origin 確認が https として扱う。
            environ["HTTPS"] = "on"
            return environ

    class HttpsServer(ThreadedWSGIServer):
        def handle_error(self, request, client_address):
            # 証明書の警告画面で切断された接続や、http でのアクセスは異常として扱わない。
            if not isinstance(sys.exc_info()[1], (ssl.SSLError, ConnectionError, TimeoutError)):
                super().handle_error(request, client_address)

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(certificate_path, key_path)

    # Windows では再利用を許可すると、使用中のポートでも重ねて起動できてしまう。
    server = HttpsServer((host, port), HttpsRequestHandler, allow_reuse_address=os.name != "nt")
    server.set_app(application)
    # ハンドシェイクは接続ごとのスレッドで行い、1台の遅れで受付が止まらないようにする。
    server.socket = context.wrap_socket(
        server.socket, server_side=True, do_handshake_on_connect=False
    )

    return server


def load_application():
    """Django を読み込み、静的ファイルも返す WSGI アプリケーションを返す。"""

    sys.path.insert(0, str(PROJECT_ROOT))

    import django

    from django.core.exceptions import ImproperlyConfigured

    try:
        django.setup()
    except ImproperlyConfigured as error:
        raise LanServerError(str(error)) from error

    from django.contrib.staticfiles.handlers import StaticFilesHandler
    from django.core.wsgi import get_wsgi_application

    from config.db_errors import pending_migrations

    if pending_migrations():
        raise LanServerError(
            "データベースの更新が適用されていません。"
            "バックアップを取ってから python manage.py migrate を実行してください。"
        )

    return StaticFilesHandler(get_wsgi_application())


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="同じ Wi-Fi 内のスマートフォンから使うための HTTPS サーバー"
    )
    parser.add_argument("--host", help="待ち受ける LAN 内の IPv4 アドレス（既定は自動）")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="ポート番号（既定 8443）")
    options = parser.parse_args(argv)

    try:
        host = check_lan_address(options.host or detect_lan_address())
        configure_environment(host)
        application = load_application()
        certificate_path, key_path = ensure_certificate(host)

        try:
            server = create_server(host, options.port, application, certificate_path, key_path)
        except OSError as error:
            raise LanServerError(
                f"{host}:{options.port} で待ち受けを開始できません（{error}）。"
                "ほかのプログラムが使っている場合は --port で別の番号を指定してください。"
            ) from error
    except LanServerError as error:
        print(error, file=sys.stderr)
        return 1

    print(
        f"\nスマートフォンを同じ Wi-Fi につないで、次のアドレスを開いてください。\n\n"
        f"    https://{host}:{options.port}/\n\n"
        "・最初に証明書の警告が出ます（この PC が自分で作った証明書のため）。\n"
        "  アドレスが上と同じことを確認してから、詳細を表示して先へ進んでください。\n"
        "・Windows のファイアウォールの確認が出たら、信頼できるネットワークに限って許可してください。\n"
        "・終了は Ctrl+C です。使い終わったら停止してください。\n",
        flush=True,
    )

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("停止しました。")
    finally:
        server.server_close()

    return 0


if __name__ == "__main__":
    sys.exit(main())
