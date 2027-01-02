"""Public tools of the MCP server (separator/mcp/site.py): prices and pages of the site, without a login."""

from decimal import Decimal
from unittest import skipUnless

from django.apps import apps
from django.contrib.auth.models import Group
from django.contrib.sites.models import Site as DjangoSite
from django.test import SimpleTestCase, TestCase, override_settings

from .testing import Agent

if apps.is_installed("separator.home"):
    from wagtail.models import Locale, Page, PageViewRestriction, Site

    from separator.home.models import ArticlePage, HomePage, Service, Tariff
    from separator.mcp.site import SEARCH_LIMIT, to_markdown


HOST = "help.test"
FOREIGN_HOST = "foreign.test"


@override_settings(
    ALLOWED_HOSTS=[HOST, FOREIGN_HOST],
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "mcp-site-tests"}},
)
@skipUnless(apps.is_installed("separator.home"), "Public site tools need the site app")
class SiteToolTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        root = Page.get_first_root_node()
        ru, _ = Locale.objects.get_or_create(language_code="ru")
        en, _ = Locale.objects.get_or_create(language_code="en")
        cls.home = root.add_child(instance=HomePage(title="Главная", slug="help-home", locale=ru))
        cls.foreign = root.add_child(instance=HomePage(title="Чужая", slug="foreign-home", locale=ru))
        cls.english = cls.home.copy_for_translation(en)
        cls.english.title = "Home"
        cls.english.save_revision().publish()
        Site.objects.create(hostname=HOST, port=443, root_page=cls.home)
        Site.objects.create(hostname=FOREIGN_HOST, port=443, root_page=cls.foreign)
        cls.service = Service.objects.create(name="Channel", code="help-channel")
        for host, price in ((HOST, "11000.00"), (FOREIGN_HOST, "30.00")):
            Tariff.objects.create(site=DjangoSite.objects.create(domain=host, name=host), service=cls.service,
                                  price=Decimal(price), currency="KZT", duration=1, period="month", description="Monthly")

        cls.broadcast = cls.article(cls.home, "Как запустить рассылку", "<p>Выберите шаблон и получателей рассылки.</p>")
        cls.number = cls.article(cls.home, "Перенос номера", "<p>Перенесите номер от другого провайдера.</p>")

    @classmethod
    def article(cls, parent, title, html, **fields):
        body = [("rich_text", html)] if isinstance(html, str) else html
        return parent.add_child(instance=ArticlePage(title=title, body=body, locale=parent.locale, **fields))

    def setUp(self):
        Site.clear_site_root_paths_cache()
        self.agent = self.agent_of(HOST)

    def agent_of(self, host):
        agent = Agent()
        agent.http.defaults["HTTP_HOST"] = host
        return agent

    def titles(self, query, host=HOST):
        data, error = self.agent_of(host).call("search", query=query)
        self.assertFalse(error, data)
        return [row["title"] for row in data["results"]]

    # Prices

    def test_prices_are_those_of_the_site(self):
        data, error = self.agent.call("price_list")
        self.assertFalse(error, data)
        self.assertEqual(data["prices"], [{
            "service": "Channel", "service_code": "help-channel", "price": "11000.00", "currency": "KZT", "duration": 1,
            "period": "month", "is_trial": False, "self_hosted": False, "description": "Monthly",
        }])
        self.assertEqual([row["price"] for row in self.agent_of(FOREIGN_HOST).call("price_list")[0]["prices"]], ["30.00"])

    # Search

    def test_finds_a_word_in_the_text_in_any_form(self):
        self.assertEqual(self.titles("рассылка"), ["Как запустить рассылку"])
        self.assertEqual(self.titles("получатели"), ["Как запустить рассылку"])
        self.assertEqual(self.titles("абракадабра"), [])

    def test_pages_with_every_word_come_first(self):
        self.assertCountEqual(self.titles("номер шаблон"), ["Перенос номера", "Как запустить рассылку"])
        self.article(self.home, "Оба слова", "<p>номер, шаблон</p>")
        self.assertEqual(self.titles("номер шаблон")[0], "Оба слова")

    def test_a_result_is_what_chatgpt_expects(self):
        data, _ = self.agent.call("search", query="рассылка")
        self.assertEqual(data["results"], [{
            "id": str(self.broadcast.pk), "title": "Как запустить рассылку", "url": self.broadcast.full_url,
            "snippet": "Выберите шаблон и получателей рассылки.",
        }])
        self.assertTrue(self.broadcast.full_url.startswith(f"https://{HOST}/"))

    def test_the_number_of_results_is_limited(self):
        for number in range(SEARCH_LIMIT + 2):
            self.article(self.home, f"Страница {number}", "<p>одинаковое слово</p>")
        self.assertEqual(len(self.titles("одинаковое")), SEARCH_LIMIT)

    def test_every_language_of_the_site(self):
        page = self.article(self.english, "Send a broadcast", "<p>Choose recipients</p>")
        self.assertEqual(self.titles("recipient"), ["Send a broadcast"])
        data, _ = self.agent.call("fetch", id=str(page.pk))
        self.assertEqual(data["metadata"]["language"], "en")

    # What a visitor cannot open

    def test_closed_pages_are_not_given(self):
        draft = self.article(self.home, "Черновик", "<p>секретное</p>", live=False)
        private = self.article(self.home, "Закрытая", "<p>секретное</p>")
        child = self.article(private, "Внутри закрытой", "<p>секретное</p>")
        restriction = PageViewRestriction.objects.create(page=private, restriction_type=PageViewRestriction.GROUPS)
        restriction.groups.add(Group.objects.create(name="Readers"))
        foreign = self.article(self.foreign, "Другой сайт", "<p>секретное</p>")

        self.assertEqual(self.titles("секретное"), [])
        self.assertEqual(self.titles("секретное", host=FOREIGN_HOST), ["Другой сайт"])
        for page in (draft, private, child, foreign, Page.get_first_root_node()):
            with self.subTest(page.title):
                data, error = self.agent.call("fetch", id=str(page.pk))
                self.assertEqual((error, data["error"]), (True, "page_not_found"))

    def test_bad_arguments(self):
        for name, arguments in (
            ("fetch", {"id": "../1"}), ("fetch", {"id": "9" * 10}), ("fetch", {"id": "٣"}), ("fetch", {}),
            ("search", {"query": " "}), ("search", {"query": "a" * 301}), ("search", {"query": "\0"}), ("search", {}),
        ):
            with self.subTest(name, arguments=arguments):
                data, error = self.agent.call(name, **arguments)
                self.assertEqual((error, data["error"]), (True, "invalid_arguments"))
        for query in ("'; DROP TABLE --", "!&|()", "a & | b", "%", "\\"):
            with self.subTest(query):
                self.assertEqual(self.titles(query), [])

    # Text

    def test_the_whole_page(self):
        page = self.article(self.home, "Статья", [
            ("rich_text", f'<h2>Шаг</h2><p>Откройте <a linktype="page" id="{self.number.pk}">перенос</a></p>'),
            ("spoiler", {"title": "Подробнее", "content": "<p>Скрытый текст</p>"}),
            ("code", {"language": "bash", "code": "ping  gulin.kz\nexit"}),
            ("tariffs", {"service": str(self.service.pk)}),
            ("html", "<script>alert(1)</script><style>p{}</style><b>жирный</b><!-- заметка -->"),
        ])
        data, error = self.agent.call("fetch", id=str(page.pk))
        self.assertFalse(error, data)
        self.assertEqual((data["id"], data["title"], data["url"]), (str(page.pk), "Статья", page.full_url))
        text = data["text"]
        for part in ("## Шаг\n\nОткройте [перенос](", self.number.full_url, "Подробнее\n\nСкрытый текст",
                     "```\nping  gulin.kz\nexit\n```", "| 11 000.00 |", "жирный"):
            self.assertIn(part, text)
        for part in ("alert", "p{}", "заметка", "<"):
            self.assertNotIn(part, text)


@skipUnless(apps.is_installed("separator.home"), "Public site tools need the site app")
class MarkdownTests(SimpleTestCase):
    def test_blocks(self):
        for html, text in {
            "<p>one</p><p> two  <b>bold</b><br>line</p>": "one\n\ntwo bold\nline",
            "<ul><li>a<ul><li>b</li><li>c</li></ul></li><li>d</li></ul>": "- a\n  - b\n  - c\n- d",
            "<ol><li><p>a</p></li><li>b</li></ol>": "1. a\n2. b",
            '<a href="/docs/">docs</a> <a href="https://x.test/">x</a> <a href="/empty/"><img alt="i"></a>':
                "[docs](https://help.test/docs/) [x](https://x.test/)",
            "<table><tr><th>a</th><th>b</th></tr><tr><td><p>1</p></td><td>2<br>3</td></tr></table>":
                "| a | b |\n| --- | --- |\n| 1 | 2 3 |",
            '<iframe src="https://video.test/1"></iframe>': "https://video.test/1",
            "": "",
        }.items():
            with self.subTest(html):
                self.assertEqual(to_markdown(html, "https://help.test/page/"), text)
