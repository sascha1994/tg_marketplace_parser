from contextlib import suppress
import io
from telethon import Button
from telethon.errors import MessageNotModifiedError
from .matcher import ALL_TOPICS, parse_keyword_filter_input
from .models import AUTOBUY_MODES, MODE_LABELS, ORDER_STATUS_LABELS, AutobuyMatch, AutobuyOrder


def get_autobuy_menu_text(app) -> str:
    manager = app.autobuy
    feature_on = manager.is_feature_enabled()
    runtime_on = manager.is_runtime_enabled()
    paused = manager.is_paused()
    budget = manager.get_daily_budget_byn()
    spent = manager.storage.get_daily_spent_and_reserved(manager.get_day_start_ts())
    remaining = max(0.0, budget - spent)
    rules = manager.storage.list_rules()
    active_rules = sum(1 for r in rules if r.enabled)

    if not feature_on:
        status_label = "🔴 отключён в .env (AUTOBUY_ENABLED=false)"
    elif paused:
        status_label = "🛑 аварийная пауза"
    elif runtime_on:
        status_label = "🟢 активен"
    else:
        status_label = "⏸ выключен"

    return (
        "🛒 Автопокупка товаров:\n\n"
        f"• Статус: {status_label}\n"
        f"• Дневной бюджет: {spent:.2f} / {budget:.2f} BYN (осталось {remaining:.2f} BYN)\n"
        f"• Правил: {active_rules} активных из {len(rules)}\n"
        f"• Cooldown на SKU: {getattr(app.settings, 'autobuy_sku_cooldown_days', 30)} дн."
    )


def get_autobuy_menu_keyboard(app):
    manager = app.autobuy
    runtime_on = manager.is_runtime_enabled()
    paused = manager.is_paused()
    return [
        [
            Button.inline("⏸ Выключить" if runtime_on else "▶️ Включить", b"ab_toggle_active"),
            Button.inline("▶️ Снять паузу" if paused else "🛑 Аварийная пауза", b"ab_emergency_pause"),
        ],
        [
            Button.inline("📋 Правила", b"ab_rules"),
            Button.inline("➕ Добавить правило", b"ab_add_start"),
        ],
        [
            Button.inline("💰 Дневной бюджет", b"ab_edit_budget"),
            Button.inline("🧾 История", b"ab_orders"),
        ],
        [Button.inline("🔐 Проверить сессию Ozon", b"ab_check_auth")],
        [Button.inline("↩️ Назад в панель", b"refresh")],
    ]


def get_autobuy_rules_text(app) -> str:
    rules = app.autobuy.storage.list_rules()
    if not rules:
        return "📋 Правил автопокупки пока нет.\nНажмите «➕ Добавить правило», чтобы создать первое."

    lines = ["📋 Правила автопокупки:"]
    for r in rules:
        state_icon = "✅" if r.enabled else "⏸"
        plat = "Любая" if r.platform == "any" else r.platform
        topic_str = "Любой раздел" if r.topic == "any" else r.topic
        conds = []
        if r.min_discount_percent > 0:
            conds.append(f"скидка ≥{r.min_discount_percent:g}%")
        if r.max_price_byn > 0:
            conds.append(f"до {r.max_price_byn:g} BYN")
        if r.min_rating > 0:
            conds.append(f"★≥{r.min_rating:g}")
        if r.min_reviews > 0:
            conds.append(f"отз.≥{r.min_reviews}")
        if r.include_keywords:
            conds.append(f"+{', '.join(r.include_keywords)}")
        if r.exclude_keywords:
            conds.append(f"-{', '.join(r.exclude_keywords)}")
        cond_text = ", ".join(conds) if conds else "без ограничений"
        mode_text = MODE_LABELS.get(r.mode, r.mode)
        lines.append(
            f"{state_icon} #{r.rule_id} {r.name}\n"
            f"   {plat} · {topic_str} · {cond_text}\n"
            f"   Режим: {mode_text} (лимит {r.max_items_per_day}/день)"
        )
    return "\n".join(lines)


def get_autobuy_rules_keyboard(app):
    rules = app.autobuy.storage.list_rules()
    rows = []
    for r in rules[:10]:
        icon = "✅" if r.enabled else "⏸"
        short_name = r.name[:16] + "…" if len(r.name) > 16 else r.name
        rows.append(
            [
                Button.inline(f"{icon} #{r.rule_id} {short_name}", f"ab_rule_toggle:{r.rule_id}".encode()),
                Button.inline("🔄 Режим", f"ab_rule_mode:{r.rule_id}".encode()),
                Button.inline("🗑", f"ab_rule_del:{r.rule_id}".encode()),
            ]
        )
    rows.append([Button.inline("➕ Добавить правило", b"ab_add_start")])
    rows.append([Button.inline("↩️ К автопокупке", b"ab_menu")])
    return rows


def get_autobuy_orders_text(app) -> str:
    orders = app.autobuy.storage.list_recent_orders(limit=10)
    if not orders:
        return "🧾 История срабатываний автопокупки пока пуста."
    lines = ["🧾 Последние срабатывания автопокупки:"]
    for o in orders:
        status_txt = ORDER_STATUS_LABELS.get(o.status, o.status)
        disc_txt = f" (-{o.discount_percent:.0f}%)" if o.discount_percent is not None else ""
        lines.append(
            f"• #{o.order_id} [{o.platform}] {o.matched_price_byn:.2f} BYN{disc_txt} — {status_txt}\n"
            f"  {o.title[:60]}"
        )
    return "\n".join(lines)


def _wizard_platform_keyboard():
    return [
        [
            Button.inline("Ozon", b"ab_wiz_plat:Ozon"),
            Button.inline("Wildberries", b"ab_wiz_plat:Wildberries"),
            Button.inline("Любая", b"ab_wiz_plat:any"),
        ],
        [Button.inline("❌ Отмена", b"ab_menu")],
    ]


def _wizard_topic_keyboard():
    rows = [[Button.inline("🌐 Любой раздел", b"ab_wiz_topic:any")]]
    buf = []
    for idx, topic_name in enumerate(ALL_TOPICS):
        buf.append(Button.inline(topic_name, f"ab_wiz_topic:{idx}".encode()))
        if len(buf) == 2:
            rows.append(buf)
            buf = []
    if buf:
        rows.append(buf)
    rows.append([Button.inline("❌ Отмена", b"ab_menu")])
    return rows


def _wizard_mode_keyboard():
    return [
        [Button.inline(MODE_LABELS["cart_and_confirm"], b"ab_wiz_mode:cart_and_confirm")],
        [Button.inline(MODE_LABELS["notify_only"], b"ab_wiz_mode:notify_only")],
        [Button.inline(MODE_LABELS["auto_order_dry_run"], b"ab_wiz_mode:auto_order_dry_run")],
        [Button.inline(MODE_LABELS["auto_order"], b"ab_wiz_mode:auto_order")],
        [Button.inline("❌ Отмена", b"ab_menu")],
    ]


async def send_order_notification(
    manager,
    order: AutobuyOrder,
    match: AutobuyMatch | None,
    *,
    screenshot_png: bytes | None = None,
) -> None:
    bot_client = getattr(manager.app, "bot_client", None)
    if bot_client is None:
        return

    avg_line = ""
    if order.avg_month_price_byn is not None and order.discount_percent is not None:
        avg_line = f" (ср. {order.avg_month_price_byn:.2f} BYN, −{order.discount_percent:.1f}%)"

    topic_line = f"• Раздел: {order.topic}\n" if order.topic else ""
    mode_label = MODE_LABELS.get(order.mode, order.mode)
    status_label = ORDER_STATUS_LABELS.get(order.status, order.status)
    rule_label = (
        f"#{match.rule.rule_id} ({match.rule.name})"
        if match is not None
        else f"#{order.rule_id or '-'}"
    )

    text = (
        f"🛒 **Сработало правило автопокупки {rule_label}**\n\n"
        f"• Товар: {order.title}\n"
        f"• Площадка: {order.platform} · Арт. `{order.sku}`\n"
        f"{topic_line}"
        f"• Цена: **{order.matched_price_byn:.2f} BYN**{avg_line}\n"
        f"• Режим: {mode_label}\n"
        f"• Статус: {status_label}\n"
        f"• {order.note}\n\n"
        f"🔗 {order.canonical_url}"
    )

    buttons = None
    if order.status == "awaiting_confirm":
        buttons = [
            [
                Button.inline("✅ Оформить заказ", f"ab_ord_ok:{order.order_id}".encode()),
                Button.inline("🗑 Убрать из корзины", f"ab_ord_cancel:{order.order_id}".encode()),
            ],
            [Button.inline("⛔ Заблокировать SKU", f"ab_ord_block:{order.order_id}".encode())],
        ]

    if screenshot_png and hasattr(bot_client, "send_file"):
        buf = io.BytesIO(screenshot_png)
        buf.name = "autobuy.png"
        await bot_client.send_file(
            manager.notify_chat_id(),
            buf,
            caption=text,
            buttons=buttons,
        )
        return

    await bot_client.send_message(
        manager.notify_chat_id(),
        text,
        buttons=buttons,
        link_preview=False,
    )


async def send_attention_alert(
    manager,
    text: str,
    *,
    screenshot_png: bytes | None = None,
) -> None:
    bot_client = getattr(manager.app, "bot_client", None)
    if bot_client is None:
        return

    vnc_url = str(getattr(manager.app.settings, "autobuy_browser_vnc_url", "") or "").strip()
    full_text = f"{text}\n\n🖥 Открыть buyer-browser (VNC): {vnc_url}" if vnc_url else text

    if screenshot_png and hasattr(bot_client, "send_file"):
        buf = io.BytesIO(screenshot_png)
        buf.name = "attention.png"
        await bot_client.send_file(manager.notify_chat_id(), buf, caption=full_text)
        return

    await bot_client.send_message(manager.notify_chat_id(), full_text, link_preview=False)


async def handle_autobuy_text_input(app, event, value: str) -> bool:
    if getattr(app, "_awaiting_autobuy_budget", False):
        try:
            amount = float(value.replace(",", "."))
            if not (0 <= amount <= 100000):
                raise ValueError
        except ValueError:
            await event.respond("Введите сумму дневного бюджета в BYN от 0 до 100000 (например, 100).")
            return True
        app.autobuy.set_daily_budget_byn(amount)
        app._reset_admin_input_modes()
        await event.respond(get_autobuy_menu_text(app), buttons=get_autobuy_menu_keyboard(app))
        return True

    wizard = getattr(app, "_autobuy_wizard", None)
    if not isinstance(wizard, dict):
        return False

    step = wizard.get("step")
    if step == "discount":
        try:
            disc = float(value.replace(",", "."))
            if not (0 <= disc <= 95):
                raise ValueError
        except ValueError:
            await event.respond("Введите минимальную скидку в % от 0 до 95 (например, 50).")
            return True
        wizard["min_discount_percent"] = disc
        wizard["step"] = "max_price"
        await event.respond(
            "Шаг 4/6. Введите максимальную цену в BYN (например, `40`, или `0` без ограничения):",
            buttons=[[Button.inline("❌ Отмена", b"ab_menu")]],
        )
        return True

    if step == "max_price":
        try:
            max_price = float(value.replace(",", "."))
            if not (0 <= max_price <= 100000):
                raise ValueError
        except ValueError:
            await event.respond("Введите максимальную цену в BYN от 0 до 100000 (например, 40).")
            return True
        wizard["max_price_byn"] = max_price
        wizard["step"] = "quality"
        await event.respond(
            "Шаг 5/6. Введите минимальный рейтинг и число отзывов через пробел "
            "(например, `4.6 50`, или `0` чтобы пропустить):",
            buttons=[[Button.inline("❌ Отмена", b"ab_menu")]],
        )
        return True

    if step == "quality":
        parts = value.split()
        try:
            if not parts:
                raise ValueError
            if len(parts) == 1 and parts[0] in {"0", "0.0", "-"}:
                min_rating, min_reviews = 0.0, 0
            elif len(parts) == 1:
                min_rating = float(parts[0].replace(",", "."))
                min_reviews = 0
            else:
                min_rating = float(parts[0].replace(",", "."))
                min_reviews = int(parts[1])
            if not (0 <= min_rating <= 5) or min_reviews < 0:
                raise ValueError
        except ValueError:
            await event.respond("Неверный формат. Пример: `4.6 50` или `0`.")
            return True
        wizard["min_rating"] = min_rating
        wizard["min_reviews"] = min_reviews
        wizard["step"] = "keywords"
        await event.respond(
            "Шаг 6/6. Введите ключевые слова через запятую "
            "(поддерживается `+плюс -минус`, например `+кофе -капсулы`, или `-` чтобы пропустить):",
            buttons=[[Button.inline("❌ Отмена", b"ab_menu")]],
        )
        return True

    if step == "keywords":
        inc_kw, exc_kw = parse_keyword_filter_input(value)
        wizard["include_keywords"] = inc_kw
        wizard["exclude_keywords"] = exc_kw
        wizard["step"] = "mode"
        await event.respond(
            "Выберите режим срабатывания для нового правила:",
            buttons=_wizard_mode_keyboard(),
        )
        return True

    return False


async def handle_autobuy_callback(app, event) -> bool:
    data: bytes = event.data
    if not data.startswith(b"ab_"):
        return False

    manager = app.autobuy

    if data == b"ab_menu":
        app._reset_admin_input_modes()
        with suppress(MessageNotModifiedError):
            await event.edit(get_autobuy_menu_text(app), buttons=get_autobuy_menu_keyboard(app))
        await event.answer()
        return True

    if data == b"ab_toggle_active":
        new_val = "false" if manager.is_runtime_enabled() else "true"
        app.db.set_setting("autobuy_runtime_enabled", new_val)
        with suppress(MessageNotModifiedError):
            await event.edit(get_autobuy_menu_text(app), buttons=get_autobuy_menu_keyboard(app))
        await event.answer("Включено" if new_val == "true" else "Выключено")
        return True

    if data == b"ab_emergency_pause":
        new_val = "false" if manager.is_paused() else "true"
        app.db.set_setting("autobuy_paused", new_val)
        with suppress(MessageNotModifiedError):
            await event.edit(get_autobuy_menu_text(app), buttons=get_autobuy_menu_keyboard(app))
        await event.answer("Аварийная пауза активирована" if new_val == "true" else "Пауза снята")
        return True

    if data == b"ab_rules":
        app._reset_admin_input_modes()
        with suppress(MessageNotModifiedError):
            await event.edit(get_autobuy_rules_text(app), buttons=get_autobuy_rules_keyboard(app))
        await event.answer()
        return True

    if data == b"ab_orders":
        app._reset_admin_input_modes()
        await event.edit(
            get_autobuy_orders_text(app),
            buttons=[[Button.inline("↩️ К автопокупке", b"ab_menu")]],
        )
        await event.answer()
        return True

    if data == b"ab_check_auth":
        auth = await manager.check_platform_auth("Ozon")
        icon = "🟢" if auth.authenticated else "🔴"
        await event.answer(f"{icon} {auth.reason}", alert=True)
        if not auth.authenticated and auth.screenshot_png:
            with suppress(Exception):
                await send_attention_alert(
                    manager,
                    f"🔐 Проверка сессии Ozon: {auth.reason}",
                    screenshot_png=auth.screenshot_png,
                )
        return True

    if data == b"ab_edit_budget":
        app._reset_admin_input_modes()
        app._awaiting_autobuy_budget = True
        await event.respond(
            f"Текущий дневной бюджет: {manager.get_daily_budget_byn():.2f} BYN.\n"
            "Отправьте новый дневной бюджет в BYN (например, `100`):",
            buttons=[[Button.inline("❌ Отмена", b"ab_menu")]],
        )
        await event.answer()
        return True

    if data == b"ab_add_start":
        app._reset_admin_input_modes()
        app._autobuy_wizard = {"step": "platform"}
        await event.edit(
            "➕ Новое правило автопокупки.\n\nШаг 1/6. Выберите площадку:",
            buttons=_wizard_platform_keyboard(),
        )
        await event.answer()
        return True

    if data.startswith(b"ab_wiz_plat:"):
        plat = data.split(b":", 1)[1].decode("utf-8", errors="ignore")
        wizard = getattr(app, "_autobuy_wizard", None)
        if not isinstance(wizard, dict):
            wizard = {}
            app._autobuy_wizard = wizard
        wizard["platform"] = plat
        wizard["step"] = "topic"
        await event.edit(
            f"Площадка: {plat if plat != 'any' else 'Любая'}\n\nШаг 2/6. Выберите раздел товаров:",
            buttons=_wizard_topic_keyboard(),
        )
        await event.answer()
        return True

    if data.startswith(b"ab_wiz_topic:"):
        raw_idx = data.split(b":", 1)[1].decode("utf-8", errors="ignore")
        topic = "any"
        if raw_idx != "any":
            with suppress(ValueError, IndexError):
                topic = ALL_TOPICS[int(raw_idx)]
        wizard = getattr(app, "_autobuy_wizard", None)
        if not isinstance(wizard, dict):
            wizard = {"platform": "any"}
            app._autobuy_wizard = wizard
        wizard["topic"] = topic
        wizard["step"] = "discount"
        await event.respond(
            f"Раздел: {topic if topic != 'any' else 'Любой раздел'}\n\n"
            "Шаг 3/6. Введите минимальную скидку в % от средней цены за месяц "
            "(например, `50`, или `0` если без фильтра по скидке):",
            buttons=[[Button.inline("❌ Отмена", b"ab_menu")]],
        )
        await event.answer()
        return True

    if data.startswith(b"ab_wiz_mode:"):
        mode = data.split(b":", 1)[1].decode("utf-8", errors="ignore")
        if mode not in AUTOBUY_MODES:
            mode = "cart_and_confirm"
        wizard = getattr(app, "_autobuy_wizard", None)
        if not isinstance(wizard, dict):
            await event.answer("Мастер создания правила устарел, начните заново", alert=True)
            return True

        plat = str(wizard.get("platform") or "any")
        topic = str(wizard.get("topic") or "any")
        plat_label = "Все" if plat == "any" else plat
        topic_label = "Все разделы" if topic == "any" else topic
        rule = manager.storage.create_rule(
            name=f"{plat_label} · {topic_label}",
            platform=plat,
            topic=topic,
            min_discount_percent=float(wizard.get("min_discount_percent") or 0.0),
            max_price_byn=float(wizard.get("max_price_byn") or 0.0),
            min_rating=float(wizard.get("min_rating") or 0.0),
            min_reviews=int(wizard.get("min_reviews") or 0),
            include_keywords=wizard.get("include_keywords") or (),
            exclude_keywords=wizard.get("exclude_keywords") or (),
            mode=mode,
        )
        app._reset_admin_input_modes()
        await event.edit(
            f"✅ Правило #{rule.rule_id} создано!\n\n{get_autobuy_rules_text(app)}",
            buttons=get_autobuy_rules_keyboard(app),
        )
        await event.answer("Правило сохранено")
        return True

    if data.startswith(b"ab_rule_toggle:"):
        rule_id = int(data.split(b":", 1)[1])
        updated = manager.storage.toggle_rule(rule_id)
        with suppress(MessageNotModifiedError):
            await event.edit(get_autobuy_rules_text(app), buttons=get_autobuy_rules_keyboard(app))
        await event.answer("Включено" if (updated and updated.enabled) else "Выключено")
        return True

    if data.startswith(b"ab_rule_mode:"):
        rule_id = int(data.split(b":", 1)[1])
        updated = manager.storage.cycle_rule_mode(rule_id)
        with suppress(MessageNotModifiedError):
            await event.edit(get_autobuy_rules_text(app), buttons=get_autobuy_rules_keyboard(app))
        await event.answer(MODE_LABELS.get(updated.mode, updated.mode) if updated else "Не найдено")
        return True

    if data.startswith(b"ab_rule_del:"):
        rule_id = int(data.split(b":", 1)[1])
        manager.storage.delete_rule(rule_id)
        with suppress(MessageNotModifiedError):
            await event.edit(get_autobuy_rules_text(app), buttons=get_autobuy_rules_keyboard(app))
        await event.answer("Правило удалено")
        return True

    if data.startswith(b"ab_ord_ok:"):
        order_id = int(data.split(b":", 1)[1])
        ok, msg = await manager.confirm_order(order_id)
        await event.answer(msg, alert=not ok)
        if ok:
            with suppress(MessageNotModifiedError):
                await event.edit(f"✅ Заказ #{order_id}: {msg}", buttons=None)
        return True

    if data.startswith(b"ab_ord_cancel:"):
        order_id = int(data.split(b":", 1)[1])
        ok, msg = await manager.cancel_order(order_id)
        await event.answer(msg, alert=not ok)
        if ok:
            with suppress(MessageNotModifiedError):
                await event.edit(f"🗑 Заказ #{order_id} отменён, бюджет освобождён.", buttons=None)
        return True

    if data.startswith(b"ab_ord_block:"):
        order_id = int(data.split(b":", 1)[1])
        ok, msg = await manager.block_order_sku(order_id)
        await event.answer(msg, alert=not ok)
        if ok:
            with suppress(MessageNotModifiedError):
                await event.edit(f"⛔ {msg}", buttons=None)
        return True

    return False
