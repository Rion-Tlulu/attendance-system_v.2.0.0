"""利用停止にした社員の社員証を失効させる（再有効化しても復活させない）。"""

from django.contrib.auth import get_user_model
from django.db.models.signals import post_save
from django.dispatch import receiver

from accounts.audit_context import current_actor


@receiver(post_save, sender=get_user_model(), dispatch_uid="qrclock_revoke_on_deactivation")
def revoke_card_on_deactivation(sender, instance, created, update_fields=None, **kwargs):
    if created or instance.is_active:
        return
    if update_fields is not None and "is_active" not in update_fields:
        return
    from .services import active_card, revoke_card

    card = active_card(instance)
    if card is not None:
        revoke_card(card, actor=current_actor.get(), reason="利用停止による失効")
