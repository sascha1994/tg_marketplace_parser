import asyncio
from contextlib import suppress
from datetime import datetime
import logging
import time
from zoneinfo import ZoneInfo
from ..common import log
from ..models import ProductInfo
from .browser_client import AutobuyBrowserClient
from .drivers import AuthStatus, OzonPurchaseDriver, PurchaseDriver
from .matcher import match_product_to_rules
from .models import AutobuyMatch, AutobuyOrder
from .storage import AutobuyStorage
from .telegram_ui import send_attention_alert, send_order_notification


class AutobuyManager:
    """Асинхронный менеджер правил автопокупки, резерва бюджета, драйверов и уведомлений."""

    def __init__(self, app):
        self.app = app
        self.storage = AutobuyStorage(app.db)
        self.browser_client = AutobuyBrowserClient(app.settings)
        self.drivers: dict[str, PurchaseDriver] = {
            "Ozon": OzonPurchaseDriver(self.browser_client),
        }
        self.queue: asyncio.Queue[ProductInfo] = asyncio.Queue(maxsize=200)
        self._worker_task: asyncio.Task | None = None
        self._expiry_task: asyncio.Task | None = None

    def get_driver(self, platform: str) -> PurchaseDriver | None:
        driver = self.drivers.get(platform)
        if driver is None:
            return None
        driver_client = getattr(driver, "browser_client", None)
        if driver_client is self.browser_client and not self.browser_client.is_configured:
            return None
        return driver

    def is_feature_enabled(self) -> bool:
        return bool(getattr(getattr(self.app, "settings", None), "autobuy_enabled", False))

    def is_paused(self) -> bool:
        return self.app.db.get_setting("autobuy_paused", "false") == "true"

    def is_runtime_enabled(self) -> bool:
        return self.app.db.get_setting("autobuy_runtime_enabled", "true") == "true"

    def is_runtime_active(self) -> bool:
        return self.is_feature_enabled() and self.is_runtime_enabled() and not self.is_paused()

    def get_daily_budget_byn(self) -> float:
        raw = self.app.db.get_setting("autobuy_daily_budget_byn", "")
        if raw:
            with suppress(ValueError, TypeError):
                return max(0.0, float(raw))
        return max(0.0, float(getattr(self.app.settings, "autobuy_daily_budget_byn", 100.0)))

    def set_daily_budget_byn(self, amount: float) -> None:
        self.app.db.set_setting("autobuy_daily_budget_byn", f"{max(0.0, float(amount)):.2f}")

    def get_day_start_ts(self, now_ts: float | None = None) -> int:
        tz_name = getattr(getattr(self.app, "settings", None), "timezone", "Europe/Minsk") or "Europe/Minsk"
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = ZoneInfo("Europe/Minsk")
        current_ts = time.time() if now_ts is None else float(now_ts)
        now_dt = datetime.fromtimestamp(current_ts, tz)
        midnight = datetime(now_dt.year, now_dt.month, now_dt.day, 0, 0, 0, tzinfo=tz)
        return int(midnight.timestamp())

    def notify_chat_id(self) -> int:
        custom_id = getattr(getattr(self.app, "settings", None), "autobuy_notify_chat_id", None)
        return int(custom_id or self.app.settings.admin_id)

    def enqueue_product(self, product: ProductInfo) -> bool:
        if not self.is_runtime_active():
            return False
        try:
            self.queue.put_nowait(product)
            return True
        except asyncio.QueueFull:
            log("Очередь автопокупки переполнена — товар пропущен", logging.WARNING)
            return False

    async def check_platform_auth(self, platform: str = "Ozon") -> AuthStatus:
        driver = self.get_driver(platform)
        if driver is None:
            return AuthStatus(
                authenticated=False,
                reason="buyer-browser не настроен (укажите AUTOBUY_BROWSER_CDP_URL)",
            )
        return await driver.check_auth()

    async def _execute_checkout(
        self,
        order: AutobuyOrder,
        match: AutobuyMatch | None,
        driver: PurchaseDriver,
        *,
        dry_run: bool,
    ) -> AutobuyOrder:
        rule = match.rule if match is not None else (self.storage.get_rule(order.rule_id) if order.rule_id else None)
        max_price_byn = rule.max_price_byn if rule else 0.0
        max_drift = float(getattr(self.app.settings, "autobuy_max_price_drift_percent", 5.0))
        res = await driver.checkout(
            order.sku,
            order.matched_price_byn,
            max_price_byn=max_price_byn,
            max_drift_percent=max_drift,
            dry_run=dry_run,
        )

        if res.status == "dry_run_ready":
            with suppress(Exception):
                await driver.remove_from_cart(order.sku)
            updated = self.storage.update_order_status(
                order.order_id,
                "dry_run_ok",
                note=res.reason,
                release_budget=True,
            ) or order
            with suppress(Exception):
                await send_order_notification(self, updated, match, screenshot_png=res.screenshot_png)
            return updated

        if res.ok:
            updated = self.storage.update_order_status(
                order.order_id,
                "completed",
                note=res.reason,
                release_budget=False,
            ) or order
            with suppress(Exception):
                await send_order_notification(self, updated, match, screenshot_png=res.screenshot_png)
            return updated

        if res.needs_attention:
            self.app.db.set_setting("autobuy_paused", "true")
            updated = self.storage.update_order_status(
                order.order_id,
                "paused_attention_needed",
                note=res.reason,
                release_budget=False,
            ) or order
            with suppress(Exception):
                await send_attention_alert(
                    self,
                    f"🛑 Автопокупка #{order.order_id} поставлена на паузу: {res.reason}\n"
                    f"• {order.title}\n"
                    f"• Цена: {order.matched_price_byn:.2f} BYN",
                    screenshot_png=res.screenshot_png,
                )
            return updated

        with suppress(Exception):
            await driver.remove_from_cart(order.sku)
        updated = self.storage.update_order_status(
            order.order_id,
            "failed",
            note=res.reason,
            release_budget=True,
        ) or order
        with suppress(Exception):
            await send_order_notification(self, updated, match, screenshot_png=res.screenshot_png)
        return updated

    async def process_product(self, product: ProductInfo) -> AutobuyOrder | None:
        if not self.is_runtime_active():
            return None

        rules = self.storage.list_rules(enabled_only=True)
        match = match_product_to_rules(product, rules)
        if match is None:
            return None

        rule = match.rule
        price = float(product.price_byn or 0.0)
        now_ts = int(time.time())
        day_start = self.get_day_start_ts(now_ts)
        cooldown_days = int(getattr(self.app.settings, "autobuy_sku_cooldown_days", 30))

        driver = self.get_driver(product.platform) if rule.mode != "notify_only" else None
        screenshot_png: bytes | None = None
        effective_mode = rule.mode

        if rule.mode == "notify_only":
            status = "notified"
            reserved_byn = 0.0
            note = "Уведомление по правилу"
        elif driver is None:
            status = "awaiting_confirm"
            reserved_byn = price
            note = "Ожидает подтверждения (браузерный драйвер покупки не подключён)"
        else:
            if self.storage.is_sku_on_cooldown(product.sku_key, cooldown_days, now_ts):
                log(f"Автопокупка {product.sku_key} пропущена (cooldown)")
                return None

            cart_res = await driver.add_to_cart(
                product.sku or "",
                product.canonical_url,
                max_price_byn=rule.max_price_byn,
            )
            if cart_res.requires_variant or cart_res.is_global:
                effective_mode = "notify_only"
                status = "notified"
                reserved_byn = 0.0
                note = cart_res.reason
                screenshot_png = cart_res.screenshot_png
            elif cart_res.needs_attention:
                self.app.db.set_setting("autobuy_paused", "true")
                with suppress(Exception):
                    await send_attention_alert(
                        self,
                        f"🛑 Автопокупка поставлена на паузу при обработке {product.platform} {product.sku}:\n"
                        f"• {cart_res.reason}\n"
                        f"• {product.display_title}",
                        screenshot_png=cart_res.screenshot_png,
                    )
                return None
            elif not cart_res.ok:
                log(f"Автопокупка {product.sku_key} не добавлена в корзину ({cart_res.status}): {cart_res.reason}")
                return None
            else:
                if cart_res.actual_price_byn is not None and cart_res.actual_price_byn > 0:
                    price = cart_res.actual_price_byn
                status = "awaiting_confirm"
                reserved_byn = price
                screenshot_png = cart_res.screenshot_png
                note = "Товар добавлен в корзину и изолирован"

        order, reject_reason = self.storage.try_reserve_order(
            rule_id=rule.rule_id,
            sku_key=product.sku_key,
            platform=product.platform,
            sku=product.sku or "",
            title=product.display_title,
            canonical_url=product.canonical_url,
            topic=match.topic,
            matched_price_byn=price,
            avg_month_price_byn=product.avg_month_price_byn,
            discount_percent=match.discount_percent,
            reserved_byn=reserved_byn,
            mode=effective_mode,
            status=status,
            note=note,
            day_start_ts=day_start,
            daily_budget_byn=self.get_daily_budget_byn(),
            cooldown_days=cooldown_days,
            max_items_per_day=rule.max_items_per_day,
            now=now_ts,
        )
        if order is None:
            if driver is not None and status == "awaiting_confirm":
                with suppress(Exception):
                    await driver.remove_from_cart(product.sku or "")
            log(f"Автопокупка {product.sku_key} отклонена ({reject_reason}) по правилу #{rule.rule_id}")
            return None

        log(
            f"Автопокупка [{effective_mode}] правило #{rule.rule_id} ({rule.name}): "
            f"{product.platform} {product.sku} за {price:.2f} BYN"
        )

        if driver is not None and effective_mode in {"auto_order_dry_run", "auto_order"}:
            return await self._execute_checkout(
                order,
                match,
                driver,
                dry_run=(effective_mode == "auto_order_dry_run"),
            )

        try:
            await send_order_notification(self, order, match, screenshot_png=screenshot_png)
        except Exception as exc:
            log(f"Не удалось отправить уведомление автопокупки #{order.order_id}: {exc}", logging.WARNING)
        return order

    async def confirm_order(self, order_id: int) -> tuple[bool, str]:
        order = self.storage.get_order(order_id)
        if order is None:
            return False, "Заказ не найден"
        if order.status != "awaiting_confirm":
            return False, f"Заказ уже в статусе: {order.status}"

        driver = self.get_driver(order.platform)
        if driver is None:
            self.storage.update_order_status(
                order_id,
                "confirmed",
                note="Подтверждено администратором (buyer-browser не подключён)",
            )
            return True, "Заказ подтверждён"

        rule = self.storage.get_rule(order.rule_id) if order.rule_id else None
        match = AutobuyMatch(rule=rule, topic=order.topic, discount_percent=order.discount_percent) if rule else None
        updated = await self._execute_checkout(
            order,
            match,
            driver,
            dry_run=(order.mode == "auto_order_dry_run"),
        )
        if updated.status == "completed":
            return True, "Заказ успешно оформлен"
        if updated.status == "dry_run_ok":
            return True, "Тестовый чекаут пройден"
        return False, updated.note or "Не удалось оформить заказ"

    async def cancel_order(self, order_id: int) -> tuple[bool, str]:
        order = self.storage.get_order(order_id)
        if order is None:
            return False, "Заказ не найден"
        if order.status not in {"awaiting_confirm", "confirmed"}:
            return False, f"Нельзя отменить заказ в статусе: {order.status}"
        driver = self.get_driver(order.platform)
        if driver is not None:
            with suppress(Exception):
                await driver.remove_from_cart(order.sku)
        self.storage.update_order_status(
            order_id,
            "cancelled",
            note="Отменено администратором",
            release_budget=True,
        )
        return True, "Заказ отменён, бюджет освобождён"

    async def block_order_sku(self, order_id: int) -> tuple[bool, str]:
        order = self.storage.get_order(order_id)
        if order is None:
            return False, "Заказ не найден"
        driver = self.get_driver(order.platform)
        if driver is not None:
            with suppress(Exception):
                await driver.remove_from_cart(order.sku)
        self.storage.update_order_status(
            order_id,
            "blocked",
            note="SKU заблокирован администратором",
            release_budget=True,
        )
        return True, f"SKU {order.sku_key} заблокирован для автопокупки"

    async def expire_pending_orders(self, now: int | None = None) -> int:
        current_now = int(time.time()) if now is None else int(now)
        timeout_seconds = int(getattr(self.app.settings, "autobuy_confirm_timeout_seconds", 900))
        expired = self.storage.get_expired_awaiting_orders(current_now, timeout_seconds)
        if not expired:
            return 0

        bot_client = getattr(self.app, "bot_client", None)
        is_connected = getattr(bot_client, "is_connected", None)
        can_send = bot_client is not None and (not callable(is_connected) or is_connected())

        for order in expired:
            driver = self.get_driver(order.platform)
            if driver is not None:
                with suppress(Exception):
                    await driver.remove_from_cart(order.sku)
            self.storage.update_order_status(
                order.order_id,
                "expired",
                note="Истёк таймаут подтверждения",
                release_budget=True,
                now=current_now,
            )
            if can_send:
                with suppress(Exception):
                    await bot_client.send_message(
                        self.notify_chat_id(),
                        f"⌛ Автопокупка #{order.order_id} отменена по таймауту подтверждения:\n"
                        f"• {order.title}\n"
                        f"• Бюджет {order.reserved_byn:.2f} BYN освобождён.",
                        link_preview=False,
                    )
        return len(expired)

    async def _worker_loop(self) -> None:
        while True:
            product = await self.queue.get()
            try:
                await self.process_product(product)
            except Exception as exc:
                log(f"Ошибка воркера автопокупки: {type(exc).__name__}: {exc}", logging.WARNING)
            finally:
                self.queue.task_done()

    async def _expiry_loop(self) -> None:
        while True:
            await asyncio.sleep(60)
            with suppress(Exception):
                await self.expire_pending_orders()

    async def start(self) -> None:
        if not self.is_feature_enabled():
            return
        if self._worker_task is None:
            self._worker_task = asyncio.create_task(self._worker_loop(), name="autobuy-worker")
        if self._expiry_task is None:
            self._expiry_task = asyncio.create_task(self._expiry_loop(), name="autobuy-expiry")
        log("Модуль автопокупки запущен")

    async def stop(self) -> None:
        tasks = [t for t in (self._worker_task, self._expiry_task) if t is not None]
        self._worker_task = None
        self._expiry_task = None
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.browser_client.close()
