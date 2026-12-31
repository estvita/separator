"""The look of the site: SiteProfile.theme, its choice for a visitor and its page in the Wagtail admin."""

from unittest import skipUnless

from django.conf import settings
from django.contrib.sites.models import Site
from django.test import RequestFactory, TestCase
from django.urls import reverse

from separator.context_processors import site_theme
from separator.users.models import SiteProfile, Theme, User


class ProfileTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser(email="admin@example.com", password="x")
        site = Site.objects.create(domain="testserver", name="testserver")
        cls.profile = SiteProfile.objects.create(site=site, owner=cls.admin)


class ThemeTests(ProfileTestCase):
    def theme(self, address="203.0.113.1", **headers):
        request = RequestFactory().get("/", headers={"X-Forwarded-For": f"{address}, 10.0.0.1", **headers})
        return site_theme(request)["SITE_THEME"]

    def set_theme(self, theme):
        SiteProfile.objects.update(theme=theme)

    def test_light_by_default_and_without_a_profile(self):
        self.assertEqual(self.theme(), "light")
        SiteProfile.objects.all().delete()
        self.assertEqual(self.theme(), "light")

    def test_page_carries_the_theme_of_the_site(self):
        self.set_theme(Theme.TERMINAL)
        response = self.client.get(reverse("account_login"))
        self.assertContains(response, 'data-bs-theme="dark" data-theme="terminal"')

    def test_frame_is_always_light(self):
        self.set_theme(Theme.TERMINAL)
        self.assertEqual(self.theme(**{"Sec-Fetch-Dest": "iframe"}), "light")

    def test_random_differs_between_visitors_and_stays_for_one(self):
        self.set_theme(Theme.RANDOM)
        themes = {self.theme(f"203.0.113.{n}") for n in range(200)}
        self.assertEqual(themes, set(Theme.values) - {"random"})
        self.assertEqual(len({self.theme() for _ in range(20)}), 1)


@skipUnless("separator.home" in settings.INSTALLED_APPS, "Wagtail is in separator.home")
class WagtailThemeTests(ProfileTestCase):
    def setUp(self):
        self.client.force_login(self.admin, backend="django.contrib.auth.backends.ModelBackend")

    def test_only_the_theme_is_edited(self):
        url = reverse("site-theme:edit", args=[self.profile.pk])
        self.assertContains(self.client.get(reverse("site-theme:index")), "testserver")
        self.assertEqual(list(self.client.get(url).context["form"].fields), ["theme"])
        self.client.post(url, {"theme": "random", "broadcast_limit": "5"})
        self.profile.refresh_from_db()
        self.assertEqual((self.profile.theme, self.profile.broadcast_limit), ("random", 0))

    def test_profiles_are_not_added_or_deleted(self):
        self.client.post(reverse("site-theme:add"), {"theme": "dark"})
        self.client.post(reverse("site-theme:delete", args=[self.profile.pk]))
        self.assertEqual(list(SiteProfile.objects.all()), [self.profile])
