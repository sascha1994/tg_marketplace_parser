import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from tg_marketplace_parser.browser import OzonBrowserResolver
from tg_marketplace_parser.config import Settings
from tg_marketplace_parser.market_data import MarketDataMixin
from tg_marketplace_parser.marketplace_parsing import parse_wb_detail_payload
from tg_marketplace_parser.models import ParserState, ProductCardData


def make_settings(data_dir: str) -> Settings:
    return Settings(
        api_id=12345,
        api_hash="hash",
        bot_token="token",
        admin_id=1,
        target_channel="@target",
        folder_name="Скидки",
        cooldown_hours=48,
        pending_ttl_minutes=20,
        worker_count=1,
        max_links_per_post=5,
        request_timeout_seconds=10,
        max_redirects=5,
        dry_run=True,
        use_browser_resolver=True,
        data_dir=data_dir,
    )


class FakeCdpSessionWithDetach:
    def __init__(self) -> None:
        self.send = AsyncMock()
        self.detach = AsyncMock()


class FakePage:
    def __init__(self, context, url: str = "https://ozon.by/", eval_side_effect=None) -> None:
        self.context = context
        self.url = url
        self._closed = False
        if eval_side_effect is not None:
            self.evaluate = AsyncMock(side_effect=eval_side_effect)
        else:
            self.evaluate = AsyncMock(
                return_value=[
                    "Mozilla/5.0 (X11; Linux x86_64) HeadlessChrome/131.0.0.0 Safari/537.36",
                    "Linux x86_64",
                ]
            )
        self.add_init_script = AsyncMock()
        self.close = AsyncMock(side_effect=self._mark_closed)
        self.goto = AsyncMock(return_value=SimpleNamespace(status=200))
        self.title = AsyncMock(return_value="Ozon")
        self.mouse = SimpleNamespace(move=AsyncMock())

    def is_closed(self) -> bool:
        return self._closed

    def _mark_closed(self) -> None:
        self._closed = True


class FakeContext:
    def __init__(self, cookies: list[dict] | None = None, cdp_session=None) -> None:
        self.pages: list[FakePage] = []
        self._cookies = list(cookies or [])
        self.cdp_session = cdp_session or FakeCdpSessionWithDetach()
        self.new_page = AsyncMock(side_effect=self._create_page)
        self.close = AsyncMock()

    async def _create_page(self) -> FakePage:
        page = FakePage(self)
        self.pages.append(page)
        return page

    async def cookies(self) -> list[dict]:
        return list(self._cookies)

    async def new_cdp_session(self, page: FakePage):
        return self.cdp_session


class BrowserOptimizationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()

    async def asyncTearDown(self) -> None:
        self._tmpdir.cleanup()

    async def test_apply_cdp_stealth_detaches_session_when_supported(self) -> None:
        cdp = FakeCdpSessionWithDetach()
        ctx = FakeContext(cdp_session=cdp)
        page = FakePage(ctx)
        resolver = OzonBrowserResolver(make_settings(self._tmpdir.name))

        await resolver._apply_cdp_stealth(page)

        cdp.send.assert_awaited_once()
        cdp.detach.assert_awaited_once()

    async def test_export_cookies_throttles_unchanged_disk_writes(self) -> None:
        initial_cookies = [{"name": "abt_data", "value": "token_1", "domain": ".ozon.by"}]
        ctx = FakeContext(cookies=initial_cookies)
        resolver = OzonBrowserResolver(make_settings(self._tmpdir.name))
        resolver._context = ctx

        with patch("tg_marketplace_parser.browser.time.monotonic", side_effect=[100.0, 110.0, 120.0, 190.0]):
            await resolver._export_cookies()
            first_mtime = resolver._last_cookies_written_at
            self.assertEqual(first_mtime, 100.0)
            self.assertTrue(os.path.isfile(resolver.settings.cookies_cache_path))

            # Unchanged cookie within 60s should not rewrite disk
            os.remove(resolver.settings.cookies_cache_path)
            await resolver._export_cookies()
            self.assertFalse(os.path.isfile(resolver.settings.cookies_cache_path))

            # Changed antibot cookie writes immediately
            ctx._cookies = [{"name": "abt_data", "value": "token_2", "domain": ".ozon.by"}]
            await resolver._export_cookies()
            self.assertTrue(os.path.isfile(resolver.settings.cookies_cache_path))

            # Unchanged cookie after >= 60s rewrites disk
            os.remove(resolver.settings.cookies_cache_path)
            await resolver._export_cookies()
            self.assertTrue(os.path.isfile(resolver.settings.cookies_cache_path))

    async def test_ozon_lightweight_mode_returns_from_inpage_without_opening_nav_page(self) -> None:
        ctx = FakeContext(cookies=[{"name": "abt_data", "value": "ok"}])
        resolver = OzonBrowserResolver(make_settings(self._tmpdir.name))
        resolver._available = True
        resolver._context = ctx

        ozon_payload = {
            "seo": {
                "script": [
                    {
                        "innerHTML": json.dumps(
                            {
                                "@type": "Product",
                                "name": "Тестовый товар Ozon",
                                "image": "https://cdn1.ozone.ru/s3/multimedia-1/1.jpg",
                            }
                        )
                    }
                ]
            },
            "widgetStates": {
                "webPrice-1": json.dumps({"cardPrice": "25,50 BYN", "isAvailable": True}),
            },
        }
        warm_page = FakePage(
            ctx,
            url="https://ozon.by/",
            eval_side_effect=[
                json.dumps(
                    {
                        "main": json.dumps(ozon_payload),
                        "modals": [],
                        "hasCheaperHint": True,
                    }
                )
            ],
        )
        resolver._warm_pages["ozon.by"] = warm_page

        card, cookies = await resolver.fetch_product_card(
            "12345678",
            require_avg_price=False,
            require_image=False,
        )

        self.assertIsNotNone(card)
        self.assertEqual(card.title, "Тестовый товар Ozon")
        self.assertEqual(card.price_byn, 25.5)
        self.assertTrue(cookies)
        ctx.new_page.assert_not_awaited()
        eval_arg = warm_page.evaluate.await_args.args[1]
        self.assertFalse(eval_arg["fetchModals"])

    async def test_ozon_skips_nav_page_when_no_cheaper_hint_in_payload(self) -> None:
        ctx = FakeContext(cookies=[{"name": "abt_data", "value": "ok"}])
        resolver = OzonBrowserResolver(make_settings(self._tmpdir.name))
        resolver._available = True
        resolver._context = ctx

        ozon_payload = {
            "seo": {
                "script": [
                    {
                        "innerHTML": json.dumps(
                            {
                                "@type": "Product",
                                "name": "Товар без бейджа",
                                "image": "https://cdn1.ozone.ru/s3/multimedia-1/2.jpg",
                            }
                        )
                    }
                ]
            },
            "widgetStates": {
                "webPrice-1": json.dumps({"cardPrice": "40,00 BYN", "isAvailable": True}),
            },
        }
        warm_page = FakePage(
            ctx,
            url="https://ozon.by/",
            eval_side_effect=[
                json.dumps(
                    {
                        "main": json.dumps(ozon_payload),
                        "modals": [],
                        "hasCheaperHint": False,
                    }
                )
            ],
        )
        resolver._warm_pages["ozon.by"] = warm_page

        card, _ = await resolver.fetch_product_card(
            "87654321",
            require_avg_price=True,
            require_image=True,
        )

        self.assertIsNotNone(card)
        self.assertEqual(card.price_byn, 40.0)
        self.assertIsNone(card.avg_month_price_byn)
        ctx.new_page.assert_not_awaited()

    async def test_ozon_http_api_lightweight_stops_after_first_response_without_browser(self) -> None:
        ozon_payload = {
            "seo": {
                "script": [
                    {
                        "innerHTML": json.dumps(
                            {
                                "@type": "Product",
                                "name": "Утюг",
                            }
                        )
                    }
                ]
            },
            "widgetStates": {
                "webPrice-1": json.dumps({"cardPrice": "99,00 BYN", "isAvailable": True}),
            },
        }

        class FakeOzonFetcher(MarketDataMixin):
            def __init__(self) -> None:
                self.settings = make_settings("data")
                self.state = ParserState()
                self.browser_resolver = SimpleNamespace(
                    is_available=True,
                    fetch_product_card=AsyncMock(),
                )
                self.curl_session = None
                self.user_client = SimpleNamespace(is_connected=lambda: False)
                self.get_rub_to_byn_rate = AsyncMock(return_value=0.0345)
                self._fetch_json_url = AsyncMock(return_value=ozon_payload)

        fetcher = FakeOzonFetcher()
        card = await fetcher.fetch_ozon_card_data(
            "123456",
            require_avg_price=False,
            require_image=False,
        )

        self.assertIsNotNone(card)
        self.assertEqual(card.price_byn, 99.0)
        fetcher._fetch_json_url.assert_awaited_once()
        fetcher.browser_resolver.fetch_product_card.assert_not_awaited()

    async def test_wb_browser_uses_warm_page_inpage_and_batch_without_nav_page(self) -> None:
        ctx = FakeContext(cookies=[{"name": "x_wbaas_token", "value": "wb_ok"}])
        resolver = OzonBrowserResolver(make_settings(self._tmpdir.name))
        resolver._available = True
        resolver._context = ctx

        wb_json = {
            "data": {
                "products": [
                    {
                        "id": 101,
                        "name": "Кружка",
                        "brand": "BrandA",
                        "totalQuantity": 5,
                        "sizes": [{"price": {"product": 1500}, "stocks": [{"qty": 5}]}],
                    },
                    {
                        "id": 202,
                        "name": "Ложка",
                        "brand": "BrandB",
                        "totalQuantity": 2,
                        "sizes": [{"price": {"product": 800}, "stocks": [{"qty": 2}]}],
                    },
                ]
            }
        }
        inpage_wrapper = json.dumps(
            {
                "url": "/__internal/card/cards/v4/detail?appType=1&curr=byn&dest=-59208&spp=30&nm=101",
                "body": json.dumps(wb_json),
            }
        )
        warm_page = FakePage(
            ctx,
            url="https://www.wildberries.by/",
            eval_side_effect=[inpage_wrapper, inpage_wrapper],
        )
        resolver._warm_pages["www.wildberries.by"] = warm_page

        card, cookies = await resolver.fetch_wb_product_card("101")
        self.assertIsNotNone(card)
        self.assertEqual(card.price_byn, 15.0)
        self.assertEqual(card.total_quantity, 5)
        self.assertTrue(cookies)
        ctx.new_page.assert_not_awaited()

        batch_cards, _ = await resolver.fetch_wb_products_batch(["101", "202"])
        self.assertEqual(batch_cards["101"].price_byn, 15.0)
        self.assertEqual(batch_cards["202"].price_byn, 8.0)
        ctx.new_page.assert_not_awaited()

    async def test_wb_cards_batch_falls_back_to_browser_on_403(self) -> None:
        expected_card = ProductCardData(title="Кроссовки", price_byn=120.0, in_stock=True, total_quantity=4)

        class FakeWbBatcher(MarketDataMixin):
            def __init__(self) -> None:
                self.settings = make_settings("data")
                self.get_rub_to_byn_rate = AsyncMock(return_value=0.0345)
                self._fetch_json_url = AsyncMock(return_value={"_http_status": 403})
                self._sync_cookies_to_http_clients = MagicMock()
                self.browser_resolver = SimpleNamespace(
                    is_available=True,
                    fetch_wb_products_batch=AsyncMock(
                        return_value=(
                            {"101": expected_card},
                            [{"name": "x_wbaas_token", "value": "fresh", "domain": ".wildberries.by"}],
                        )
                    ),
                )

        batcher = FakeWbBatcher()
        result = await batcher.fetch_wb_cards_batch(["101"])

        self.assertIs(result["101"], expected_card)
        self.assertFalse(batcher._is_wb_host_blocked("card.wb.ru"))
        batcher.browser_resolver.fetch_wb_products_batch.assert_awaited_once()
        batcher._sync_cookies_to_http_clients.assert_called_once()

    async def test_resolve_url_does_not_repeat_curl_without_fresh_cookies(self) -> None:
        class FakeResolver(MarketDataMixin):
            def __init__(self) -> None:
                self.settings = make_settings("data")
                self.state = ParserState()
                self.curl_session = object()
                self.http_session = object()
                self.user_client = SimpleNamespace(is_connected=lambda: False)
                self.browser_resolver = SimpleNamespace(
                    is_available=True,
                    resolve_short_url=AsyncMock(return_value=(None, [])),
                )
                self._resolve_via_curl_cffi = AsyncMock(return_value=None)
                self._resolve_via_ozon_mobile_api = AsyncMock(return_value=None)
                self.host_has_only_public_ips = AsyncMock(return_value=True)
                self._request_step = AsyncMock(return_value=(403, None, "1", b""))

        resolver = FakeResolver()
        resolved = await resolver.resolve_url("https://ozon.ru/t/short123")

        self.assertIsNone(resolved)
        resolver._resolve_via_curl_cffi.assert_awaited_once()
        resolver.browser_resolver.resolve_short_url.assert_awaited_once()

    def test_parse_wb_detail_payload_prefers_total_over_product_and_falls_back_to_product(self) -> None:
        payload_with_total = {
            "data": {
                "products": [
                    {
                        "id": 72847352,
                        "name": "Жидкое мыло",
                        "totalQuantity": 5,
                        "sizes": [
                            {
                                "price": {
                                    "basic": 6062,
                                    "product": 910,
                                    "total": 1037,
                                    "logistics": 127,
                                },
                                "stocks": [{"qty": 5}],
                            }
                        ],
                    }
                ]
            }
        }
        card = parse_wb_detail_payload(payload_with_total, sku="72847352", currency="BYN")
        self.assertIsNotNone(card)
        self.assertEqual(card.price_byn, 10.37)
        self.assertEqual(card.old_price_byn, 60.62)

        payload_without_total = {
            "data": {
                "products": [
                    {
                        "id": 72847352,
                        "name": "Жидкое мыло",
                        "totalQuantity": 5,
                        "sizes": [
                            {
                                "price": {
                                    "basic": 6062,
                                    "product": 910,
                                },
                                "stocks": [{"qty": 5}],
                            }
                        ],
                    }
                ]
            }
        }
        fallback_card = parse_wb_detail_payload(payload_without_total, sku="72847352", currency="BYN")
        self.assertIsNotNone(fallback_card)
        self.assertEqual(fallback_card.price_byn, 9.10)

        payload_with_logistics = {
            "data": {
                "products": [
                    {
                        "id": 257987757,
                        "name": "Сосульки на елку",
                        "totalQuantity": 5,
                        "sizes": [
                            {
                                "price": {
                                    "basic": 5021,
                                    "product": 662,
                                    "logistics": 75,
                                },
                                "stocks": [{"qty": 5}],
                            }
                        ],
                    }
                ]
            }
        }
        logistics_card = parse_wb_detail_payload(payload_with_logistics, sku="257987757", currency="BYN")
        self.assertIsNotNone(logistics_card)
        self.assertEqual(logistics_card.price_byn, 7.37)
        self.assertEqual(logistics_card.old_price_byn, 50.21)

    def test_settings_defaults_wb_spp_to_zero(self) -> None:
        self.assertEqual(make_settings(self._tmpdir.name).wb_spp, 0)
        env = {
            "TG_API_ID": "12345",
            "TG_API_HASH": "hash",
            "BOT_TOKEN": "token",
            "ADMIN_ID": "1",
            "TG_TARGET_CHANNEL": "@target",
            "TG_FOLDER_NAME": "Скидки",
        }
        with patch.dict(os.environ, env, clear=True):
            settings = Settings.from_env()
        self.assertEqual(settings.wb_spp, 0)
