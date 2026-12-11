from .base import AuthStatus, CartResult, CheckoutResult, PurchaseDriver


class WildberriesPurchaseDriver(PurchaseDriver):
    """Заглушка драйвера покупки Wildberries (реализуется на Этапе 4)."""

    platform = "Wildberries"

    def __init__(self, browser_client):
        self.browser_client = browser_client

    async def check_auth(self) -> AuthStatus:
        return AuthStatus(authenticated=False, reason="Драйвер Wildberries будет добавлен на Этапе 4")

    async def add_to_cart(
        self,
        sku: str,
        canonical_url: str,
        max_price_byn: float = 0.0,
    ) -> CartResult:
        return CartResult(
            ok=False,
            status="not_implemented",
            reason="Браузерный драйвер Wildberries пока не реализован (Этап 4)",
        )

    async def remove_from_cart(self, sku: str) -> bool:
        return False

    async def checkout(
        self,
        sku: str,
        matched_price_byn: float,
        max_price_byn: float = 0.0,
        max_drift_percent: float = 5.0,
        *,
        dry_run: bool = True,
    ) -> CheckoutResult:
        return CheckoutResult(
            ok=False,
            status="not_implemented",
            reason="Браузерный драйвер Wildberries пока не реализован (Этап 4)",
            dry_run=dry_run,
        )
