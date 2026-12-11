import re
from typing import Iterable
from .. import topics
from ..models import ProductInfo
from .models import AutobuyMatch, AutobuyRule

ALL_TOPICS: tuple[str, ...] = (
    topics.CHILD_CLOTHING_TOPIC,
    topics.ADULT_CLOTHING_TOPIC,
    topics.CHILD_GOODS_TOPIC,
    topics.HOME_TOPIC,
    topics.TECH_TOPIC,
    topics.BEAUTY_TOPIC,
    topics.FOOD_TOPIC,
    topics.CLEANING_TOPIC,
    topics.PETS_TOPIC,
    topics.AUTO_TOPIC,
    topics.SPORT_TOPIC,
    topics.REPAIR_TOPIC,
)


def parse_keywords(raw: str) -> tuple[str, ...]:
    """Разбирает строку ключевых слов в нормализованный кортеж без дублей."""
    seen: list[str] = []
    for part in re.split(r"[,;\n]+", raw or ""):
        token = part.strip().lower()
        if token and token not in seen:
            seen.append(token)
    return tuple(seen)


def parse_keyword_filter_input(raw: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Разбирает ввод вида '+кофе, зерно -б/у, уценка' на (include_keywords, exclude_keywords)."""
    text = (raw or "").strip()
    if not text or text.lower() in {"-", "нет", "пропустить"}:
        return (), ()

    if not re.search(r"(?:^|\s)[+-](?=\S)", text):
        return parse_keywords(text), ()

    markers = list(re.finditer(r"(?:^|\s)([+-])(?=\S)", text))
    include_parts: list[str] = []
    exclude_parts: list[str] = []

    if markers[0].start() > 0:
        lead = text[: markers[0].start()].strip()
        if lead:
            include_parts.append(lead)

    for idx, match in enumerate(markers):
        sign = match.group(1)
        start = match.end()
        end = markers[idx + 1].start() if idx + 1 < len(markers) else len(text)
        chunk = text[start:end].strip()
        if not chunk:
            continue
        if sign == "-":
            exclude_parts.append(chunk)
        else:
            include_parts.append(chunk)

    return parse_keywords(",".join(include_parts)), parse_keywords(",".join(exclude_parts))


def match_product_to_rules(
    product: ProductInfo,
    rules: Iterable[AutobuyRule],
) -> AutobuyMatch | None:
    """Подбирает первое подходящее активное правило автопокупки для обогащённого товара."""
    if not product.in_stock or product.price_byn is None or product.price_byn <= 0:
        return None

    topic = topics.product_topic(product.category, product.title) or ""
    discount = product.discount_percent  # Строго по средней цене за месяц (avg_month_price_byn)
    search_haystack = f"{product.title} {product.brand}".strip().lower()

    ordered_rules = sorted(rules, key=lambda r: r.rule_id)
    for rule in ordered_rules:
        if not rule.enabled:
            continue
        if rule.platform != "any" and rule.platform.lower() != product.platform.lower():
            continue
        if rule.topic != "any" and rule.topic != topic:
            continue
        if rule.max_price_byn > 0 and product.price_byn > rule.max_price_byn:
            continue
        if rule.min_discount_percent > 0:
            if discount is None or discount < rule.min_discount_percent:
                continue
        if rule.min_rating > 0:
            if product.rating is None or product.rating < rule.min_rating:
                continue
        if rule.min_reviews > 0:
            if product.reviews_count is None or product.reviews_count < rule.min_reviews:
                continue
        if rule.include_keywords:
            if not any(kw in search_haystack for kw in rule.include_keywords):
                continue
        if rule.exclude_keywords:
            if any(kw in search_haystack for kw in rule.exclude_keywords):
                continue
        return AutobuyMatch(rule=rule, topic=topic, discount_percent=discount)

    return None
