import logging

import requests
from django.db.models.signals import pre_delete
from django.dispatch import receiver

from . import client
from .models import Source

logger = logging.getLogger("django")


@receiver(pre_delete, sender=Source)
def delete_amo_source(sender, instance, **kwargs):
    """A source dropped here (number disconnected, account or installation deleted in the admin) is removed in amoCRM
    too (DELETE /api/v4/sources/{id}, sources-api); otherwise it stays there as a duplicate of the number."""
    installation = instance.installation
    if not instance.source_id or not installation.active or not installation.access_token:
        return
    try:
        client.request(installation, "DELETE", f"/api/v4/sources/{instance.source_id}")
    except (client.AmoError, requests.RequestException) as error:
        logger.warning("amo: source %s not deleted in amoCRM: %s", instance.source_id, error)
