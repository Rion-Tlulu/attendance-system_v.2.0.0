"""社員情報が変わったら、古い社員証を同じトランザクションで失効させる（25章）。

対象は利用停止、社員番号・氏名・部署の変更、初期パスワードの再発行、退社日の経過。
本人の通常のパスワード変更と、管理権限だけの取消では失効させない。
シグナルを通らない更新があっても、表示・打刻のたびに idcards.services で確認し直す。
"""

from django.contrib.auth import get_user_model
from django.db.models.signals import post_save
from django.dispatch import receiver

from accounts.audit_context import current_actor
from management.models import EmploymentInfo

from .services import revoke_if_outdated


@receiver(post_save, sender=get_user_model(), dispatch_uid="idcards_employee_changed")
def employee_changed(sender, instance, created, raw=False, **kwargs):
    if not created and not raw:
        revoke_if_outdated(instance.pk, actor=current_actor.get())


@receiver(post_save, sender=EmploymentInfo, dispatch_uid="idcards_employment_changed")
def employment_changed(sender, instance, raw=False, **kwargs):
    if not raw:
        revoke_if_outdated(instance.employee_id, actor=current_actor.get())
