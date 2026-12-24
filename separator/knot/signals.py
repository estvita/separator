from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver
from django.utils import timezone

from separator.olx.models import OlxUser
from separator.olx.utils import activate_task
from separator.telegram.models import Bot as TelegramBot
from separator.waba.models import Phone
from separator.waweb.models import Session

from .models import Knot

CHANNEL_SENDERS = {
    Phone: "waba_phone",
    Session: "waweb_session",
    OlxUser: "olx_user",
    TelegramBot: "telegram_bot",
}


def create_knot(sender, instance, created, raw=False, **kwargs):
    if created and not raw:
        Knot.objects.get_or_create(**{CHANNEL_SENDERS[sender]: instance})


for channel_model in CHANNEL_SENDERS:
    post_save.connect(create_knot, sender=channel_model, dispatch_uid=f"knot_create_{channel_model.__name__}")


@receiver(pre_save, sender=Knot)
def remember_previous_date_end(sender, instance, **kwargs):
    instance._previous_date_end = None
    if instance.pk:
        previous = sender.objects.filter(pk=instance.pk).only("date_end").first()
        if previous:
            instance._previous_date_end = previous.date_end


@receiver(post_save, sender=Knot)
def sync_olx_task(sender, instance, created, **kwargs):
    if not instance.olx_user_id:
        return
    olx_user = instance.olx_user
    if instance.crm_connected:
        olx_user.add_shedule_task()
    if created or getattr(instance, "_previous_date_end", None) == instance.date_end:
        return
    if instance.date_end and instance.date_end > timezone.now():
        activate_task(olx_user)
