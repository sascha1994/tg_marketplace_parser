from dataclasses import dataclass

AUTOBUY_MODES = (
    "notify_only",
    "cart_and_confirm",
    "auto_order_dry_run",
    "auto_order",
)

AUTOBUY_PLATFORMS = ("any", "Ozon", "Wildberries")

MODE_LABELS = {
    "notify_only": "🔔 Только уведомление",
    "cart_and_confirm": "🛒 Корзина + подтверждение",
    "auto_order_dry_run": "🧪 Автозаказ (тест)",
    "auto_order": "⚡ Автозаказ",
}

ORDER_STATUS_LABELS = {
    "notified": "🔔 Уведомление отправлено",
    "awaiting_confirm": "⏳ Ждёт подтверждения",
    "confirmed": "✅ Подтверждён",
    "completed": "🎉 Оформлен",
    "dry_run_ok": "🧪 Тест пройден",
    "cancelled": "🗑 Отменён",
    "expired": "⌛ Истёк таймаут",
    "blocked": "⛔ Заблокирован",
    "failed": "❌ Отклонён",
    "paused_attention_needed": "🛑 Требуется внимание",
}


@dataclass(frozen=True)
class AutobuyRule:
    rule_id: int
    name: str
    enabled: bool = True
    platform: str = "any"
    topic: str = "any"
    min_discount_percent: float = 0.0
    max_price_byn: float = 0.0
    min_rating: float = 0.0
    min_reviews: int = 0
    include_keywords: tuple[str, ...] = ()
    exclude_keywords: tuple[str, ...] = ()
    mode: str = "cart_and_confirm"
    max_items_per_day: int = 3
    created_at: int = 0


@dataclass(frozen=True)
class AutobuyOrder:
    order_id: int
    rule_id: int | None
    sku_key: str
    platform: str
    sku: str
    title: str
    canonical_url: str
    topic: str
    matched_price_byn: float
    avg_month_price_byn: float | None
    discount_percent: float | None
    reserved_byn: float
    mode: str
    status: str
    note: str = ""
    created_at: int = 0
    updated_at: int = 0


@dataclass(frozen=True)
class AutobuyMatch:
    rule: AutobuyRule
    topic: str
    discount_percent: float | None
