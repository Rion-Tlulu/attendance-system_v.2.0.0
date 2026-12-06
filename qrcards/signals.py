"""QR 社員証の自動失効・再発行と、通常ログイン時の旧 QR 要求の失効（11・22章）。"""

from django.contrib.auth import get_user_model
from django.contrib.auth.signals import user_logged_in
from django.db import transaction
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver
from django.utils import timezone

from management.models import EmploymentInfo

from . import clocking, devices
from .services import is_technical_account, revoke_for_status_change

Employee = get_user_model()


@receiver(post_save, sender=Employee, dispatch_uid="qrcards_status_change")
def card_on_status_change(sender, instance, created, update_fields=None, **kwargs):
    """利用停止で有効カードを失効させ、再有効化後は新しいカードを発行する。

    停止前の値は accounts.signals.capture_active_before が保存している。
    失効は停止と同じトランザクションで行う（停止が取り消されれば失効も取り消される）。
    """
    if created or is_technical_account(instance):
        return
    if update_fields is not None and "is_active" not in update_fields:
        return
    previous = getattr(instance, "_previous_is_active", None)
    if previous is True and not instance.is_active:
        revoke_for_status_change(instance, reason="利用停止のため失効")
    elif previous is False and instance.is_active:
        employee_id = instance.pk

        def _issue():
            from .services import try_reactivation_issue

            try_reactivation_issue(Employee.objects.get(pk=employee_id))

        transaction.on_commit(_issue)


@receiver(pre_save, sender=EmploymentInfo, dispatch_uid="qrcards_leave_date_change")
def card_on_leave_date_change(sender, instance, **kwargs):
    """退社日の翌日を過ぎてカードが失効した後に退社日を変更しても、旧カードを復活させない。"""
    if not instance.pk:
        return
    previous = sender.objects.filter(pk=instance.pk).values_list("leave_date", flat=True).first()
    if previous is not None and timezone.localdate() > previous and instance.leave_date != previous:
        with transaction.atomic():
            revoke_for_status_change(instance.employee, reason="退社日の翌日を過ぎたため失効")


@receiver(user_logged_in, dispatch_uid="qrcards_expire_on_login")
def expire_qr_requests_on_login(sender, request, user, **kwargs):
    """QR 読取画面を別タブに残したまま通常ログインした場合、旧 QR 要求を拒否する（T20）。"""
    if request is None:
        return
    clocking.expire_browser_operations(clocking.browser_token(request))
    devices.bump_generation_on_login(request)

