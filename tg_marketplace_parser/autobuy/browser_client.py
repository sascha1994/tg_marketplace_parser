import asyncio
from contextlib import suppress
import logging
import re
from ..common import log
from ..constants import MINIMAL_STEALTH_SCRIPT
from ..optional_dependencies import async_playwright_factory


class AutobuyBrowserClient:
    """CDP-клиент для изолированного авторизованного браузера автопокупки (buyer-browser)."""

    def __init__(self, settings):
        self.settings = settings
        self._playwright = None
        self._cdp_browser = None
        self._context = None
        self._lock = asyncio.Lock()
        self._cdp_ua_metadata: dict | None = None

    @property
    def cdp_url(self) -> str:
        return str(getattr(self.settings, "autobuy_browser_cdp_url", "") or "").strip()

    @property
    def is_configured(self) -> bool:
        return bool(self.cdp_url and async_playwright_factory is not None)

    @property
    def lock(self) -> asyncio.Lock:
        return self._lock

    async def _ensure_context(self) -> bool:
        if not self.is_configured:
            return False

        if self._context is not None:
            is_conn = getattr(self._cdp_browser, "is_connected", None)
            if self._cdp_browser is not None and (not callable(is_conn) or is_conn()):
                return True
            log("Соединение с buyer-browser по CDP потеряно; выполняется переподключение...", logging.WARNING)
            await self.close()

        try:
            self._playwright = await async_playwright_factory().start()
            browser = await self._playwright.chromium.connect_over_cdp(self.cdp_url)
            self._cdp_browser = browser
            self._context = browser.contexts[0] if browser.contexts else await browser.new_context()
            log(f"Подключён buyer-browser по CDP: {self.cdp_url}")
            return True
        except Exception as exc:
            log(f"Не удалось подключиться к buyer-browser по CDP: {type(exc).__name__}: {exc}", logging.WARNING)
            await self.close()
            return False

    async def _apply_cdp_stealth(self, page) -> None:
        with suppress(Exception):
            if self._cdp_ua_metadata is None:
                raw_ua, raw_platform = await page.evaluate("[navigator.userAgent, navigator.platform]")
                clean_ua = str(raw_ua).replace("HeadlessChrome/", "Chrome/")
                ver_match = re.search(r"Chrome/(\d+)\.(\d+\.\d+\.\d+)", clean_ua)
                major = ver_match.group(1) if ver_match else "131"
                full_ver = f"{major}.{ver_match.group(2)}" if ver_match else "131.0.0.0"

                if "Linux" in str(raw_platform) or "X11" in clean_ua:
                    platform_name = "Linux"
                    platform_ver = "6.5.0"
                elif "Mac" in str(raw_platform):
                    platform_name = "macOS"
                    platform_ver = "14.5.0"
                else:
                    platform_name = "Windows"
                    platform_ver = "10.0.0"

                self._cdp_ua_metadata = {
                    "userAgent": clean_ua,
                    "acceptLanguage": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
                    "platform": raw_platform or "Linux x86_64",
                    "userAgentMetadata": {
                        "brands": [
                            {"brand": "Not_A Brand", "version": "24"},
                            {"brand": "Chromium", "version": major},
                            {"brand": "Google Chrome", "version": major},
                        ],
                        "fullVersionList": [
                            {"brand": "Not_A Brand", "version": "24.0.0.0"},
                            {"brand": "Chromium", "version": full_ver},
                            {"brand": "Google Chrome", "version": full_ver},
                        ],
                        "fullVersion": full_ver,
                        "platform": platform_name,
                        "platformVersion": platform_ver,
                        "architecture": "x86",
                        "model": "",
                        "mobile": False,
                        "bitness": "64",
                        "wow64": False,
                    },
                }

            await page.add_init_script(MINIMAL_STEALTH_SCRIPT)
            cdp = await page.context.new_cdp_session(page)
            await cdp.send("Emulation.setUserAgentOverride", self._cdp_ua_metadata)
            if hasattr(cdp, "detach"):
                with suppress(Exception):
                    await cdp.detach()

    async def open_page(self):
        if not await self._ensure_context():
            return None
        assert self._context is not None
        page = await self._context.new_page()
        await self._apply_cdp_stealth(page)
        return page

    async def close_page(self, page) -> None:
        if page is not None:
            with suppress(Exception):
                await page.close()

    async def screenshot_png(self, page) -> bytes | None:
        if page is None:
            return None
        with suppress(Exception):
            data = await page.screenshot(type="png", full_page=False)
            if isinstance(data, (bytes, bytearray)):
                return bytes(data)
        return None

    async def close(self) -> None:
        # Никогда не закрываем общий контекст buyer-browser — останавливаем только клиент Playwright
        self._context = None
        self._cdp_browser = None
        self._cdp_ua_metadata = None
        if self._playwright is not None:
            with suppress(Exception):
                await self._playwright.stop()
            self._playwright = None
