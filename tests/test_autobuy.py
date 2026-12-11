import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from tg_marketplace_parser.admin import AdminMixin
from tg_marketplace_parser.autobuy import (
    AutobuyManager,
    AutobuyRule,
    AutobuyStorage,
    match_product_to_rules,
    parse_keyword_filter_input,
)
from tg_marketplace_parser.autobuy.telegram_ui import (
    handle_autobuy_callback,
    handle_autobuy_text_input,
)
from tg_marketplace_parser.config import Settings
from tg_marketplace_parser.models import Job, ParserState, ProductInfo
from tg_marketplace_parser.pipeline import PipelineMixin
from tg_marketplace_parser.storage import DuplicateDB
from tg_marketplace_parser.topics import CLEANING_TOPIC, HOME_TOPIC, TECH_TOPIC


def make_settings(*, autobuy_enabled: bool = True, daily_budget: float = 100.0) -> Settings:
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
        autobuy_enabled=autobuy_enabled,
        autobuy_daily_budget_byn=daily_budget,
        autobuy_sku_cooldown_days=30,
        autobuy_confirm_timeout_seconds=900,
    )


def make_product(
    *,
    platform: str = "Ozon",
    sku: str = "123456",
    title: str = "Беспроводные наушники TWS Pro",
    category: str = "Электроника > Наушники и аудиотехника",
    price_byn: float = 35.0,
    avg_month_price_byn: float | None = 100.0,
    old_price_byn: float | None = 150.0,
    rating: float | None = 4.8,
    reviews_count: int | None = 120,
    in_stock: bool = True,
) -> ProductInfo:
    return ProductInfo(
        original_url=f"https://ozon.by/product/{sku}/",
        resolved_url=f"https://ozon.by/product/{sku}/",
        platform=platform,
        sku=sku,
        canonical_url=f"https://ozon.by/product/{sku}/",
        sku_key=f"{platform.lower()}:{sku}",
        title=title,
        category=category,
        price_byn=price_byn,
        avg_month_price_byn=avg_month_price_byn,
        old_price_byn=old_price_byn,
        rating=rating,
        reviews_count=reviews_count,
        in_stock=in_stock,
    )


class FakeEvent:
    def __init__(self, data: bytes = b"") -> None:
        self.data = data
        self.respond = AsyncMock()
        self.edit = AsyncMock()
        self.answer = AsyncMock()


class AutobuyTests(unittest.IsolatedAsyncioTestCase):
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

    def make_app(self, *, autobuy_enabled: bool = True, daily_budget: float = 100.0):
        class App(AdminMixin, PipelineMixin):
            pass

        app = App()
        app.settings = make_settings(autobuy_enabled=autobuy_enabled, daily_budget=daily_budget)
        app.db = self.db
        app.state = ParserState()
        app.bot_client = SimpleNamespace(
            is_connected=lambda: True,
            send_message=AsyncMock(),
        )
        app.autobuy = AutobuyManager(app)
        app._reset_admin_input_modes()
        return app

    def test_parse_keyword_filter_input(self) -> None:
        self.assertEqual(parse_keyword_filter_input("-"), ((), ()))
        self.assertEqual(parse_keyword_filter_input("кофе, чай"), (("кофе", "чай"), ()))
        self.assertEqual(
            parse_keyword_filter_input("+кофе, зерно -капсулы, 3в1"),
            (("кофе", "зерно"), ("капсулы", "3в1")),
        )
        self.assertEqual(parse_keyword_filter_input("mini-usb, кабель"), (("mini-usb", "кабель"), ()))

    def test_matcher_checks_topic_strict_avg_discount_quality_and_keywords(self) -> None:
        rule = AutobuyRule(
            rule_id=1,
            name="Техника 60%",
            enabled=True,
            platform="Ozon",
            topic=TECH_TOPIC,
            min_discount_percent=60.0,
            max_price_byn=50.0,
            min_rating=4.6,
            min_reviews=50,
            include_keywords=("наушники",),
            exclude_keywords=("уценка", "б/у"),
        )
        good = make_product()
        match = match_product_to_rules(good, [rule])
        self.assertIsNotNone(match)
        self.assertEqual(match.topic, TECH_TOPIC)
        self.assertAlmostEqual(match.discount_percent, 65.0)

        # Missing avg_month_price_byn must NOT match even with huge old_price_byn
        no_avg = make_product(avg_month_price_byn=None, old_price_byn=500.0)
        self.assertIsNone(match_product_to_rules(no_avg, [rule]))

        # Wrong topic
        wrong_topic = make_product(
            title="Гель для стирки",
            category="Бытовая химия > Для стирки",
        )
        self.assertIsNone(match_product_to_rules(wrong_topic, [rule]))

        # Excluded keyword
        excluded = make_product(title="Беспроводные наушники уценка")
        self.assertIsNone(match_product_to_rules(excluded, [rule]))

        # Low rating / low reviews / high price / wrong platform
        self.assertIsNone(match_product_to_rules(make_product(rating=4.2), [rule]))
        self.assertIsNone(match_product_to_rules(make_product(reviews_count=10), [rule]))
        self.assertIsNone(match_product_to_rules(make_product(price_byn=55.0, avg_month_price_byn=200.0), [rule]))
        self.assertIsNone(match_product_to_rules(make_product(platform="Wildberries"), [rule]))

    def test_storage_crud_cooldown_rule_limit_and_budget_guardrails(self) -> None:
        storage = AutobuyStorage(self.db)
        rule = storage.create_rule(
            name="Бытовая химия",
            platform="any",
            topic=CLEANING_TOPIC,
            min_discount_percent=50.0,
            max_price_byn=45.0,
            mode="cart_and_confirm",
            max_items_per_day=2,
            now=1000,
        )
        self.assertEqual(len(storage.list_rules()), 1)
        toggled = storage.toggle_rule(rule.rule_id)
        self.assertFalse(toggled.enabled)
        storage.toggle_rule(rule.rule_id)
        cycled = storage.cycle_rule_mode(rule.rule_id)
        self.assertEqual(cycled.mode, "auto_order_dry_run")

        # First reservation succeeds
        o1, r1 = storage.try_reserve_order(
            rule_id=rule.rule_id,
            sku_key="ozon:100",
            platform="Ozon",
            sku="100",
            title="Средство 1",
            canonical_url="https://ozon.by/product/100/",
            topic=CLEANING_TOPIC,
            matched_price_byn=40.0,
            avg_month_price_byn=100.0,
            discount_percent=60.0,
            reserved_byn=40.0,
            mode="cart_and_confirm",
            status="awaiting_confirm",
            day_start_ts=900,
            daily_budget_byn=60.0,
            cooldown_days=30,
            max_items_per_day=2,
            now=1000,
        )
        self.assertIsNotNone(o1)
        self.assertEqual(r1, "")

        # Same SKU within 30 days hits cooldown
        o_dup, r_dup = storage.try_reserve_order(
            rule_id=rule.rule_id,
            sku_key="ozon:100",
            platform="Ozon",
            sku="100",
            title="Средство 1",
            canonical_url="https://ozon.by/product/100/",
            topic=CLEANING_TOPIC,
            matched_price_byn=40.0,
            avg_month_price_byn=100.0,
            discount_percent=60.0,
            reserved_byn=10.0,
            mode="cart_and_confirm",
            status="awaiting_confirm",
            day_start_ts=900,
            daily_budget_byn=60.0,
            cooldown_days=30,
            max_items_per_day=2,
            now=1000 + 86400,
        )
        self.assertIsNone(o_dup)
        self.assertEqual(r_dup, "cooldown")

        # Another SKU exceeding daily budget (40 + 30 > 60) hits budget limit
        o_budget, r_budget = storage.try_reserve_order(
            rule_id=rule.rule_id,
            sku_key="ozon:200",
            platform="Ozon",
            sku="200",
            title="Средство 2",
            canonical_url="https://ozon.by/product/200/",
            topic=CLEANING_TOPIC,
            matched_price_byn=30.0,
            avg_month_price_byn=100.0,
            discount_percent=70.0,
            reserved_byn=30.0,
            mode="cart_and_confirm",
            status="awaiting_confirm",
            day_start_ts=900,
            daily_budget_byn=60.0,
            cooldown_days=30,
            max_items_per_day=2,
            now=1100,
        )
        self.assertIsNone(o_budget)
        self.assertEqual(r_budget, "budget")

        # Cancel o1 releases budget, so o_budget now succeeds
        storage.update_order_status(o1.order_id, "cancelled", release_budget=True, now=1150)
        self.assertEqual(storage.get_daily_spent_and_reserved(900), 0.0)
        o2, r2 = storage.try_reserve_order(
            rule_id=rule.rule_id,
            sku_key="ozon:200",
            platform="Ozon",
            sku="200",
            title="Средство 2",
            canonical_url="https://ozon.by/product/200/",
            topic=CLEANING_TOPIC,
            matched_price_byn=30.0,
            avg_month_price_byn=100.0,
            discount_percent=70.0,
            reserved_byn=30.0,
            mode="cart_and_confirm",
            status="awaiting_confirm",
            day_start_ts=900,
            daily_budget_byn=60.0,
            cooldown_days=30,
            max_items_per_day=2,
            now=1200,
        )
        self.assertIsNotNone(o2)
        self.assertEqual(r2, "")

        # Third distinct SKU within same day hits rule_limit (max_items_per_day=2; o1 was cancelled so 1 active, let's add one more first)
        o3, _ = storage.try_reserve_order(
            rule_id=rule.rule_id,
            sku_key="ozon:300",
            platform="Ozon",
            sku="300",
            title="Средство 3",
            canonical_url="https://ozon.by/product/300/",
            topic=CLEANING_TOPIC,
            matched_price_byn=10.0,
            avg_month_price_byn=50.0,
            discount_percent=80.0,
            reserved_byn=10.0,
            mode="cart_and_confirm",
            status="awaiting_confirm",
            day_start_ts=900,
            daily_budget_byn=60.0,
            cooldown_days=30,
            max_items_per_day=2,
            now=1250,
        )
        self.assertIsNotNone(o3)
        o4, r4 = storage.try_reserve_order(
            rule_id=rule.rule_id,
            sku_key="ozon:400",
            platform="Ozon",
            sku="400",
            title="Средство 4",
            canonical_url="https://ozon.by/product/400/",
            topic=CLEANING_TOPIC,
            matched_price_byn=10.0,
            avg_month_price_byn=50.0,
            discount_percent=80.0,
            reserved_byn=10.0,
            mode="cart_and_confirm",
            status="awaiting_confirm",
            day_start_ts=900,
            daily_budget_byn=60.0,
            cooldown_days=30,
            max_items_per_day=2,
            now=1300,
        )
        self.assertIsNone(o4)
        self.assertEqual(r4, "rule_limit")

        self.assertTrue(storage.delete_rule(rule.rule_id))

    async def test_manager_modes_notifications_and_timeout_expiry(self) -> None:
        app = self.make_app(autobuy_enabled=True, daily_budget=100.0)
        manager = app.autobuy
        manager.storage.create_rule(
            name="Уведомления",
            platform="Ozon",
            topic=TECH_TOPIC,
            min_discount_percent=50.0,
            mode="notify_only",
        )
        order_notify = await manager.process_product(make_product(sku="111"))
        self.assertIsNotNone(order_notify)
        self.assertEqual(order_notify.status, "notified")
        self.assertEqual(order_notify.reserved_byn, 0.0)
        app.bot_client.send_message.assert_awaited_once()
        self.assertIsNone(app.bot_client.send_message.await_args.kwargs["buttons"])

        app.bot_client.send_message.reset_mock()
        manager.storage.create_rule(
            name="Дом 50%",
            platform="Ozon",
            topic=HOME_TOPIC,
            min_discount_percent=50.0,
            mode="cart_and_confirm",
        )
        home_prod = make_product(
            sku="222",
            title="Сковорода антипригарная 26 см",
            category="Дом и сад > Посуда для приготовления",
            price_byn=25.0,
            avg_month_price_byn=100.0,
        )
        order_confirm = await manager.process_product(home_prod)
        self.assertIsNotNone(order_confirm)
        self.assertEqual(order_confirm.status, "awaiting_confirm")
        self.assertEqual(order_confirm.reserved_byn, 25.0)
        self.assertIsNotNone(app.bot_client.send_message.await_args.kwargs["buttons"])

        # Confirm / expire / block lifecycle
        expired_count = await manager.expire_pending_orders(now=order_confirm.created_at + 1000)
        self.assertEqual(expired_count, 1)
        expired_order = manager.storage.get_order(order_confirm.order_id)
        self.assertEqual(expired_order.status, "expired")
        self.assertEqual(expired_order.reserved_byn, 0.0)

        # Disabled feature gates enqueue_product and process_product
        disabled_app = self.make_app(autobuy_enabled=False)
        self.assertFalse(disabled_app.autobuy.enqueue_product(home_prod))
        self.assertIsNone(await disabled_app.autobuy.process_product(home_prod))

    async def test_pipeline_hook_enqueues_main_and_skips_test_and_disabled(self) -> None:
        app = self.make_app(autobuy_enabled=True)
        product = make_product(sku="555666")
        app.extract_links_from_job = lambda _job: [product.original_url]
        app.resolve_url = AsyncMock(return_value=product.resolved_url)
        app.enrich_product_with_card = AsyncMock(return_value=product)
        app.passes_ozon_discount_filter = lambda _p: False  # Even if channel skips it, autobuy evaluates after blocklist
        app.record_job_result = lambda *_a, **_kw: None

        msg = SimpleNamespace(id=1, raw_text=product.original_url, media=None, entities=None)
        await app.process_job(Job(messages=[msg], source_chat_id=10, target_channel="main"))
        self.assertEqual(app.autobuy.queue.qsize(), 1)

        # Test channel job should NOT enqueue into autobuy
        msg2 = SimpleNamespace(id=2, raw_text=product.original_url, media=None, entities=None)
        await app.process_job(Job(messages=[msg2], source_chat_id=10, target_channel="test"))
        self.assertEqual(app.autobuy.queue.qsize(), 1)

        # Disabled autobuy does NOT enqueue
        disabled_app = self.make_app(autobuy_enabled=False)
        disabled_app.resolve_url = AsyncMock(return_value=product.resolved_url)
        disabled_app.enrich_product_with_card = AsyncMock(return_value=product)
        disabled_app.passes_ozon_discount_filter = lambda _p: False
        disabled_app.record_job_result = lambda *_a, **_kw: None
        msg3 = SimpleNamespace(id=3, raw_text=product.original_url, media=None, entities=None)
        await disabled_app.process_job(Job(messages=[msg3], source_chat_id=10, target_channel="main"))
        self.assertEqual(disabled_app.autobuy.queue.qsize(), 0)

    async def test_admin_keyboard_wizard_and_order_callbacks(self) -> None:
        disabled_app = self.make_app(autobuy_enabled=False)
        self.assertEqual(len(disabled_app.get_admin_keyboard()), 4)

        app = self.make_app(autobuy_enabled=True)
        self.assertEqual(len(app.get_admin_keyboard()), 5)

        # Walk through rule creation wizard
        await handle_autobuy_callback(app, FakeEvent(b"ab_add_start"))
        await handle_autobuy_callback(app, FakeEvent(b"ab_wiz_plat:Ozon"))
        await handle_autobuy_callback(app, FakeEvent(b"ab_wiz_topic:4"))  # Техника и электроника
        self.assertTrue(await handle_autobuy_text_input(app, FakeEvent(), "60"))
        self.assertTrue(await handle_autobuy_text_input(app, FakeEvent(), "45"))
        self.assertTrue(await handle_autobuy_text_input(app, FakeEvent(), "4.6 50"))
        self.assertTrue(await handle_autobuy_text_input(app, FakeEvent(), "+наушники -уценка"))
        await handle_autobuy_callback(app, FakeEvent(b"ab_wiz_mode:cart_and_confirm"))

        rules = app.autobuy.storage.list_rules()
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0].platform, "Ozon")
        self.assertEqual(rules[0].topic, TECH_TOPIC)
        self.assertEqual(rules[0].min_discount_percent, 60.0)
        self.assertEqual(rules[0].max_price_byn, 45.0)
        self.assertEqual(rules[0].min_rating, 4.6)
        self.assertEqual(rules[0].min_reviews, 50)
        self.assertEqual(rules[0].include_keywords, ("наушники",))
        self.assertEqual(rules[0].exclude_keywords, ("уценка",))

        # Order confirmation / cancel / block callbacks
        order1 = await app.autobuy.process_product(make_product(sku="701"))
        ok_evt = FakeEvent(f"ab_ord_ok:{order1.order_id}".encode())
        await handle_autobuy_callback(app, ok_evt)
        self.assertEqual(app.autobuy.storage.get_order(order1.order_id).status, "confirmed")

        order2 = await app.autobuy.process_product(make_product(sku="702"))
        cancel_evt = FakeEvent(f"ab_ord_cancel:{order2.order_id}".encode())
        await handle_autobuy_callback(app, cancel_evt)
        self.assertEqual(app.autobuy.storage.get_order(order2.order_id).status, "cancelled")
        self.assertEqual(app.autobuy.storage.get_order(order2.order_id).reserved_byn, 0.0)

        order3 = await app.autobuy.process_product(make_product(sku="703"))
        block_evt = FakeEvent(f"ab_ord_block:{order3.order_id}".encode())
        await handle_autobuy_callback(app, block_evt)
        self.assertEqual(app.autobuy.storage.get_order(order3.order_id).status, "blocked")
        self.assertTrue(app.autobuy.storage.is_sku_on_cooldown("ozon:703", 30))
