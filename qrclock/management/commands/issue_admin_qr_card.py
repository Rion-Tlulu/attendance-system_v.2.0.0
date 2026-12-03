"""業務管理者の社員証を発行・再発行する（22章の運用経路）。

システム運用担当が、対象者以外の業務管理者の承認と理由を指定して実行する。

    python manage.py issue_admin_qr_card --employee-number 10002 --approver-number 10001 --reason "新規発行"

発行後の表示・PNG保存・印刷は、許可リストの運用担当が社員詳細（A08）で行う。
"""

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from qrclock import services


class Command(BaseCommand):
    help = "業務管理者の社員証を発行します（別の業務管理者の承認が必要）。"

    def add_arguments(self, parser):
        parser.add_argument("--employee-number", required=True, help="発行する業務管理者の社員番号")
        parser.add_argument("--approver-number", required=True, help="承認した別の業務管理者の社員番号")
        parser.add_argument("--reason", required=True, help="発行の理由（500文字以内）")

    def handle(self, *args, **options):
        if options["employee_number"] == options["approver_number"]:
            raise CommandError("承認者は、対象者以外の業務管理者にしてください。")
        Employee = get_user_model()
        with transaction.atomic():
            target = Employee.objects.select_for_update().filter(
                employee_number=options["employee_number"],
            ).first()
            approver = Employee.objects.filter(employee_number=options["approver_number"]).first()
            if target is None or not target.is_business_admin or target.is_staff or target.is_superuser:
                raise CommandError("対象は業務管理者の社員に限ります。一般社員は社員詳細で発行してください。")
            if approver is None or not (approver.is_active and approver.is_business_admin):
                raise CommandError("承認者は利用中の業務管理者を指定してください。")
            current = services.active_card(target)
            try:
                services.issue_card(
                    employee_id=target.pk, actor=approver, reason=options["reason"],
                    replace_card_id=current.pk if current else None,
                    details={"route": "issue_admin_qr_card"},
                )
            except services.QrCardError as exc:
                raise CommandError(str(exc)) from exc
        self.stdout.write("社員証を再発行しました。" if current else "社員証を発行しました。")
