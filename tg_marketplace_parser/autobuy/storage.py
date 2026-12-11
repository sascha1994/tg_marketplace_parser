from contextlib import suppress
import json
import sqlite3
import time
from typing import Iterable
from .models import AUTOBUY_MODES, AUTOBUY_PLATFORMS, AutobuyOrder, AutobuyRule

ACTIVE_COOLDOWN_STATUSES = ("notified", "awaiting_confirm", "confirmed", "completed")
BUDGET_RESERVED_STATUSES = ("awaiting_confirm", "confirmed", "completed")


class AutobuyStorage:
    """SQLite-хранилище правил и срабатываний автопокупки с атомарным резервом бюджета."""

    def __init__(self, db_or_conn):
        self._conn: sqlite3.Connection = getattr(db_or_conn, "_conn", db_or_conn)
        self._init_tables()

    def _init_tables(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS autobuy_rules (
                rule_id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                platform TEXT NOT NULL DEFAULT 'any',
                topic TEXT NOT NULL DEFAULT 'any',
                min_discount_percent REAL NOT NULL DEFAULT 0.0,
                max_price_byn REAL NOT NULL DEFAULT 0.0,
                min_rating REAL NOT NULL DEFAULT 0.0,
                min_reviews INTEGER NOT NULL DEFAULT 0,
                include_keywords TEXT NOT NULL DEFAULT '[]',
                exclude_keywords TEXT NOT NULL DEFAULT '[]',
                mode TEXT NOT NULL DEFAULT 'cart_and_confirm',
                max_items_per_day INTEGER NOT NULL DEFAULT 3,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS autobuy_orders (
                order_id INTEGER PRIMARY KEY AUTOINCREMENT,
                rule_id INTEGER,
                sku_key TEXT NOT NULL,
                platform TEXT NOT NULL,
                sku TEXT NOT NULL,
                title TEXT NOT NULL,
                canonical_url TEXT NOT NULL,
                topic TEXT NOT NULL DEFAULT '',
                matched_price_byn REAL NOT NULL,
                avg_month_price_byn REAL,
                discount_percent REAL,
                reserved_byn REAL NOT NULL DEFAULT 0.0,
                mode TEXT NOT NULL,
                status TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_autobuy_orders_sku_created
                ON autobuy_orders(sku_key, created_at);
            CREATE INDEX IF NOT EXISTS idx_autobuy_orders_status_created
                ON autobuy_orders(status, created_at);
            CREATE INDEX IF NOT EXISTS idx_autobuy_orders_rule_created
                ON autobuy_orders(rule_id, created_at);
            """
        )

    @staticmethod
    def _row_to_rule(row: tuple) -> AutobuyRule:
        inc_raw = row[9] or "[]"
        exc_raw = row[10] or "[]"
        try:
            inc = tuple(str(x) for x in json.loads(inc_raw) if str(x).strip())
        except Exception:
            inc = ()
        try:
            exc = tuple(str(x) for x in json.loads(exc_raw) if str(x).strip())
        except Exception:
            exc = ()
        return AutobuyRule(
            rule_id=int(row[0]),
            name=str(row[1]),
            enabled=bool(row[2]),
            platform=str(row[3]),
            topic=str(row[4]),
            min_discount_percent=float(row[5]),
            max_price_byn=float(row[6]),
            min_rating=float(row[7]),
            min_reviews=int(row[8]),
            include_keywords=inc,
            exclude_keywords=exc,
            mode=str(row[11]),
            max_items_per_day=int(row[12]),
            created_at=int(row[13]),
        )

    @staticmethod
    def _row_to_order(row: tuple) -> AutobuyOrder:
        return AutobuyOrder(
            order_id=int(row[0]),
            rule_id=int(row[1]) if row[1] is not None else None,
            sku_key=str(row[2]),
            platform=str(row[3]),
            sku=str(row[4]),
            title=str(row[5]),
            canonical_url=str(row[6]),
            topic=str(row[7]),
            matched_price_byn=float(row[8]),
            avg_month_price_byn=float(row[9]) if row[9] is not None else None,
            discount_percent=float(row[10]) if row[10] is not None else None,
            reserved_byn=float(row[11]),
            mode=str(row[12]),
            status=str(row[13]),
            note=str(row[14]),
            created_at=int(row[15]),
            updated_at=int(row[16]),
        )

    def create_rule(
        self,
        *,
        name: str,
        enabled: bool = True,
        platform: str = "any",
        topic: str = "any",
        min_discount_percent: float = 0.0,
        max_price_byn: float = 0.0,
        min_rating: float = 0.0,
        min_reviews: int = 0,
        include_keywords: Iterable[str] = (),
        exclude_keywords: Iterable[str] = (),
        mode: str = "cart_and_confirm",
        max_items_per_day: int = 3,
        now: int | None = None,
    ) -> AutobuyRule:
        clean_platform = platform if platform in AUTOBUY_PLATFORMS else "any"
        clean_mode = mode if mode in AUTOBUY_MODES else "cart_and_confirm"
        clean_inc = [str(k).strip().lower() for k in include_keywords if str(k).strip()]
        clean_exc = [str(k).strip().lower() for k in exclude_keywords if str(k).strip()]
        created_at = int(time.time()) if now is None else int(now)
        cur = self._conn.execute(
            """
            INSERT INTO autobuy_rules (
                name, enabled, platform, topic, min_discount_percent, max_price_byn,
                min_rating, min_reviews, include_keywords, exclude_keywords,
                mode, max_items_per_day, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                name.strip() or "Правило автопокупки",
                1 if enabled else 0,
                clean_platform,
                topic.strip() or "any",
                max(0.0, float(min_discount_percent)),
                max(0.0, float(max_price_byn)),
                max(0.0, float(min_rating)),
                max(0, int(min_reviews)),
                json.dumps(clean_inc, ensure_ascii=False),
                json.dumps(clean_exc, ensure_ascii=False),
                clean_mode,
                max(1, int(max_items_per_day)),
                created_at,
            ),
        )
        rule_id = int(cur.lastrowid)
        rule = self.get_rule(rule_id)
        assert rule is not None
        return rule

    def list_rules(self, enabled_only: bool = False) -> list[AutobuyRule]:
        query = (
            "SELECT rule_id, name, enabled, platform, topic, min_discount_percent, max_price_byn, "
            "min_rating, min_reviews, include_keywords, exclude_keywords, mode, max_items_per_day, created_at "
            "FROM autobuy_rules "
        )
        if enabled_only:
            query += "WHERE enabled = 1 "
        query += "ORDER BY rule_id ASC"
        rows = self._conn.execute(query).fetchall()
        return [self._row_to_rule(row) for row in rows]

    def get_rule(self, rule_id: int) -> AutobuyRule | None:
        row = self._conn.execute(
            """
            SELECT rule_id, name, enabled, platform, topic, min_discount_percent, max_price_byn,
                   min_rating, min_reviews, include_keywords, exclude_keywords, mode, max_items_per_day, created_at
            FROM autobuy_rules
            WHERE rule_id = ?
            """,
            (int(rule_id),),
        ).fetchone()
        return self._row_to_rule(row) if row else None

    def toggle_rule(self, rule_id: int) -> AutobuyRule | None:
        rule = self.get_rule(rule_id)
        if rule is None:
            return None
        new_val = 0 if rule.enabled else 1
        self._conn.execute(
            "UPDATE autobuy_rules SET enabled = ? WHERE rule_id = ?",
            (new_val, int(rule_id)),
        )
        return self.get_rule(rule_id)

    def cycle_rule_mode(self, rule_id: int) -> AutobuyRule | None:
        rule = self.get_rule(rule_id)
        if rule is None:
            return None
        try:
            idx = AUTOBUY_MODES.index(rule.mode)
            next_mode = AUTOBUY_MODES[(idx + 1) % len(AUTOBUY_MODES)]
        except ValueError:
            next_mode = AUTOBUY_MODES[0]
        self._conn.execute(
            "UPDATE autobuy_rules SET mode = ? WHERE rule_id = ?",
            (next_mode, int(rule_id)),
        )
        return self.get_rule(rule_id)

    def delete_rule(self, rule_id: int) -> bool:
        cur = self._conn.execute("DELETE FROM autobuy_rules WHERE rule_id = ?", (int(rule_id),))
        return cur.rowcount > 0

    def _is_sku_on_cooldown_unlocked(self, sku_key: str, cooldown_days: int, current_now: int) -> bool:
        blocked = self._conn.execute(
            "SELECT 1 FROM autobuy_orders WHERE sku_key = ? AND status = 'blocked' LIMIT 1",
            (sku_key,),
        ).fetchone()
        if blocked is not None:
            return True
        if cooldown_days <= 0:
            return False
        cutoff = current_now - int(cooldown_days) * 86400
        placeholders = ",".join("?" for _ in ACTIVE_COOLDOWN_STATUSES)
        row = self._conn.execute(
            f"SELECT 1 FROM autobuy_orders WHERE sku_key = ? AND status IN ({placeholders}) AND created_at >= ? LIMIT 1",
            (sku_key, *ACTIVE_COOLDOWN_STATUSES, cutoff),
        ).fetchone()
        return row is not None

    def is_sku_on_cooldown(self, sku_key: str, cooldown_days: int, now: int | None = None) -> bool:
        current_now = int(time.time()) if now is None else int(now)
        return self._is_sku_on_cooldown_unlocked(sku_key, cooldown_days, current_now)

    def _get_daily_spent_and_reserved_unlocked(self, day_start_ts: int) -> float:
        placeholders = ",".join("?" for _ in BUDGET_RESERVED_STATUSES)
        row = self._conn.execute(
            f"SELECT COALESCE(SUM(reserved_byn), 0.0) FROM autobuy_orders "
            f"WHERE created_at >= ? AND status IN ({placeholders})",
            (int(day_start_ts), *BUDGET_RESERVED_STATUSES),
        ).fetchone()
        return float(row[0] or 0.0) if row else 0.0

    def get_daily_spent_and_reserved(self, day_start_ts: int) -> float:
        return self._get_daily_spent_and_reserved_unlocked(day_start_ts)

    def _count_rule_orders_today_unlocked(self, rule_id: int, day_start_ts: int) -> int:
        placeholders = ",".join("?" for _ in ACTIVE_COOLDOWN_STATUSES)
        row = self._conn.execute(
            f"SELECT COUNT(*) FROM autobuy_orders "
            f"WHERE rule_id = ? AND created_at >= ? AND status IN ({placeholders})",
            (int(rule_id), int(day_start_ts), *ACTIVE_COOLDOWN_STATUSES),
        ).fetchone()
        return int(row[0] or 0) if row else 0

    def count_rule_orders_today(self, rule_id: int, day_start_ts: int) -> int:
        return self._count_rule_orders_today_unlocked(rule_id, day_start_ts)

    def try_reserve_order(
        self,
        *,
        rule_id: int,
        sku_key: str,
        platform: str,
        sku: str,
        title: str,
        canonical_url: str,
        topic: str,
        matched_price_byn: float,
        avg_month_price_byn: float | None,
        discount_percent: float | None,
        reserved_byn: float,
        mode: str,
        status: str,
        note: str = "",
        day_start_ts: int = 0,
        daily_budget_byn: float = 100.0,
        cooldown_days: int = 30,
        max_items_per_day: int = 3,
        now: int | None = None,
    ) -> tuple[AutobuyOrder | None, str]:
        current_now = int(time.time()) if now is None else int(now)
        reserve_amount = max(0.0, float(reserved_byn))
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            if self._is_sku_on_cooldown_unlocked(sku_key, cooldown_days, current_now):
                self._conn.execute("ROLLBACK")
                return None, "cooldown"
            if max_items_per_day > 0 and self._count_rule_orders_today_unlocked(rule_id, day_start_ts) >= max_items_per_day:
                self._conn.execute("ROLLBACK")
                return None, "rule_limit"
            if reserve_amount > 0:
                used = self._get_daily_spent_and_reserved_unlocked(day_start_ts)
                if used + reserve_amount > float(daily_budget_byn) + 1e-6:
                    self._conn.execute("ROLLBACK")
                    return None, "budget"

            cur = self._conn.execute(
                """
                INSERT INTO autobuy_orders (
                    rule_id, sku_key, platform, sku, title, canonical_url, topic,
                    matched_price_byn, avg_month_price_byn, discount_percent, reserved_byn,
                    mode, status, note, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(rule_id),
                    sku_key,
                    platform,
                    sku,
                    title,
                    canonical_url,
                    topic,
                    float(matched_price_byn),
                    float(avg_month_price_byn) if avg_month_price_byn is not None else None,
                    float(discount_percent) if discount_percent is not None else None,
                    reserve_amount,
                    mode,
                    status,
                    note,
                    current_now,
                    current_now,
                ),
            )
            order_id = int(cur.lastrowid)
            self._conn.execute("COMMIT")
        except Exception:
            with suppress(Exception):
                self._conn.execute("ROLLBACK")
            raise
        return self.get_order(order_id), ""

    def update_order_status(
        self,
        order_id: int,
        status: str,
        *,
        note: str = "",
        release_budget: bool = False,
        now: int | None = None,
    ) -> AutobuyOrder | None:
        current_now = int(time.time()) if now is None else int(now)
        existing = self.get_order(order_id)
        if existing is None:
            return None
        new_note = note if note else existing.note
        new_reserved = 0.0 if release_budget else existing.reserved_byn
        self._conn.execute(
            """
            UPDATE autobuy_orders
            SET status = ?, note = ?, reserved_byn = ?, updated_at = ?
            WHERE order_id = ?
            """,
            (status, new_note, new_reserved, current_now, int(order_id)),
        )
        return self.get_order(order_id)

    def get_order(self, order_id: int) -> AutobuyOrder | None:
        row = self._conn.execute(
            """
            SELECT order_id, rule_id, sku_key, platform, sku, title, canonical_url, topic,
                   matched_price_byn, avg_month_price_byn, discount_percent, reserved_byn,
                   mode, status, note, created_at, updated_at
            FROM autobuy_orders
            WHERE order_id = ?
            """,
            (int(order_id),),
        ).fetchone()
        return self._row_to_order(row) if row else None

    def list_recent_orders(self, limit: int = 10) -> list[AutobuyOrder]:
        rows = self._conn.execute(
            """
            SELECT order_id, rule_id, sku_key, platform, sku, title, canonical_url, topic,
                   matched_price_byn, avg_month_price_byn, discount_percent, reserved_byn,
                   mode, status, note, created_at, updated_at
            FROM autobuy_orders
            ORDER BY order_id DESC
            LIMIT ?
            """,
            (max(1, int(limit)),),
        ).fetchall()
        return [self._row_to_order(row) for row in rows]

    def get_expired_awaiting_orders(self, now: int, timeout_seconds: int) -> list[AutobuyOrder]:
        cutoff = int(now) - max(0, int(timeout_seconds))
        rows = self._conn.execute(
            """
            SELECT order_id, rule_id, sku_key, platform, sku, title, canonical_url, topic,
                   matched_price_byn, avg_month_price_byn, discount_percent, reserved_byn,
                   mode, status, note, created_at, updated_at
            FROM autobuy_orders
            WHERE status = 'awaiting_confirm' AND created_at <= ?
            ORDER BY order_id ASC
            """,
            (cutoff,),
        ).fetchall()
        return [self._row_to_order(row) for row in rows]
