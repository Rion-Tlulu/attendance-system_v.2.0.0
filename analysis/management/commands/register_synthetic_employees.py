"""登録済みの社員が、すべて架空データであることを確認して記録する（AI分析の検証環境だけ）。

    python manage.py register_synthetic_employees --operator-number 10001 --confirm-fictional --reason "デモ用の架空社員"

ここで記録した社員の集計値だけを Gemini へ送信できる。画面からは切り替えられない。
実在の社員が1人でもいる DB では実行しないこと。後から登録した社員は対象外のままになる。
"""

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from analysis.models import SyntheticEmployee
from auditlog.models import AuditLog
from qrclock.services import is_operator


class Command(BaseCommand):
    help = "登録済みの社員を、架空データとして記録します（検証環境だけ）。"

    def add_arguments(self, parser):
        parser.add_argument("--operator-number", required=True, help="確認した運用担当の社員番号")
        parser.add_argument("--reason", required=True, help="架空データであることを確認した内容")
        parser.add_argument("--confirm-fictional", action="store_true",
                            help="全社員が架空であることを確認した")

    def handle(self, *args, **options):
        if settings.AI_PRODUCTION or settings.AI_DATA_MODE != "synthetic":
            raise CommandError("AI_DATA_MODE=synthetic の検証環境だけで実行できます。")
        if not options["confirm_fictional"]:
            raise CommandError("全社員が架空であることを確認し、--confirm-fictional を付けてください。")
        Employee = get_user_model()
        operator = Employee.objects.filter(employee_number=options["operator_number"]).first()
        if operator is None or not is_operator(operator):
            raise CommandError("OPERATIONS_EMPLOYEE_NUMBERS に登録した、利用中の業務管理者を指定してください。")
        reason = options["reason"].strip()[:500]
        with transaction.atomic():
            targets = list(Employee.objects.filter(synthetic_mark__isnull=True))
            SyntheticEmployee.objects.bulk_create(
                SyntheticEmployee(employee=employee, reason=reason) for employee in targets
            )
            AuditLog.objects.create(
                actor=operator, action=AuditLog.Action.AI_SETTING, target_model="SyntheticEmployee",
                before_data={}, after_data={"count": len(targets)}, reason=reason, details={},
            )
        self.stdout.write(f"架空データとして記録しました: {len(targets)}人")
