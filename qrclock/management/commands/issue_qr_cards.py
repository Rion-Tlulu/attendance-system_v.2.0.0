"""既存の全社員に社員証を発行する（v1.5.8 からの移行）。

    python manage.py issue_qr_cards --dry-run
    python manage.py issue_qr_cards

利用中で退社していない社員（業務管理者を含む）のうち、これまで一度も発行していない人が対象。
再実行しても重複せず、失効した社員証は復活させない。新しく登録した社員には登録時に発行する。
"""

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from qrclock import keys, services


class Command(BaseCommand):
    help = "発行履歴のない利用中の全社員に、社員証QRコードを発行します。"

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="対象の人数だけを表示する")

    def handle(self, *args, **options):
        if not keys.is_available():
            raise CommandError("暗号鍵がありません。先に manage.py create_qr_key を実行してください。")
        candidates = [
            employee for employee in get_user_model().objects.select_related("employment_info").filter(
                is_active=True, qr_cards__isnull=True,
            ).order_by("employee_number")
            if services.can_hold_card(employee)
        ]
        if options["dry_run"]:
            self.stdout.write(f"発行の対象: {len(candidates)}人（発行していません）")
            return
        issued = 0
        for employee in candidates:
            _, created = services.issue_card(
                employee_id=employee.pk, actor=None, reason="v2.0.0 への移行による発行",
                details={"route": "issue_qr_cards"},
            )
            issued += created
        self.stdout.write(f"社員証を発行しました: {issued}人")
