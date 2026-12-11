import asyncio
from contextlib import suppress
import json
import logging
import os
import random
import re
import time
from .common import log
from .config import Settings
from .constants import MINIMAL_STEALTH_SCRIPT
from .optional_dependencies import _ensure_playwright_browser_installed, _find_system_chromium, async_playwright_factory
from .browser_ozon import OzonBrowserMixin
from .browser_wb import WildberriesBrowserMixin


class OzonBrowserResolver(OzonBrowserMixin, WildberriesBrowserMixin):
    """Браузерный резолвер коротких ссылок и парсер карточек Ozon/WB с обходом антибота."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._playwright = None
        self._context = None
        self._cdp_browser = None
        self._is_cdp: bool = False
        self._warm_pages: dict[str, object] = {}
        self._warm_locks: dict[str, asyncio.Lock] = {}
        self._warm_page_meta: dict[str, tuple[float, int]] = {}
        self._lock = asyncio.Lock()
        try:
            concurrency = max(1, int(os.getenv("BROWSER_CONCURRENCY", "2")))
        except ValueError:
            concurrency = 2
        self._page_semaphore = asyncio.Semaphore(concurrency)
        self._last_used: float = 0.0
        self._idle_task: asyncio.Task | None = None
        self._available: bool = bool(settings.use_browser_resolver and async_playwright_factory is not None)
        self._cdp_ua_metadata: dict | None = None
        self.last_cookies: list[dict] = []
        self._last_cookies_written_at: float = 0.0
        self._last_cookie_sig: tuple[tuple[str, str], ...] = ()
    @property
    def is_available(self) -> bool:
        return self._available
    @property
    def is_running(self) -> bool:
        return self._context is not None
    def _get_warm_lock(self, domain: str) -> asyncio.Lock:
        lock = self._warm_locks.get(domain)
        if lock is None:
            lock = asyncio.Lock()
            self._warm_locks[domain] = lock
        return lock

    def _should_refresh_warm_page(
        self,
        domain: str,
        max_uses: int = 150,
        max_age_seconds: float = 3600.0,
    ) -> bool:
        meta = self._warm_page_meta.get(domain)
        if meta is None:
            return False
        created_at, uses = meta
        return uses >= max_uses or (time.monotonic() - created_at) >= max_age_seconds

    def _record_warm_page_use(self, domain: str) -> None:
        meta = self._warm_page_meta.get(domain)
        if meta is None:
            self._warm_page_meta[domain] = (time.monotonic(), 1)
        else:
            created_at, uses = meta
            self._warm_page_meta[domain] = (created_at, uses + 1)

    @staticmethod
    async def _drain_tasks(tasks: set[asyncio.Task], timeout: float = 0.35) -> None:
        if not tasks:
            return
        pending = [task for task in tasks if not task.done()]
        if pending:
            _done, still_pending = await asyncio.wait(pending, timeout=timeout)
            for task in still_pending:
                task.cancel()
            if still_pending:
                with suppress(Exception):
                    await asyncio.gather(*still_pending, return_exceptions=True)
        tasks.clear()

    @staticmethod
    async def _install_fast_route(page) -> None:
        async def _fast_route_handler(route) -> None:
            with suppress(Exception):
                if route.request.resource_type in {"image", "media", "font"}:
                    await route.abort()
                    return
                await route.continue_()

        with suppress(Exception):
            await page.route("**/*", _fast_route_handler)

    async def start_idle_monitor(self) -> None:
        if self._idle_task is None and self._available:
            self._idle_task = asyncio.create_task(self._idle_watchdog(), name="ozon-browser-watchdog")
    async def _idle_watchdog(self) -> None:
        while True:
            await asyncio.sleep(30)
            if not self._is_cdp and self._context is not None and self._last_used > 0:
                idle_for = time.time() - self._last_used
                if idle_for >= self.settings.browser_idle_timeout:
                    async with self._lock:
                        if (
                            not self._is_cdp
                            and self._context is not None
                            and (time.time() - self._last_used) >= self.settings.browser_idle_timeout
                        ):
                            log("Закрытие браузера Ozon после простоя для освобождения памяти")
                            await self._close_unlocked()
    async def _apply_cdp_stealth(self, page) -> None:
        """Применяет нативный C++ UserAgentOverride через CDP без расхождения ОС и без HeadlessChrome."""
        with suppress(Exception):
            if self._cdp_ua_metadata is None:
                raw_ua, raw_platform = await page.evaluate("[navigator.userAgent, navigator.platform]")
                clean_ua = raw_ua.replace("HeadlessChrome/", "Chrome/")
                ver_match = re.search(r"Chrome/(\d+)\.(\d+\.\d+\.\d+)", clean_ua)
                major = ver_match.group(1) if ver_match else "131"
                full_ver = f"{major}.{ver_match.group(2)}" if ver_match else "131.0.0.0"

                if "Linux" in raw_platform or "X11" in clean_ua:
                    platform_name = "Linux"
                    platform_ver = "6.5.0"
                elif "Mac" in raw_platform:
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

            if self._is_cdp:
                await page.add_init_script(MINIMAL_STEALTH_SCRIPT)

            cdp = await page.context.new_cdp_session(page)
            await cdp.send("Emulation.setUserAgentOverride", self._cdp_ua_metadata)
            if hasattr(cdp, "detach"):
                with suppress(Exception):
                    await cdp.detach()
    async def _ensure_context(self) -> bool:
        if not self._available:
            return False
        if self._context is not None:
            if self._is_cdp:
                is_conn = getattr(self._cdp_browser, "is_connected", None)
                if self._cdp_browser is None or (callable(is_conn) and not is_conn()):
                    log(
                        "Соединение с внешним CDP-браузером потеряно; выполняется переподключение...",
                        logging.WARNING,
                    )
                    await self._close_unlocked()
                else:
                    self._last_used = time.time()
                    return True
            else:
                self._last_used = time.time()
                return True

        cdp_url = os.getenv("OZON_BROWSER_CDP_URL", "").strip()
        try:
            if cdp_url:
                self._playwright = await async_playwright_factory().start()
                browser = await self._playwright.chromium.connect_over_cdp(cdp_url)
                self._cdp_browser = browser
                self._is_cdp = True
                self._context = browser.contexts[0] if browser.contexts else await browser.new_context()
                log(f"Подключён внешний браузер по CDP: {cdp_url}")
            else:
                os.makedirs(self.settings.browser_profile_dir, exist_ok=True)
                for lock_file in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
                    lock_path = os.path.join(self.settings.browser_profile_dir, lock_file)
                    with suppress(OSError):
                        if os.path.lexists(lock_path):
                            os.unlink(lock_path)

                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, _ensure_playwright_browser_installed)

                self._playwright = await async_playwright_factory().start()
                chrome_args = [
                    "--disable-blink-features=AutomationControlled",
                    "--disable-dev-shm-usage",
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-infobars",
                    "--window-size=1920,1080",
                    "--lang=ru-RU,ru",
                ]
                if self.settings.browser_headless:
                    chrome_args.append("--headless=new")

                launch_kwargs: dict = {
                    "user_data_dir": self.settings.browser_profile_dir,
                    "headless": self.settings.browser_headless,
                    "viewport": {"width": 1920, "height": 1080},
                    "locale": "ru-RU",
                    "timezone_id": "Europe/Minsk",
                    "java_script_enabled": True,
                    "ignore_https_errors": True,
                    "args": chrome_args,
                }
                if self.settings.browser_headless:
                    launch_kwargs["ignore_default_args"] = ["--headless"]

                exec_path = _find_system_chromium()
                if exec_path:
                    launch_kwargs["executable_path"] = exec_path
                if self.settings.ozon_proxy:
                    launch_kwargs["proxy"] = {"server": self.settings.ozon_proxy}

                try:
                    self._context = await self._playwright.chromium.launch_persistent_context(**launch_kwargs)
                except Exception:
                    launch_kwargs.pop("ignore_default_args", None)
                    self._context = await self._playwright.chromium.launch_persistent_context(**launch_kwargs)

                self._is_cdp = False
                self._cdp_browser = None
                await self._context.add_init_script(MINIMAL_STEALTH_SCRIPT)
                init_page = self._context.pages[0] if self._context.pages else await self._context.new_page()
                await self._apply_cdp_stealth(init_page)
                log("Запущен Chromium (--headless=new + CDP native UA) для обхода антибота Ozon")

            self._last_used = time.time()
            return True
        except Exception as exc:
            log(f"Не удалось запустить браузер Playwright для Ozon: {type(exc).__name__}: {exc}", logging.WARNING)
            await self._close_unlocked()
            return False
    async def _simulate_human_interaction(self, page) -> None:
        with suppress(Exception):
            for _ in range(3):
                x = random.randint(180, 1100)
                y = random.randint(140, 720)
                await page.mouse.move(x, y, steps=random.randint(4, 10))
                await asyncio.sleep(random.uniform(0.1, 0.25))
    async def _export_cookies(self) -> list[dict]:
        if self._context is None:
            return []
        with suppress(Exception):
            cookies = await self._context.cookies()
            if cookies:
                self.last_cookies = cookies
                now = time.monotonic()
                sig = tuple(
                    sorted(
                        (str(c.get("name") or ""), str(c.get("value") or ""))
                        for c in cookies
                        if str(c.get("name") or "") in {"abt_data", "x_wbaas_token", "_wbauid", "___wb"}
                        or str(c.get("name") or "").startswith(("x_wbaas", "___wb"))
                    )
                )
                if (
                    self._last_cookies_written_at <= 0.0
                    or sig != self._last_cookie_sig
                    or (now - self._last_cookies_written_at) >= 60.0
                ):
                    with suppress(OSError):
                        with open(self.settings.cookies_cache_path, "w", encoding="utf-8") as f:
                            json.dump(cookies, f, ensure_ascii=False)
                        self._last_cookies_written_at = now
                        self._last_cookie_sig = sig
                return cookies
        return []
    async def _close_unlocked(self) -> None:
        for page in list(self._warm_pages.values()):
            with suppress(Exception):
                await page.close()
        self._warm_pages.clear()
        self._warm_page_meta.clear()
        if self._context is not None:
            if not self._is_cdp:
                with suppress(Exception):
                    await self._context.close()
            self._context = None
        self._cdp_browser = None
        self._is_cdp = False
        self._cdp_ua_metadata = None
        if self._playwright is not None:
            with suppress(Exception):
                await self._playwright.stop()
            self._playwright = None
    async def close(self) -> None:
        if self._idle_task is not None:
            self._idle_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._idle_task
            self._idle_task = None
        async with self._lock:
            await self._close_unlocked()
