"""QR 社員証・失効台帳の運用コマンド（22章）。

    python manage.py qr_cards issue-missing      既存社員の移行：発行履歴のない利用中の社員に初回カードを発行
    python manage.py qr_cards expire-retired     退社日の翌日を過ぎた社員のカードを失効
    python manage.py qr_cards ledger-sync        DB の失効・無効化を失効台帳へ保全（再実行しても重複しない）
    python manage.py qr_cards verify [--apply]   復元後の照合。--apply で台帳の失効を DB に反映し旧操作IDを無効化
    python manage.py qr_cards suspend --reason … QR 打刻全体を停止（通常打刻は維持）
    python manage.py qr_cards resume             照合・鍵の確認が済んでいれば QR 打刻を再開
    python manage.py qr_cards status             状態の確認

QR の値・画像・暗号鍵は出力しない。
"""

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from qrcards import crypto, ledger
from qrcards import services as qr_services
from qrcards.models import QrCard, QrServiceState


class Command(BaseCommand):
    help = "QR 社員証の移行・失効・失効台帳の照合を行います。"

    def add_arguments(self, parser):
        parser.add_argument(
            "action",
            choices=["issue-missing", "expire-retired", "ledger-sync", "verify", "suspend", "resume", "status"],
        )
        parser.add_argument("--apply", action="store_true", help="verify：台帳の失効を DB に反映する")
        parser.add_argument("--reason", default="", help="suspend：停止の理由")

    def handle(self, *args, **options):
        handler = getattr(self, "_" + options["action"].replace("-", "_"))
        handler(options)

    def _issue_missing(self, options):
        if not crypto.key_available():
            raise CommandError("QR_CARD_ENCRYPTION_KEY が設定されていないため発行できません。")
        Employee = get_user_model()
        issued = skipped = failed = 0
        candidates = Employee.objects.filter(
            is_active=True, is_staff=False, is_superuser=False,
        ).exclude(pk__in=QrCard.objects.values("employee_id")).order_by("pk")
        for employee in candidates:
            if qr_services.retired_by(employee):
                skipped += 1
                continue
            try:
                _, created = qr_services.ensure_initial_card(
                    employee, actor=None, source=QrCard.Source.MIGRATION,
                )
            except qr_services.QrCardError:
                skipped += 1
                continue
            except Exception as exc:  # 1 人の失敗で全体を止めない。再実行で続きから発行する。
                failed += 1
                self.stderr.write(f"社員の内部ID {employee.pk}：発行に失敗しました（{exc.__class__.__name__}）")
                continue
            issued += int(created)
        self.stdout.write(f"初回発行 {issued} 件、対象外 {skipped} 件、失敗 {failed} 件")
        if failed:
            raise CommandError("発行に失敗した社員があります。原因を確認して再実行してください。")

    def _expire_retired(self, options):
        count = qr_services.expire_retired_cards()
        self.stdout.write(f"退社日経過で失効 {count} 件")

    def _ledger_sync(self, options):
        try:
            added = ledger.sync_revocations()
        except ledger.QrLedgerError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(f"失効台帳に追加 {added} 件")

    def _verify(self, options):
        try:
            found = ledger.mismatches()
        except ledger.QrLedgerError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(
            f"台帳と食い違うカード {len(found['cards'])} 件、端末 {len(found['devices'])} 件"
        )
        if options["apply"]:
            result = ledger.apply_to_database()
            self.stdout.write(
                f"反映：カード失効 {result['cards']} 件、端末無効化 {result['devices']} 件、"
                f"旧操作ID無効化 {result['operations']} 件"
            )
        elif found["cards"] or found["devices"]:
            self.stdout.write("--apply を付けて実行すると、台帳の失効を DB に反映します。")
        if not crypto.key_available():
            self.stdout.write("暗号鍵：利用できません（QR 打刻は停止したままです）")
        else:
            self.stdout.write("暗号鍵：利用できます")

    def _suspend(self, options):
        reason = options["reason"].strip()
        if not reason:
            raise CommandError("--reason で停止の理由を指定してください。")
        QrServiceState.objects.update_or_create(
            pk=1, defaults={"suspended": True, "reason": reason[:500], "changed_at": timezone.now()},
        )
        self.stdout.write("QR 打刻を停止しました。通常ログインでの打刻は使えます。")

    def _resume(self, options):
        found = ledger.mismatches()
        if found["cards"] or found["devices"]:
            raise CommandError("失効台帳との照合が済んでいません。qr_cards verify --apply を実行してください。")
        if not crypto.key_available():
            raise CommandError("暗号鍵を利用できないため再開できません。")
        QrServiceState.objects.update_or_create(
            pk=1, defaults={"suspended": False, "reason": "", "changed_at": timezone.now()},
        )
        self.stdout.write("QR 打刻を再開しました。")

    def _status(self, options):
        message = qr_services.service_suspended()
        self.stdout.write(f"QR 打刻：{'停止中（' + message + '）' if message else '利用できます'}")
        self.stdout.write(
            f"有効カード {QrCard.objects.filter(status=QrCard.Status.ACTIVE).count()} 件、"
            f"失効カード {QrCard.objects.filter(status=QrCard.Status.REVOKED).count()} 件"
        )
        try:
            self.stdout.write(f"失効台帳：{'保全済み' if ledger.is_synced() else '未保全あり（ledger-sync を実行）'}")
        except ledger.QrLedgerError as exc:
            self.stdout.write(f"失効台帳：{exc}")
