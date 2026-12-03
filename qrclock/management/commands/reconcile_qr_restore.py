"""バックアップから復元した後に、端末・社員証の失効を照合して QR打刻を再開する（11章）。

    python manage.py reconcile_qr_restore --operator-number 10001 --reason "12/3 の復元"

scripts/backup_sqlite.py で作ったバックアップは、復元すると QR打刻と共用端末が停止した状態で始まる。
失効記録を失った場合だけ --reset を付ける（すべての端末と社員証を失効させ、登録し直す）。
"""

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from qrclock import preservation
from qrclock.services import is_operator


class Command(BaseCommand):
    help = "復元後に、端末・社員証の失効記録を照合して QR打刻を再開します。"

    def add_arguments(self, parser):
        parser.add_argument("--operator-number", required=True, help="実行する運用担当の社員番号")
        parser.add_argument("--reason", required=True, help="復元の理由")
        parser.add_argument("--reset", action="store_true",
                            help="失効記録を失ったとき、すべての端末と社員証を失効させて作り直す")

    def handle(self, *args, **options):
        operator = get_user_model().objects.filter(
            employee_number=options["operator_number"],
        ).first()
        if operator is None or not is_operator(operator):
            raise CommandError("OPERATIONS_EMPLOYEE_NUMBERS に登録した、利用中の業務管理者を指定してください。")
        try:
            result = preservation.reconcile(
                operator=operator, reason=options["reason"].strip()[:400], reset=options["reset"],
            )
        except preservation.PreservationError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(
            f"照合が完了しました。失効させた端末 {result['disabled']}台・社員証 {result['revoked']}枚。"
        )
