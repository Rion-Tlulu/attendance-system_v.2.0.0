"""社員証QRコードの暗号鍵を作る（初回の準備）。

    python manage.py create_qr_key

鍵は QR_CARD_KEY_PATH（既定は .local/qr-card-keys.json）に保存する。既にある鍵は変更しない。
鍵を失うと、発行済みの社員証を再表示できない。DB のバックアップとは別の安全な場所に控えること。
"""

from django.conf import settings
from django.core.management.base import BaseCommand

from qrclock import keys


class Command(BaseCommand):
    help = "社員証QRコードの暗号鍵を作ります（既にある鍵は変更しません）。"

    def handle(self, *args, **options):
        if keys.create_key_file():
            self.stdout.write(f"暗号鍵を作成しました: {settings.QR_CARD_KEY_PATH}")
            self.stdout.write("DB のバックアップとは別の安全な場所に控えてください。")
        else:
            self.stdout.write("暗号鍵は既にあります。変更していません。")
