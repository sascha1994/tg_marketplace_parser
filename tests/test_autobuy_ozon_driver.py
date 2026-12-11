import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tg_marketplace_parser.autobuy import (
    AutobuyBrowserClient,
    AutobuyManager,
    OzonPurchaseDriver,
)
from tg_marketplace_parser.autobuy.drivers import CartResult, CheckoutResult
from tg_marketplace_parser.config import Settings
from tg_marketplace_parser.constants import MINIMAL_STEALTH_SCRIPT
from tg_marketplace_parser.models import ParserState, ProductInfo
from tg_marketplace_parser.storage import DuplicateDB
from tg_marketplace_parser.topics import TECH_TOPIC


def make_settings(*, cdp_url: str = "http://buyer-browser:9222", vnc_url: str = "http://192.168.31.6:3002") -> Settings:
    return Settings(
        api_id=12345,
        api_hash="hash",
        bot_token="token",
        admin_id=999,
        target_channel="@target",
        folder_name="Скидки",
        cooldown_hours=48,
        pending_ttl_minutes=20,
        worker_count=1,
        max_links_per_post=5,
        request_timeout_seconds=10,
        max_redirects=5,
        dry_run=False,
        autobuy_enabled=True,
        autobuy_browser_cdp_url=cdp_url,
        autobuy_browser_vnc_url=vnc_url,
        autobuy_daily_budget_byn=100.0,
        autobuy_sku_cooldown_days=30,
        autobuy_confirm_timeout_seconds=900,
        autobuy_max_price_drift_percent=5.0,
    )


def make_product(sku: str = "123456", price_byn: float = 35.0) -> ProductInfo:
    return ProductInfo(
        original_url=f"https://ozon.by/product/{sku}/",
        resolved_url=f"https://ozon.by/product/{sku}/",
        platform="Ozon",
        sku=sku,
        canonical_url=f"https://ozon.by/product/{sku}/",
        sku_key=f"ozon:{sku}",
        title="Беспроводные наушники TWS Pro",
        category="Электроника > Наушники",
        price_byn=price_byn,
        avg_month_price_byn=100.0,
        rating=4.9,
        reviews_count=120,
        in_stock=True,
    )


class FakeCdpSession:
    def __init__(self) -> None:
        self.send = AsyncMock()
        self.detach = AsyncMock()


class FakeContext:
    def __init__(self) -> None:
        self.cdp = FakeCdpSession()
        self.pages = []
        self.close = AsyncMock()

    async def new_page(self):
        p = FakePlaywrightPage(self)
        self.pages.append(p)
        return p

    async def new_cdp_session(self, page):
        return self.cdp


class FakePlaywrightPage:
    def __init__(self, context: FakeContext) -> None:
        self.context = context
        self.url = "https://ozon.by/"
        self.add_init_script = AsyncMock()
        self.close = AsyncMock()
        self.goto = AsyncMock(return_value=SimpleNamespace(status=200))
        self.screenshot = AsyncMock(return_value=b"\x89PNG\r\n\x1a\nfake")
        self.query_selector = AsyncMock(return_value=None)
        self.evaluate = AsyncMock(
            return_value=[
                "Mozilla/5.0 (X11; Linux x86_64) HeadlessChrome/131.0.0.0 Safari/537.36",
                "Linux x86_64",
            ]
        )


class FakeBrowser:
    def __init__(self, context: FakeContext, connected: bool = True) -> None:
        self.contexts = [context]
        self._connected = connected

    def is_connected(self) -> bool:
        return self._connected


class AutobuyOzonDriverTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        handle, self.db_path = tempfile.mkstemp(suffix=".sqlite")
        os.close(handle)
        self.db = DuplicateDB(self.db_path, cooldown_hours=48, pending_ttl_minutes=20)

    async def asyncTearDown(self) -> None:
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self.db_path + suffix)
            except OSError:
                pass

    def make_app(self):
        app = SimpleNamespace()
        app.settings = make_settings()
        app.db = self.db
        app.state = ParserState()
        app.bot_client = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(),
            send_file=AsyncMock(),
        )
        manager = AutobuyManager(app)
        app.autobuy = manager
        return app, manager

    async def test_browser_client_cdp_connect_reconnect_and_safe_close(self) -> None:
        ctx1 = FakeContext()
        ctx2 = FakeContext()
        b1 = FakeBrowser(ctx1, connected=True)
        b2 = FakeBrowser(ctx2, connected=True)
        browsers = [b1, b2]

        class FakePW:
            def __init__(self) -> None:
                self.chromium = SimpleNamespace(connect_over_cdp=AsyncMock(side_effect=lambda _u: browsers.pop(0)))
                self.stop = AsyncMock()

        pws = [FakePW(), FakePW()]

        class FakeFactory:
            def __call__(self):
                return self

            async def start(self):
                return pws.pop(0)

        client = AutobuyBrowserClient(make_settings())
        with patch("tg_marketplace_parser.autobuy.browser_client.async_playwright_factory", FakeFactory()):
            page1 = await client.open_page()
            self.assertIsNotNone(page1)
            page1.add_init_script.assert_awaited_once_with(MINIMAL_STEALTH_SCRIPT)
            ctx1.cdp.send.assert_awaited_once()
            ctx1.cdp.detach.assert_awaited_once()

            b1._connected = False
            page2 = await client.open_page()
            self.assertIsNotNone(page2)
            self.assertIs(client._context, ctx2)

            await client.close()
            ctx1.close.assert_not_awaited()
            ctx2.close.assert_not_awaited()

    async def test_ozon_driver_check_auth(self) -> None:
        ctx = FakeContext()
        page = FakePlaywrightPage(ctx)
        client = SimpleNamespace(
            lock=__import__("asyncio").Lock(),
            open_page=AsyncMock(return_value=page),
            close_page=AsyncMock(),
            screenshot_png=AsyncMock(return_value=b"png"),
        )
        driver = OzonPurchaseDriver(client)

        page.url = "https://ozon.by/my/main"
        page.evaluate = AsyncMock(return_value="Мои заказы Ozon Карта Личный кабинет")
        with patch("tg_marketplace_parser.autobuy.drivers.ozon.asyncio.sleep", AsyncMock()):
            ok_auth = await driver.check_auth()
        self.assertTrue(ok_auth.authenticated)

        page.url = "https://ozon.by/login"
        page.evaluate = AsyncMock(return_value="Войдите в аккаунт по номеру телефона")
        with patch("tg_marketplace_parser.autobuy.drivers.ozon.asyncio.sleep", AsyncMock()):
            bad_auth = await driver.check_auth()
        self.assertFalse(bad_auth.authenticated)
        self.assertIsNotNone(bad_auth.screenshot_png)

    async def test_ozon_driver_add_to_cart_paths(self) -> None:
        ctx = FakeContext()
        page = FakePlaywrightPage(ctx)
        client = SimpleNamespace(
            lock=__import__("asyncio").Lock(),
            open_page=AsyncMock(return_value=page),
            close_page=AsyncMock(),
            screenshot_png=AsyncMock(return_value=b"cart_png"),
        )
        driver = OzonPurchaseDriver(client)

        # 1. Happy path with cart isolation
        with (
            patch("tg_marketplace_parser.autobuy.drivers.ozon.asyncio.sleep", AsyncMock()),
            patch.object(driver, "_read_url_and_text", AsyncMock(return_value=("https://ozon.by/product/123456/", "в корзину"))),
            patch.object(driver, "_check_variant_required", AsyncMock(return_value=False)),
            patch.object(driver, "_click_add_to_cart", AsyncMock(return_value=True)),
            patch.object(
                driver,
                "_isolate_cart_item",
                AsyncMock(return_value={"found": True, "priceText": "34,90 BYN", "otherUnchecked": 2}),
            ) as iso_mock,
        ):
            res = await driver.add_to_cart("123456", "https://ozon.by/product/123456/", max_price_byn=40.0)
        self.assertTrue(res.ok)
        self.assertEqual(res.actual_price_byn, 34.9)
        self.assertEqual(res.screenshot_png, b"cart_png")
        iso_mock.assert_awaited_once()

        # 2. Ozon Global rejected
        with (
            patch("tg_marketplace_parser.autobuy.drivers.ozon.asyncio.sleep", AsyncMock()),
            patch.object(
                driver,
                "_read_url_and_text",
                AsyncMock(return_value=("https://ozon.by/product/123456/", "доставка из-за рубежа ozon global")),
            ),
        ):
            res_global = await driver.add_to_cart("123456", "https://ozon.by/product/123456/")
        self.assertFalse(res_global.ok)
        self.assertTrue(res_global.is_global)

        # 3. Variant / size required
        with (
            patch("tg_marketplace_parser.autobuy.drivers.ozon.asyncio.sleep", AsyncMock()),
            patch.object(driver, "_read_url_and_text", AsyncMock(return_value=("https://ozon.by/product/123456/", "выберите размер"))),
        ):
            res_var = await driver.add_to_cart("123456", "https://ozon.by/product/123456/")
        self.assertFalse(res_var.ok)
        self.assertTrue(res_var.requires_variant)

        # 4. Captcha / antibot needs attention
        with (
            patch("tg_marketplace_parser.autobuy.drivers.ozon.asyncio.sleep", AsyncMock()),
            patch.object(
                driver,
                "_read_url_and_text",
                AsyncMock(return_value=("https://ozon.by/product/123456/", "подтвердите, что вы не робот")),
            ),
        ):
            res_cap = await driver.add_to_cart("123456", "https://ozon.by/product/123456/")
        self.assertFalse(res_cap.ok)
        self.assertTrue(res_cap.needs_attention)
        self.assertEqual(res_cap.status, "paused_attention_needed")

    async def test_ozon_driver_checkout_guardrails_dry_run_3ds_and_complete(self) -> None:
        ctx = FakeContext()
        page = FakePlaywrightPage(ctx)
        client = SimpleNamespace(
            lock=__import__("asyncio").Lock(),
            open_page=AsyncMock(return_value=page),
            close_page=AsyncMock(),
            screenshot_png=AsyncMock(return_value=b"co_png"),
        )
        driver = OzonPurchaseDriver(client)

        # 1. Dry run stops before pay button
        with (
            patch("tg_marketplace_parser.autobuy.drivers.ozon.asyncio.sleep", AsyncMock()),
            patch.object(driver, "_isolate_cart_item", AsyncMock(return_value={"found": True})),
            patch.object(driver, "_click_go_to_checkout", AsyncMock(return_value=True)),
            patch.object(driver, "_read_url_and_text", AsyncMock(return_value=("https://ozon.by/gocheckout", "оформление заказа"))),
            patch.object(
                driver,
                "_extract_checkout_summary",
                AsyncMock(return_value={"totalText": "35,50 BYN", "deliveryText": "Бесплатно", "hasPaidDelivery": False}),
            ),
            patch.object(driver, "_click_place_order", AsyncMock()) as pay_mock,
        ):
            res_dry = await driver.checkout("123456", matched_price_byn=35.0, max_price_byn=40.0, max_drift_percent=5.0, dry_run=True)
        self.assertTrue(res_dry.ok)
        self.assertEqual(res_dry.status, "dry_run_ready")
        pay_mock.assert_not_awaited()

        # 2. Price drift > 5% rejected
        with (
            patch("tg_marketplace_parser.autobuy.drivers.ozon.asyncio.sleep", AsyncMock()),
            patch.object(driver, "_isolate_cart_item", AsyncMock(return_value={"found": True})),
            patch.object(driver, "_click_go_to_checkout", AsyncMock(return_value=True)),
            patch.object(driver, "_read_url_and_text", AsyncMock(return_value=("https://ozon.by/gocheckout", "оформление"))),
            patch.object(
                driver,
                "_extract_checkout_summary",
                AsyncMock(return_value={"totalText": "42,00 BYN", "deliveryText": "Бесплатно", "hasPaidDelivery": False}),
            ),
        ):
            res_drift = await driver.checkout("123456", matched_price_byn=35.0, max_price_byn=50.0, max_drift_percent=5.0, dry_run=False)
        self.assertFalse(res_drift.ok)
        self.assertEqual(res_drift.status, "price_drift")

        # 3. Paid delivery rejected
        with (
            patch("tg_marketplace_parser.autobuy.drivers.ozon.asyncio.sleep", AsyncMock()),
            patch.object(driver, "_isolate_cart_item", AsyncMock(return_value={"found": True})),
            patch.object(driver, "_click_go_to_checkout", AsyncMock(return_value=True)),
            patch.object(driver, "_read_url_and_text", AsyncMock(return_value=("https://ozon.by/gocheckout", "оформление"))),
            patch.object(
                driver,
                "_extract_checkout_summary",
                AsyncMock(return_value={"totalText": "35,00 BYN", "deliveryText": "9,90 BYN", "hasPaidDelivery": True}),
            ),
        ):
            res_deliv = await driver.checkout("123456", matched_price_byn=35.0, max_price_byn=50.0, dry_run=False)
        self.assertFalse(res_deliv.ok)
        self.assertEqual(res_deliv.status, "paid_delivery")

        # 4. 3DS challenge after clicking pay -> paused_attention_needed
        with (
            patch("tg_marketplace_parser.autobuy.drivers.ozon.asyncio.sleep", AsyncMock()),
            patch.object(driver, "_isolate_cart_item", AsyncMock(return_value={"found": True})),
            patch.object(driver, "_click_go_to_checkout", AsyncMock(return_value=True)),
            patch.object(
                driver,
                "_read_url_and_text",
                AsyncMock(
                    side_effect=[
                        ("https://ozon.by/gocheckout", "оформление"),
                        ("https://bank.example/3ds", "введите код из смс 3d-secure"),
                    ]
                ),
            ),
            patch.object(
                driver,
                "_extract_checkout_summary",
                AsyncMock(return_value={"totalText": "35,00 BYN", "deliveryText": "Бесплатно", "hasPaidDelivery": False}),
            ),
            patch.object(driver, "_click_place_order", AsyncMock(return_value=True)),
        ):
            res_3ds = await driver.checkout("123456", matched_price_byn=35.0, max_price_byn=50.0, dry_run=False)
        self.assertFalse(res_3ds.ok)
        self.assertTrue(res_3ds.needs_attention)
        self.assertEqual(res_3ds.status, "paused_attention_needed")

        # 5. Auto order completes cleanly
        with (
            patch("tg_marketplace_parser.autobuy.drivers.ozon.asyncio.sleep", AsyncMock()),
            patch.object(driver, "_isolate_cart_item", AsyncMock(return_value={"found": True})),
            patch.object(driver, "_click_go_to_checkout", AsyncMock(return_value=True)),
            patch.object(
                driver,
                "_read_url_and_text",
                AsyncMock(
                    side_effect=[
                        ("https://ozon.by/gocheckout", "оформление"),
                        ("https://ozon.by/my/orderlist", "спасибо за заказ заказ оформлен"),
                    ]
                ),
            ),
            patch.object(
                driver,
                "_extract_checkout_summary",
                AsyncMock(return_value={"totalText": "35,00 BYN", "deliveryText": "Бесплатно", "hasPaidDelivery": False}),
            ),
            patch.object(driver, "_click_place_order", AsyncMock(return_value=True)),
        ):
            res_ok = await driver.checkout("123456", matched_price_byn=35.0, max_price_byn=50.0, dry_run=False)
        self.assertTrue(res_ok.ok)
        self.assertEqual(res_ok.status, "completed")

    async def test_manager_end_to_end_with_mock_driver(self) -> None:
        app, manager = self.make_app()
        fake_driver = SimpleNamespace(
            add_to_cart=AsyncMock(
                return_value=CartResult(ok=True, status="in_cart", actual_price_byn=34.0, screenshot_png=b"cart")
            ),
            remove_from_cart=AsyncMock(return_value=True),
            checkout=AsyncMock(
                return_value=CheckoutResult(
                    ok=True, status="completed", total_price_byn=34.0, screenshot_png=b"done", dry_run=False, reason="Заказ оформлен"
                )
            ),
            check_auth=AsyncMock(),
        )
        manager.drivers["Ozon"] = fake_driver

        # 1. cart_and_confirm -> screenshot sent, confirm_order -> completed
        manager.storage.create_rule(
            name="Техника",
            platform="Ozon",
            topic=TECH_TOPIC,
            min_discount_percent=50.0,
            mode="cart_and_confirm",
        )
        o1 = await manager.process_product(make_product(sku="111111"))
        self.assertEqual(o1.status, "awaiting_confirm")
        self.assertEqual(o1.reserved_byn, 34.0)
        app.bot_client.send_file.assert_awaited_once()
        ok, _ = await manager.confirm_order(o1.order_id)
        self.assertTrue(ok)
        self.assertEqual(manager.storage.get_order(o1.order_id).status, "completed")

        # 2. cancel_order & expire_pending_orders remove from cart and release budget
        o2 = await manager.process_product(make_product(sku="222222"))
        await manager.cancel_order(o2.order_id)
        fake_driver.remove_from_cart.assert_awaited_with("222222")
        self.assertEqual(manager.storage.get_order(o2.order_id).reserved_byn, 0.0)

        o3 = await manager.process_product(make_product(sku="333333"))
        expired = await manager.expire_pending_orders(now=o3.created_at + 1000)
        self.assertEqual(expired, 1)
        fake_driver.remove_from_cart.assert_awaited_with("333333")
        self.assertEqual(manager.storage.get_order(o3.order_id).reserved_byn, 0.0)

        # 3. auto_order_dry_run cleans cart & releases budget
        rule_id = manager.storage.list_rules()[0].rule_id
        manager.storage.delete_rule(rule_id)
        manager.storage.create_rule(
            name="Тест чекаут",
            platform="Ozon",
            topic=TECH_TOPIC,
            min_discount_percent=50.0,
            mode="auto_order_dry_run",
        )
        fake_driver.checkout = AsyncMock(
            return_value=CheckoutResult(
                ok=True, status="dry_run_ready", total_price_byn=34.0, screenshot_png=b"dry", dry_run=True, reason="Тест ок"
            )
        )
        o4 = await manager.process_product(make_product(sku="444444"))
        self.assertEqual(o4.status, "dry_run_ok")
        self.assertEqual(o4.reserved_byn, 0.0)
        fake_driver.remove_from_cart.assert_awaited_with("444444")

        # 4. Variant required degrades to notify_only
        fake_driver.add_to_cart = AsyncMock(
            return_value=CartResult(ok=False, status="requires_variant", requires_variant=True, reason="Нужен размер")
        )
        o5 = await manager.process_product(make_product(sku="555555"))
        self.assertEqual(o5.status, "notified")
        self.assertEqual(o5.reserved_byn, 0.0)

        # 5. auto_order hitting 3DS pauses autobuy and sends VNC URL
        rule2 = manager.storage.list_rules()[0].rule_id
        manager.storage.delete_rule(rule2)
        manager.storage.create_rule(
            name="Авто",
            platform="Ozon",
            topic=TECH_TOPIC,
            min_discount_percent=50.0,
            mode="auto_order",
        )
        fake_driver.add_to_cart = AsyncMock(
            return_value=CartResult(ok=True, status="in_cart", actual_price_byn=34.0, screenshot_png=b"cart")
        )
        fake_driver.checkout = AsyncMock(
            return_value=CheckoutResult(
                ok=False, status="paused_attention_needed", needs_attention=True, screenshot_png=b"3ds", reason="3DS"
            )
        )
        app.bot_client.send_file.reset_mock()
        o6 = await manager.process_product(make_product(sku="666666"))
        self.assertEqual(o6.status, "paused_attention_needed")
        self.assertTrue(manager.is_paused())
        caption = app.bot_client.send_file.await_args.kwargs["caption"]
        self.assertIn("http://192.168.31.6:3002", caption)
