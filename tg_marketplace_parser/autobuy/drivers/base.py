from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class AuthStatus:
    authenticated: bool
    reason: str = ""
    screenshot_png: bytes | None = None


@dataclass(frozen=True)
class CartResult:
    ok: bool
    status: str
    actual_price_byn: float | None = None
    reason: str = ""
    screenshot_png: bytes | None = None
    requires_variant: bool = False
    is_global: bool = False
    needs_attention: bool = False


@dataclass(frozen=True)
class CheckoutResult:
    ok: bool
    status: str
    total_price_byn: float | None = None
    reason: str = ""
    screenshot_png: bytes | None = None
    dry_run: bool = True
    is_global: bool = False
    needs_attention: bool = False


class PurchaseDriver(ABC):
    """Базовый интерфейс драйвера корзины и оформления заказа маркетплейса."""

    platform: str = ""

    @abstractmethod
    async def check_auth(self) -> AuthStatus:
        raise NotImplementedError

    @abstractmethod
    async def add_to_cart(
        self,
        sku: str,
        canonical_url: str,
        max_price_byn: float = 0.0,
    ) -> CartResult:
        raise NotImplementedError

    @abstractmethod
    async def remove_from_cart(self, sku: str) -> bool:
        raise NotImplementedError

    @abstractmethod
    async def checkout(
        self,
        sku: str,
        matched_price_byn: float,
        max_price_byn: float = 0.0,
        max_drift_percent: float = 5.0,
        *,
        dry_run: bool = True,
    ) -> CheckoutResult:
        raise NotImplementedError
