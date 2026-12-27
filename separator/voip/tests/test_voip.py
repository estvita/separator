from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from separator.voip.models import Extension
from separator.waba.models import Phone


class CheckStatusTests(TestCase):
    def setUp(self):
        staff = get_user_model().objects.create(email="staff@example.com", is_staff=True)
        self.client.force_login(staff)
        extension = Extension.objects.create(number=10001, password="secret")
        self.phone = Phone.objects.create(
            phone_id="p1", phone="+77001234567", calling="enabled", call_dest="ext", sip_extensions=extension
        )

    def check(self):
        return self.client.get("/api/ext/check_status/", {"phone": self.phone.phone})

    def test_active_calls_period(self):
        Phone.objects.filter(pk=self.phone.pk).update(calls_date_end=timezone.now() + timedelta(days=1))
        self.assertEqual(self.check().status_code, 200)

    def test_expired_calls_period_requires_payment(self):
        Phone.objects.filter(pk=self.phone.pk).update(calls_date_end=timezone.now() - timedelta(days=1))
        self.assertEqual(self.check().status_code, 402)
