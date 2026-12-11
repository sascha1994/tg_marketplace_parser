import asyncio
from contextlib import suppress
import re
from ...pricing import convert_to_byn, parse_price_value_and_currency
from .base import AuthStatus, CartResult, CheckoutResult, PurchaseDriver

_CAPTCHA_OR_3DS_MARKERS = (
    "доступ ограничен",
    "подтвердите, что вы не робот",
    "проверяем браузер",
    "captcha",
    "incidentid",
    "3d-secure",
    "3ds",
    "код из смс",
    "введите код подтверждения",
    "подтверждение платежа",
    "подтвердите оплату",
)

_LOGIN_MARKERS = (
    "войдите в аккаунт",
    "войти или зарегистрироваться",
    "вход по номеру телефона",
    "введите номер телефона",
)

_AUTH_OK_MARKERS = (
    "мои заказы",
    "ozon карта",
    "ozon счёт",
    "личный кабинет",
    "баллы и бонусы",
    "выйти",
)

_GLOBAL_MARKERS = (
    "ozon global",
    "доставка из-за рубежа",
    "товар из-за рубежа",
    "из-за границы",
    "паспортные данные для таможни",
)

_VARIANT_MARKERS = (
    "выберите размер",
    "укажите размер",
    "выберите вариант",
)

_OOS_MARKERS = (
    "товар закончился",
    "нет в наличии",
    "раскупили",
    "не доставляется в ваш регион",
)

_ORDER_SUCCESS_MARKERS = (
    "заказ оформлен",
    "спасибо за заказ",
    "заказ принят",
    "заказ успешно создан",
)


class OzonPurchaseDriver(PurchaseDriver):
    """Браузерный драйвер автопокупки Ozon через изолированный buyer-browser."""

    platform = "Ozon"

    def __init__(self, browser_client):
        self.browser_client = browser_client

    @staticmethod
    async def _read_url_and_text(page) -> tuple[str, str]:
        url = str(getattr(page, "url", "") or "").lower()
        body_text = ""
        with suppress(Exception):
            raw = await page.evaluate("() => (document.body ? document.body.innerText : '')")
            if isinstance(raw, str):
                body_text = raw.lower()
        return url, body_text

    @staticmethod
    def _detect_attention_reason(url_lower: str, text_lower: str) -> str:
        if any(m in url_lower for m in ("/login", "/signin", "passport", "3ds", "acs")):
            return "Требуется авторизация или банковское подтверждение (3DS)"
        if any(m in text_lower for m in _CAPTCHA_OR_3DS_MARKERS):
            return "Обнаружена капча, антибот или запрос 3DS/SMS-подтверждения"
        if any(m in text_lower for m in _LOGIN_MARKERS):
            return "Аккаунт Ozon разлогинен — требуется вход через VNC"
        return ""

    @staticmethod
    def _detect_global_reason(text_lower: str) -> str:
        if any(m in text_lower for m in _GLOBAL_MARKERS):
            return "Товар из-за рубежа (Ozon Global) отклонён предохранителем"
        return ""

    @staticmethod
    async def _check_variant_required(page, text_lower: str) -> bool:
        if any(m in text_lower for m in _VARIANT_MARKERS):
            return True
        with suppress(Exception):
            has_aspect = await page.evaluate(
                """() => {
                    const aspect = document.querySelector('[data-widget="webAspects"]');
                    if (!aspect) return false;
                    const txt = (aspect.innerText || '').toLowerCase();
                    if (txt.includes('размер')) return true;
                    const items = aspect.querySelectorAll('a, button');
                    return items.length > 1;
                }"""
            )
            return bool(has_aspect)
        return False

    @staticmethod
    async def _click_add_to_cart(page) -> bool:
        for sel in (
            '[data-widget="webAddToCart"] button',
            'button:has-text("Добавить в корзину")',
            'button:has-text("В корзину")',
        ):
            with suppress(Exception):
                el = await page.query_selector(sel)
                if el:
                    await el.click(timeout=2500)
                    return True
        with suppress(Exception):
            clicked = await page.evaluate(
                """() => {
                    const btns = Array.from(document.querySelectorAll('button'));
                    for (const b of btns) {
                        const t = (b.innerText || b.textContent || '').trim().toLowerCase();
                        if (!b.disabled && (t === 'в корзину' || t.includes('добавить в корзину'))) {
                            b.click();
                            return true;
                        }
                    }
                    return false;
                }"""
            )
            return bool(clicked)
        return False

    @staticmethod
    async def _isolate_cart_item(page, sku: str) -> dict:
        with suppress(Exception):
            res = await page.evaluate(
                """({ sku }) => {
                    const links = Array.from(document.querySelectorAll('a[href*="/product/"]'));
                    const seenRows = new Set();
                    let found = false;
                    let priceText = '';
                    let otherUnchecked = 0;

                    for (const link of links) {
                        const href = link.getAttribute('href') || '';
                        const row = link.closest('[data-widget*="cartItem" i], [data-widget="split"] > div, tr, article, li') || link.parentElement?.parentElement;
                        if (!row || seenRows.has(row)) continue;
                        seenRows.add(row);

                        const cb = row.querySelector('input[type="checkbox"], [role="checkbox"]');
                        const isTarget = href.includes(String(sku));
                        if (isTarget) {
                            found = true;
                            if (cb) {
                                const checked = cb.checked !== undefined ? cb.checked : cb.getAttribute('aria-checked') === 'true';
                                if (!checked) cb.click();
                            }
                            const txt = row.innerText || '';
                            const m = txt.match(/\\d[\\d\\s\\u00a0]*(?:[.,]\\d{1,2})?\\s*(?:BYN|бел\\.?\\s*руб\\.?|р\\.|₽|RUB)/i);
                            if (m) priceText = m[0];
                        } else if (cb) {
                            const checked = cb.checked !== undefined ? cb.checked : cb.getAttribute('aria-checked') === 'true';
                            if (checked) {
                                cb.click();
                                otherUnchecked += 1;
                            }
                        }
                    }
                    return { found, priceText, otherUnchecked };
                }""",
                {"sku": str(sku)},
            )
            if isinstance(res, dict):
                return res
        return {"found": False, "priceText": "", "otherUnchecked": 0}

    @staticmethod
    async def _remove_sku_from_cart_page(page, sku: str) -> bool:
        removed = False
        with suppress(Exception):
            removed = bool(
                await page.evaluate(
                    """({ sku }) => {
                        const links = Array.from(document.querySelectorAll('a[href*="/product/"]'));
                        for (const link of links) {
                            const href = link.getAttribute('href') || '';
                            if (!href.includes(String(sku))) continue;
                            const row = link.closest('[data-widget*="cartItem" i], [data-widget="split"] > div, tr, article, li') || link.parentElement?.parentElement;
                            if (!row) continue;
                            const btns = Array.from(row.querySelectorAll('button, [role="button"]'));
                            for (const b of btns) {
                                const t = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '')).toLowerCase();
                                if (t.includes('удал') || t.includes('delete') || t.includes('trash')) {
                                    b.click();
                                    return true;
                                }
                            }
                        }
                        return false;
                    }""",
                    {"sku": str(sku)},
                )
            )
        if removed:
            await asyncio.sleep(0.5)
            with suppress(Exception):
                await page.evaluate(
                    """() => {
                        const btns = Array.from(document.querySelectorAll('[role="dialog"] button, [aria-modal="true"] button'));
                        for (const b of btns) {
                            const t = (b.innerText || '').trim().toLowerCase();
                            if (t === 'удалить' || t.includes('удалить')) {
                                b.click();
                                return true;
                            }
                        }
                        return false;
                    }"""
                )
        return removed

    @staticmethod
    async def _click_go_to_checkout(page) -> bool:
        for sel in (
            'button:has-text("Перейти к оформлению")',
            '[data-widget="total"] button',
        ):
            with suppress(Exception):
                el = await page.query_selector(sel)
                if el:
                    await el.click(timeout=2500)
                    return True
        with suppress(Exception):
            return bool(
                await page.evaluate(
                    """() => {
                        const btns = Array.from(document.querySelectorAll('button'));
                        for (const b of btns) {
                            const t = (b.innerText || '').trim().toLowerCase();
                            if (!b.disabled && t.includes('перейти к оформлению')) {
                                b.click();
                                return true;
                            }
                        }
                        return false;
                    }"""
                )
            )
        return False

    @staticmethod
    async def _extract_checkout_summary(page) -> dict:
        with suppress(Exception):
            res = await page.evaluate(
                """() => {
                    const totalEl = document.querySelector('[data-widget="total"], [data-widget="totalV2"]');
                    const totalWidgetTxt = totalEl ? (totalEl.innerText || '') : '';
                    const bodyTxt = document.body ? document.body.innerText : '';
                    const searchTxt = totalWidgetTxt || bodyTxt;

                    let totalText = '';
                    const totalMatch = searchTxt.match(/(?:итого|к\\s+оплате|всего)\\s*[:\\-]?\\s*(\\d[\\d\\s\\u00a0]*(?:[.,]\\d{1,2})?\\s*(?:BYN|бел\\.?\\s*руб\\.?|р\\.|₽|RUB))/i);
                    if (totalMatch) {
                        totalText = totalMatch[1];
                    }

                    let deliveryText = '';
                    let hasPaidDelivery = false;
                    const delivMatch = searchTxt.match(/доставк[аи]\\s*[:\\-]?\\s*([^\\n]{1,60})/i);
                    if (delivMatch) {
                        deliveryText = delivMatch[1].trim();
                        const dLow = deliveryText.toLowerCase();
                        if (!dLow.includes('бесплатн') && !/^0(?:[.,]0+)?\\s*(?:byn|р|₽)/i.test(dLow)) {
                            const priceM = deliveryText.match(/(\\d[\\d\\s\\u00a0]*(?:[.,]\\d{1,2})?)\\s*(?:BYN|бел\\.?\\s*руб\\.?|р\\.|₽|RUB)/i);
                            if (priceM && parseFloat(priceM[1].replace(',', '.').replace(/\\s+/g, '')) > 0) {
                                hasPaidDelivery = true;
                            }
                        }
                    }

                    return { totalText, deliveryText, hasPaidDelivery };
                }"""
            )
            if isinstance(res, dict):
                return res
        return {"totalText": "", "deliveryText": "", "hasPaidDelivery": False}

    @staticmethod
    async def _click_place_order(page) -> bool:
        for sel in (
            'button:has-text("Оплатить онлайн")',
            'button:has-text("Оформить заказ")',
            'button:has-text("Оплатить")',
        ):
            with suppress(Exception):
                el = await page.query_selector(sel)
                if el:
                    await el.click(timeout=2500)
                    return True
        with suppress(Exception):
            return bool(
                await page.evaluate(
                    """() => {
                        const btns = Array.from(document.querySelectorAll('button'));
                        for (const b of btns) {
                            const t = (b.innerText || '').trim().toLowerCase();
                            if (!b.disabled && (t.includes('оплатить онлайн') || t.includes('оформить заказ'))) {
                                b.click();
                                return true;
                            }
                        }
                        return false;
                    }"""
                )
            )
        return False

    async def check_auth(self) -> AuthStatus:
        async with self.browser_client.lock:
            page = await self.browser_client.open_page()
            if page is None:
                return AuthStatus(authenticated=False, reason="buyer-browser недоступен по CDP")
            try:
                await page.goto("https://ozon.by/my/main", wait_until="domcontentloaded", timeout=15_000)
                await asyncio.sleep(0.8)
                url_lower, body_text = await self._read_url_and_text(page)
                attn = self._detect_attention_reason(url_lower, body_text)
                if attn:
                    shot = await self.browser_client.screenshot_png(page)
                    return AuthStatus(authenticated=False, reason=attn, screenshot_png=shot)
                if any(m in body_text for m in _AUTH_OK_MARKERS) or ("/my/" in url_lower and "login" not in url_lower):
                    return AuthStatus(authenticated=True, reason="Сессия Ozon активна")
                shot = await self.browser_client.screenshot_png(page)
                return AuthStatus(
                    authenticated=False,
                    reason="Не удалось подтвердить авторизацию Ozon",
                    screenshot_png=shot,
                )
            except Exception as exc:
                return AuthStatus(authenticated=False, reason=f"Ошибка проверки сессии: {exc}")
            finally:
                await self.browser_client.close_page(page)

    async def add_to_cart(
        self,
        sku: str,
        canonical_url: str,
        max_price_byn: float = 0.0,
    ) -> CartResult:
        async with self.browser_client.lock:
            page = await self.browser_client.open_page()
            if page is None:
                return CartResult(ok=False, status="browser_unavailable", reason="buyer-browser недоступен по CDP")
            try:
                target_url = canonical_url or f"https://ozon.by/product/{sku}/"
                await page.goto(target_url, wait_until="domcontentloaded", timeout=15_000)
                await asyncio.sleep(0.8)

                url_lower, body_text = await self._read_url_and_text(page)
                attn = self._detect_attention_reason(url_lower, body_text)
                if attn:
                    shot = await self.browser_client.screenshot_png(page)
                    return CartResult(
                        ok=False,
                        status="paused_attention_needed",
                        needs_attention=True,
                        reason=attn,
                        screenshot_png=shot,
                    )

                global_reason = self._detect_global_reason(body_text)
                if global_reason:
                    return CartResult(
                        ok=False,
                        status="rejected_global",
                        is_global=True,
                        reason=global_reason,
                    )

                if await self._check_variant_required(page, body_text):
                    return CartResult(
                        ok=False,
                        status="requires_variant",
                        requires_variant=True,
                        reason="Требуется выбор размера/варианта",
                    )

                if any(m in body_text for m in _OOS_MARKERS) and "в корзину" not in body_text:
                    return CartResult(
                        ok=False,
                        status="out_of_stock",
                        reason="Товар отсутствует в наличии на странице",
                    )

                clicked = await self._click_add_to_cart(page)
                if not clicked:
                    shot = await self.browser_client.screenshot_png(page)
                    return CartResult(
                        ok=False,
                        status="add_to_cart_failed",
                        reason="Не найдена активная кнопка «В корзину»",
                        screenshot_png=shot,
                    )

                await asyncio.sleep(0.8)
                await page.goto("https://ozon.by/cart", wait_until="domcontentloaded", timeout=15_000)
                await asyncio.sleep(0.8)

                cart_url, cart_text = await self._read_url_and_text(page)
                attn_cart = self._detect_attention_reason(cart_url, cart_text)
                if attn_cart:
                    shot = await self.browser_client.screenshot_png(page)
                    return CartResult(
                        ok=False,
                        status="paused_attention_needed",
                        needs_attention=True,
                        reason=attn_cart,
                        screenshot_png=shot,
                    )

                cart_state = await self._isolate_cart_item(page, sku)
                if not cart_state.get("found"):
                    shot = await self.browser_client.screenshot_png(page)
                    return CartResult(
                        ok=False,
                        status="not_in_cart",
                        reason="Товар не появился в корзине после добавления",
                        screenshot_png=shot,
                    )

                actual_price_byn = None
                price_txt = str(cart_state.get("priceText") or "")
                if price_txt:
                    val, curr = parse_price_value_and_currency(price_txt, default_currency="BYN")
                    actual_price_byn = convert_to_byn(val, curr, 0.0345)

                if max_price_byn > 0 and actual_price_byn is not None and actual_price_byn > max_price_byn + 1e-6:
                    await self._remove_sku_from_cart_page(page, sku)
                    return CartResult(
                        ok=False,
                        status="price_too_high",
                        actual_price_byn=actual_price_byn,
                        reason=f"Цена в корзине {actual_price_byn:.2f} BYN выше лимита {max_price_byn:.2f} BYN",
                    )

                shot = await self.browser_client.screenshot_png(page)
                return CartResult(
                    ok=True,
                    status="in_cart",
                    actual_price_byn=actual_price_byn,
                    screenshot_png=shot,
                )
            except Exception as exc:
                shot = await self.browser_client.screenshot_png(page)
                return CartResult(
                    ok=False,
                    status="error",
                    reason=f"Ошибка добавления в корзину: {exc}",
                    screenshot_png=shot,
                )
            finally:
                await self.browser_client.close_page(page)

    async def remove_from_cart(self, sku: str) -> bool:
        async with self.browser_client.lock:
            page = await self.browser_client.open_page()
            if page is None:
                return False
            try:
                await page.goto("https://ozon.by/cart", wait_until="domcontentloaded", timeout=15_000)
                await asyncio.sleep(0.6)
                return await self._remove_sku_from_cart_page(page, sku)
            except Exception:
                return False
            finally:
                await self.browser_client.close_page(page)

    async def checkout(
        self,
        sku: str,
        matched_price_byn: float,
        max_price_byn: float = 0.0,
        max_drift_percent: float = 5.0,
        *,
        dry_run: bool = True,
    ) -> CheckoutResult:
        async with self.browser_client.lock:
            page = await self.browser_client.open_page()
            if page is None:
                return CheckoutResult(
                    ok=False,
                    status="browser_unavailable",
                    reason="buyer-browser недоступен по CDP",
                    dry_run=dry_run,
                )
            try:
                await page.goto("https://ozon.by/cart", wait_until="domcontentloaded", timeout=15_000)
                await asyncio.sleep(0.6)

                cart_state = await self._isolate_cart_item(page, sku)
                if not cart_state.get("found"):
                    shot = await self.browser_client.screenshot_png(page)
                    return CheckoutResult(
                        ok=False,
                        status="not_in_cart",
                        reason="Товар отсутствует в корзине перед оформлением",
                        screenshot_png=shot,
                        dry_run=dry_run,
                    )

                if not await self._click_go_to_checkout(page):
                    shot = await self.browser_client.screenshot_png(page)
                    return CheckoutResult(
                        ok=False,
                        status="checkout_button_missing",
                        reason="Не удалось нажать «Перейти к оформлению»",
                        screenshot_png=shot,
                        dry_run=dry_run,
                    )

                await asyncio.sleep(1.2)
                co_url, co_text = await self._read_url_and_text(page)
                attn = self._detect_attention_reason(co_url, co_text)
                if attn:
                    shot = await self.browser_client.screenshot_png(page)
                    return CheckoutResult(
                        ok=False,
                        status="paused_attention_needed",
                        needs_attention=True,
                        reason=attn,
                        screenshot_png=shot,
                        dry_run=dry_run,
                    )

                global_reason = self._detect_global_reason(co_text)
                if global_reason:
                    return CheckoutResult(
                        ok=False,
                        status="rejected_global",
                        is_global=True,
                        reason=global_reason,
                        dry_run=dry_run,
                    )

                summary = await self._extract_checkout_summary(page)
                if summary.get("hasPaidDelivery"):
                    shot = await self.browser_client.screenshot_png(page)
                    return CheckoutResult(
                        ok=False,
                        status="paid_delivery",
                        reason=f"Обнаружена платная доставка: {summary.get('deliveryText', '')}",
                        screenshot_png=shot,
                        dry_run=dry_run,
                    )

                total_text = str(summary.get("totalText") or "")
                if not total_text:
                    m_tot = re.search(
                        r"(?:итого|к\s+оплате|всего)\s*[:\-]?\s*(\d[\d\s\u00a0]*(?:[.,]\d{1,2})?\s*(?:BYN|бел\.?\s*руб\.?|р\.|₽|RUB))",
                        co_text,
                        re.IGNORECASE,
                    )
                    if m_tot:
                        total_text = m_tot.group(1)

                val, curr = parse_price_value_and_currency(total_text, default_currency="BYN")
                total_price_byn = convert_to_byn(val, curr, 0.0345)
                shot = await self.browser_client.screenshot_png(page)

                if total_price_byn is None:
                    return CheckoutResult(
                        ok=False,
                        status="price_unreadable",
                        reason="Не удалось определить итоговую сумму на странице чекаута",
                        screenshot_png=shot,
                        dry_run=dry_run,
                    )

                if matched_price_byn > 0:
                    max_allowed = matched_price_byn * (1.0 + max(0.0, max_drift_percent) / 100.0)
                    if total_price_byn > max_allowed + 1e-6:
                        return CheckoutResult(
                            ok=False,
                            status="price_drift",
                            total_price_byn=total_price_byn,
                            reason=(
                                f"Итоговая сумма {total_price_byn:.2f} BYN превышает цену парсера "
                                f"{matched_price_byn:.2f} BYN более чем на {max_drift_percent:g}%"
                            ),
                            screenshot_png=shot,
                            dry_run=dry_run,
                        )

                if max_price_byn > 0 and total_price_byn > max_price_byn + 1e-6:
                    return CheckoutResult(
                        ok=False,
                        status="price_too_high",
                        total_price_byn=total_price_byn,
                        reason=f"Итоговая сумма {total_price_byn:.2f} BYN выше лимита правила {max_price_byn:.2f} BYN",
                        screenshot_png=shot,
                        dry_run=dry_run,
                    )

                if dry_run:
                    return CheckoutResult(
                        ok=True,
                        status="dry_run_ready",
                        total_price_byn=total_price_byn,
                        screenshot_png=shot,
                        dry_run=True,
                        reason="Тестовый чекаут пройден (оплата не нажималась)",
                    )

                if not await self._click_place_order(page):
                    return CheckoutResult(
                        ok=False,
                        status="place_order_failed",
                        total_price_byn=total_price_byn,
                        screenshot_png=shot,
                        dry_run=False,
                        reason="Не найдена кнопка оплаты/оформления заказа",
                    )

                await asyncio.sleep(1.5)
                post_url, post_text = await self._read_url_and_text(page)
                post_shot = await self.browser_client.screenshot_png(page) or shot
                post_attn = self._detect_attention_reason(post_url, post_text)
                if post_attn:
                    return CheckoutResult(
                        ok=False,
                        status="paused_attention_needed",
                        total_price_byn=total_price_byn,
                        needs_attention=True,
                        screenshot_png=post_shot,
                        dry_run=False,
                        reason=post_attn,
                    )

                if any(m in post_text for m in _ORDER_SUCCESS_MARKERS) or "/order" in post_url or "/my/orderlist" in post_url:
                    return CheckoutResult(
                        ok=True,
                        status="completed",
                        total_price_byn=total_price_byn,
                        screenshot_png=post_shot,
                        dry_run=False,
                        reason="Заказ успешно оформлен",
                    )

                return CheckoutResult(
                    ok=False,
                    status="paused_attention_needed",
                    total_price_byn=total_price_byn,
                    needs_attention=True,
                    screenshot_png=post_shot,
                    dry_run=False,
                    reason="После нажатия оплаты требуется ручная проверка в buyer-browser",
                )
            except Exception as exc:
                shot = await self.browser_client.screenshot_png(page)
                return CheckoutResult(
                    ok=False,
                    status="error",
                    reason=f"Ошибка на чекауте Ozon: {exc}",
                    screenshot_png=shot,
                    dry_run=dry_run,
                )
            finally:
                await self.browser_client.close_page(page)
