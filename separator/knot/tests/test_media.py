"""/media/temp/: local temp files and channel files fetched by proxy links (separator.knot.media)."""

import tempfile
import time
from types import SimpleNamespace
from unittest import mock

from django.core import signing
from django.test import TestCase, override_settings

from separator.bitrix.utils import save_temp_file
from separator.knot import media
from separator.knot.tests.testing import relative

INSTANCE = SimpleNamespace(host="example.com")


@override_settings(BITRIX_TEMP_FILE_BASE_URL="")
class TempFileTests(TestCase):
    def setUp(self):
        media_root = tempfile.TemporaryDirectory()
        self.addCleanup(media_root.cleanup)
        settings_patch = override_settings(MEDIA_ROOT=media_root.name)
        settings_patch.enable()
        self.addCleanup(settings_patch.disable)
        delete = mock.patch("separator.bitrix.tasks.delete_temp_file.apply_async")
        delete.start()
        self.addCleanup(delete.stop)

    def test_local_file_is_served(self):
        url = save_temp_file(b"data", "отчёт 1.pdf", INSTANCE)

        response = self.client.get(relative(url))

        self.assertEqual((response.status_code, b"".join(response.streaming_content)), (200, b"data"))

    def test_local_file_missing_on_this_node(self):
        url = save_temp_file(b"data", "a.pdf", INSTANCE)
        with override_settings(MEDIA_ROOT=tempfile.gettempdir() + "/no-such-media"):
            self.assertEqual(self.client.get(relative(url)).status_code, 404)

    def test_expired_and_forged_links_are_refused(self):
        url = save_temp_file(b"data", "a.pdf", INSTANCE)
        proxy = media.proxy_url("example.com", "telegram", "a.jpg", bot_id=1, file_id="F1")
        later = time.time() + media.ttl() + 60
        with mock.patch("django.core.signing.time.time", return_value=later):
            self.assertEqual(self.client.get(relative(url)).status_code, 403)
            self.assertEqual(self.client.get(relative(proxy)).status_code, 403)
        self.assertEqual(self.client.get(relative(url) + "x").status_code, 403)

    def test_proxy_link_of_unknown_kind(self):
        token = signing.dumps({"kind": "olx", "filename": "a.jpg"}, salt=media.SALT)
        self.assertEqual(self.client.get(f"/media/temp/?{token}").status_code, 404)

    def test_proxy_link_without_host(self):
        self.assertIsNone(media.proxy_url(None, "telegram", "a.jpg", bot_id=1, file_id="F1"))
        with override_settings(BITRIX_TEMP_FILE_BASE_URL="https://files.example.com/"):
            url = media.proxy_url(None, "telegram", "a.jpg", bot_id=1, file_id="F1")
        self.assertTrue(url.startswith("https://files.example.com/media/temp/?"))
