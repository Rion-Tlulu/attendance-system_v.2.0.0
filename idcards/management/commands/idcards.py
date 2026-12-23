"""社員証の運用コマンド（要件定義書 25章の移行と復元）。

  python manage.py idcards status   受付の状態と社員証の件数
  python manage.py idcards close    QR 打刻の受付を停止する
  python manage.py idcards restore  復元時：受付を停止し、専用鍵を更新して全社員証を失効する
  python manage.py idcards open     確認を終えてから受付を再開する
  python manage.py idcards sweep    退社などの失効を記録し、期限切れの暗号文を消す
"""

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from management.numbering_ledger import require_numbering_ready

from ... import keys, services
from ...models import IDCard


class Command(BaseCommand):
    help = "社員証と QR 打刻の受付を管理します。"

    def add_arguments(self, parser):
        parser.add_argument("action", choices=["status", "close", "restore", "open", "sweep"])

    def handle(self, *args, **options):
        action = options["action"]
        if action == "close":
            keys.close_reception()
            self.stdout.write("QR打刻の受付を停止しました。")
        elif action == "restore":
            # 途中で失敗しても受付は停止したままになる。
            keys.close_reception()
            keys.rotate_key()
            count = services.revoke_all(reason="データの復元に伴う失効")
            self.stdout.write(
                f"受付を停止し、専用鍵を更新して、社員証 {count} 件を失効しました。\n"
                "勤怠と採番台帳を照合し、古い画像の拒否と新しい社員証の利用を確認してから、"
                "python manage.py idcards open を実行してください。"
            )
        elif action == "open":
            try:
                require_numbering_ready()
            except ValidationError as exc:
                raise CommandError(f"採番台帳を確認できないため再開できません：{exc.messages[0]}") from exc
            keys.open_reception()
            self.stdout.write("QR打刻の受付を再開しました。")
        elif action == "sweep":
            revoked, cleared = services.sweep_expired()
            self.stdout.write(f"失効={revoked} 暗号文の消去={cleared}")
        else:
            state = "受付中" if keys.reception_is_open() else "停止中"
            unrevoked = IDCard.objects.filter(revoked_at__isnull=True).count()
            self.stdout.write(f"QR打刻={state} 失効していない社員証={unrevoked}件")
