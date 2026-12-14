"""Поиск в интернете: план запроса, выдача, гороскоп и Google News."""
import json
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from alice_server import webtools
from alice_server.assistant import Assistant
from alice_server.config import Config
from alice_server.webtools import _parse_results, _search_plan


class SearchPlanTests(unittest.TestCase):
    def test_explicit_internet_search(self):
        self.assertEqual(_search_plan("поищи в интернете кто такой Цезарь"), (True, "кто такой Цезарь"))

    def test_bare_google_verb(self):
        self.assertEqual(_search_plan("погугли курс биткоина"), (True, "курс биткоина"))

    def test_topic_before_trigger(self):
        self.assertEqual(_search_plan("кто такой Цезарь, поищи в интернете"), (True, "кто такой Цезарь"))

    def test_vocative_without_topic(self):
        self.assertEqual(_search_plan("ебарашка, поищи в интернете."), (True, ""))

    def test_bare_find_triggers_search(self):
        # «найди X» — теперь триггер поиска; «найди список покупок» перехватывает
        # intent покупок раньше диалога, так что здесь это обычный запрос в интернет.
        self.assertEqual(_search_plan("найди список покупок"), (True, "список покупок"))

    def test_plain_question_not_triggered(self):
        self.assertEqual(_search_plan("какая сегодня погода"), (False, ""))


PAGE = '''<a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fru.wikipedia.org%2Fwiki%2FGai&rut=abc">Гай <b>Савел</b>ий</a>
<a class="result__snippet" >Википедия — статья про <b> Gaia </b>.</a>
<a rel="nofollow" class="result__a" href="https://example.com/x">Пример &amp; сайт</a>
<a class="result__snippet">Обычный сниппет без тегов.</a>'''


class ParseTests(unittest.TestCase):
    def test_parse_results(self):
        items = _parse_results(PAGE)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0][0], "Гай Савелий")
        self.assertEqual(items[0][1], "ru.wikipedia.org")
        self.assertIn("Gaia", items[0][2])
        self.assertEqual(items[1][0], "Пример & сайт")
        self.assertEqual(items[1][1], "example.com")


class ContextTests(unittest.IsolatedAsyncioTestCase):
    async def test_google_verb_goes_to_search(self):
        with patch.object(webtools, "_web_search", AsyncMock(return_value="результаты")) as mock:
            ctx = await webtools.context_for("погугли курс биткоина")
        self.assertEqual(ctx, "результаты")
        mock.assert_awaited_once_with("курс биткоина")

    async def test_hint_without_topic(self):
        ctx = await webtools.context_for("ебарашка, поищи в интернете.")
        self.assertIn("не назвал тему", ctx)


class WebSearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_prefers_ddg(self):
        with patch.object(webtools, "_mwmbl_search", AsyncMock(return_value=None)), \
                patch.object(webtools, "_ddg_search", AsyncMock(return_value=[("A", "a.com", "сниппет")])), \
                patch.object(webtools, "_gnews_search", AsyncMock(return_value=None)), \
                patch.object(webtools, "_wiki_search", AsyncMock(return_value=[])):
            out = await webtools._web_search("запрос")
        self.assertIn("DuckDuckGo", out)
        self.assertIn("A — a.com: сниппет", out)

    async def test_combines_news_and_wiki(self):
        with patch.object(webtools, "_mwmbl_search", AsyncMock(return_value=None)), \
                patch.object(webtools, "_ddg_search", AsyncMock(return_value=None)), \
                patch.object(webtools, "_gnews_search", AsyncMock(return_value="Новости по запросу")), \
                patch.object(webtools, "_wiki_search", AsyncMock(return_value=[{"title": "Ванга", "text": "ясновидящая"}])):
            out = await webtools._web_search("кто такой Ванга")
        self.assertIn("Новости по запросу", out)
        self.assertIn("Википедии", out)

    async def test_falls_back_to_wiki(self):
        with patch.object(webtools, "_mwmbl_search", AsyncMock(return_value=None)), \
                patch.object(webtools, "_ddg_search", AsyncMock(return_value=None)), \
                patch.object(webtools, "_gnews_search", AsyncMock(return_value=None)), \
                patch.object(webtools, "_wiki_search", AsyncMock(return_value=[{"title": "Ванга", "text": "ясновидящая"}])):
            out = await webtools._web_search("кто такой Ванга")
        self.assertIn("Википедии", out)
        self.assertIn("ясновидящая", out)

    async def test_nothing_gives_none(self):
        with patch.object(webtools, "_mwmbl_search", AsyncMock(return_value=None)), \
                patch.object(webtools, "_ddg_search", AsyncMock(return_value=None)), \
                patch.object(webtools, "_gnews_search", AsyncMock(return_value=None)), \
                patch.object(webtools, "_wiki_search", AsyncMock(return_value=[])):
            self.assertIsNone(await webtools._web_search("абракадабра"))


class MwmblTests(unittest.IsolatedAsyncioTestCase):
    PAYLOAD = json.dumps([
        {"url": "https://example.com/cat", "source": "mwmbl",
         "title": [{"value": "Котята ", "is_bold": False}, {"value": "— Вики", "is_bold": True}],
         "extract": [{"value": "Про котят ", "is_bold": False}, {"value": "тут", "is_bold": True}]},
    ])

    async def test_parses_results(self):
        with patch.object(webtools, "_cached_fetch", AsyncMock(return_value=self.PAYLOAD)):
            out = await webtools._mwmbl_search("котята")
        self.assertEqual(len(out), 1)
        title, domain, snip = out[0]
        self.assertEqual(title, "Котята — Вики")
        self.assertEqual(domain, "example.com")
        self.assertEqual(snip, "Про котят тут")

    async def test_empty_and_garbage(self):
        for raw in ("[]", "not json", None, '[{"url": ""}]'):
            with patch.object(webtools, "_cached_fetch", AsyncMock(return_value=raw)):
                self.assertIsNone(await webtools._mwmbl_search("х"), raw)

    async def test_included_in_web_search(self):
        with patch.object(webtools, "_mwmbl_search", AsyncMock(return_value=[("A", "a.com", "сниппет")])), \
                patch.object(webtools, "_ddg_search", AsyncMock(return_value=None)), \
                patch.object(webtools, "_gnews_search", AsyncMock(return_value=None)), \
                patch.object(webtools, "_wiki_search", AsyncMock(return_value=[])):
            out = await webtools._web_search("запрос")
        self.assertIn("mwmbl", out)
        self.assertIn("A — a.com: сниппет", out)


class GNewsTests(unittest.IsolatedAsyncioTestCase):
    async def test_parses_items(self):
        xml = ('<rss><channel><item><title>Новость дня - Источник</title>'
               '<pubDate>Wed, 09 Dec 2026 10:00:00 GMT</pubDate>'
               '<source url="https://x">Источник</source></item></channel></rss>')

        class FakeClient:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, url, params=None):
                return SimpleNamespace(status_code=200, text=xml, raise_for_status=lambda: None)

        with patch.object(webtools.httpx, "AsyncClient", FakeClient):
            out = await webtools._gnews_search("новости")
        self.assertIn("Google News", out)
        self.assertIn("Новость дня", out)
        self.assertIn("Источник", out)


class HoroscopeTests(unittest.IsolatedAsyncioTestCase):
    def test_sign_extraction(self):
        self.assertEqual(webtools.zodiac_sign("гороскоп для тельца"), ("Телец", "taurus"))
        self.assertEqual(webtools.zodiac_sign("а что у водолеев"), ("Водолей", "aquarius"))
        self.assertEqual(webtools.zodiac_sign("гороскоп скорпиона"), ("Скорпион", "scorpio"))
        self.assertIsNone(webtools.zodiac_sign("гороскоп на сегодня"))

    async def test_context_with_sign(self):
        payload = json.dumps({"data": {"date": "2026-12-09", "sign": "Taurus",
                                       "horoscope": "Good day for plans."}})
        with patch.object(webtools, "_cached_fetch", AsyncMock(return_value=payload)):
            ctx = await webtools.context_for("гороскоп для тельца на сегодня")
        self.assertIn("Телец", ctx)
        self.assertIn("Good day for plans.", ctx)

    async def test_context_without_sign_asks(self):
        ctx = await webtools.context_for("гороскоп на сегодня")
        self.assertIn("знак", ctx)

    async def test_api_failure_falls_back_to_search(self):
        with patch.object(webtools, "_cached_fetch", AsyncMock(return_value=None)), \
                patch.object(webtools, "_web_search", AsyncMock(return_value="результаты")):
            ctx = await webtools.context_for("гороскоп для тельца")
        self.assertEqual(ctx, "результаты")


class HoroscopeFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config()
        cfg.server.data_dir = self.tmp.name
        self.svc = SimpleNamespace(cfg=cfg, connections={}, dialog=SimpleNamespace(reset=lambda d: None))
        self.a = Assistant(self.svc)
        self.a.dispatch = AsyncMock()
        self.a.last_poll = 10**9
        self.addAsyncCleanup(self.a.close)

    async def test_asks_sign_then_uses_it(self):
        self.assertIsNone(await self.a.handle("s", "гороскоп на сегодня"))
        self.assertEqual(self.a.store.context("s").get("pending"), "horoscope_sign")
        with patch.object(webtools, "horoscope_context", AsyncMock(return_value="ГОРОСКОП-ТЕКСТ")):
            self.assertIsNone(await self.a.handle("s", "тельца"))
        self.assertIn("ГОРОСКОП-ТЕКСТ", self.a.store.context("s").get("web_context", ""))

    async def test_sign_in_request_clears_pending(self):
        self.a.store.set_context("s", pending="horoscope_sign")
        self.assertIsNone(await self.a.handle("s", "гороскоп для тельца"))
        self.assertNotIn("pending", self.a.store.context("s"))