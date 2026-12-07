import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from tg_marketplace_parser.browser import OzonBrowserResolver
from tg_marketplace_parser.config import Settings
from tg_marketplace_parser.constants import MINIMAL_STEALTH_SCRIPT


def make_settings(data_dir: str) -> Settings:
    return Settings(
        api_id=12345,
        api_hash="hash",
        bot_token="token",
        admin_id=1,
        target_channel="@target",
        folder_name="Скидки",
        cooldown_hours=48,
        pending_ttl_minutes=20,
        worker_count=1,
        max_links_per_post=5,
        request_timeout_seconds=10,
        max_redirects=5,
        dry_run=True,
        use_browser_resolver=True,
        data_dir=data_dir,
    )


class FakeCdpSession:
    def __init__(self) -> None:
        self.send = AsyncMock()


class FakePage:
    def __init__(self, context) -> None:
        self.context = context
        self.evaluate = AsyncMock(
            return_value=["Mozilla/5.0 (X11; Linux x86_64) HeadlessChrome/131.0.0.0 Safari/537.36", "Linux x86_64"]
        )
        self.add_init_script = AsyncMock()
        self.close = AsyncMock()


class FakeContext:
    def __init__(self) -> None:
        self.pages: list[FakePage] = []
        self.add_init_script = AsyncMock()
        self.close = AsyncMock()
        self.cdp_session = FakeCdpSession()

    async def new_page(self) -> FakePage:
        page = FakePage(self)
        self.pages.append(page)
        return page

    async def new_cdp_session(self, page: FakePage) -> FakeCdpSession:
        return self.cdp_session


class FakeBrowser:
    def __init__(self, context: FakeContext, *, connected: bool = True) -> None:
        self.contexts = [context]
        self._connected = connected

    def is_connected(self) -> bool:
        return self._connected


class FakeChromium:
    def __init__(self, *, cdp_browsers: list[FakeBrowser] | None = None, local_context: FakeContext | None = None) -> None:
        self._cdp_browsers = list(cdp_browsers or [])
        self._local_context = local_context
        self.connect_over_cdp = AsyncMock(side_effect=self._next_cdp_browser)
        self.launch_persistent_context = AsyncMock(return_value=local_context)

    async def _next_cdp_browser(self, _url: str) -> FakeBrowser:
        return self._cdp_browsers.pop(0)


class FakePlaywright:
    def __init__(self, chromium: FakeChromium) -> None:
        self.chromium = chromium
        self.stop = AsyncMock()


class BrowserCdpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()

    async def asyncTearDown(self) -> None:
        self._tmpdir.cleanup()

    async def test_cdp_connect_does_not_mutate_shared_context_and_applies_stealth_per_page(self) -> None:
        ctx = FakeContext()
        browser = FakeBrowser(ctx)
        pw = FakePlaywright(FakeChromium(cdp_browsers=[browser]))

        class FakeFactory:
            async def start(self) -> FakePlaywright:
                return pw

        resolver = OzonBrowserResolver(make_settings(self._tmpdir.name))
        with (
            patch("tg_marketplace_parser.browser.async_playwright_factory", return_value=FakeFactory()),
            patch.dict(os.environ, {"OZON_BROWSER_CDP_URL": "http://shared-browser:9222"}),
        ):
            ok = await resolver._ensure_context()
            self.assertTrue(ok)
            self.assertTrue(resolver._is_cdp)
            ctx.add_init_script.assert_not_awaited()

            page = FakePage(ctx)
            await resolver._apply_cdp_stealth(page)
            page.add_init_script.assert_awaited_once_with(MINIMAL_STEALTH_SCRIPT)
            ctx.cdp_session.send.assert_awaited_once()

    async def test_cdp_close_unlocked_does_not_close_shared_context(self) -> None:
        ctx = FakeContext()
        browser = FakeBrowser(ctx)
        pw = FakePlaywright(FakeChromium(cdp_browsers=[browser]))

        class FakeFactory:
            async def start(self) -> FakePlaywright:
                return pw

        resolver = OzonBrowserResolver(make_settings(self._tmpdir.name))
        with (
            patch("tg_marketplace_parser.browser.async_playwright_factory", return_value=FakeFactory()),
            patch.dict(os.environ, {"OZON_BROWSER_CDP_URL": "http://shared-browser:9222"}),
        ):
            self.assertTrue(await resolver._ensure_context())
            warm_page = FakePage(ctx)
            resolver._warm_pages["ozon.by"] = warm_page

            await resolver._close_unlocked()

            warm_page.close.assert_awaited_once()
            ctx.close.assert_not_awaited()
            pw.stop.assert_awaited_once()
            self.assertIsNone(resolver._context)
            self.assertIsNone(resolver._cdp_browser)
            self.assertFalse(resolver._is_cdp)

    async def test_local_close_unlocked_closes_context(self) -> None:
        ctx = FakeContext()
        pw = FakePlaywright(FakeChromium(local_context=ctx))

        class FakeFactory:
            async def start(self) -> FakePlaywright:
                return pw

        resolver = OzonBrowserResolver(make_settings(self._tmpdir.name))
        with (
            patch("tg_marketplace_parser.browser.async_playwright_factory", return_value=FakeFactory()),
            patch("tg_marketplace_parser.browser._ensure_playwright_browser_installed"),
            patch.dict(os.environ, {"OZON_BROWSER_CDP_URL": ""}),
        ):
            self.assertTrue(await resolver._ensure_context())
            self.assertFalse(resolver._is_cdp)
            ctx.add_init_script.assert_awaited_once_with(MINIMAL_STEALTH_SCRIPT)

            await resolver._close_unlocked()

            ctx.close.assert_awaited_once()
            pw.stop.assert_awaited_once()

    async def test_cdp_ensure_context_reconnects_after_disconnect(self) -> None:
        ctx1 = FakeContext()
        ctx2 = FakeContext()
        browser1 = FakeBrowser(ctx1, connected=True)
        browser2 = FakeBrowser(ctx2, connected=True)
        chromium = FakeChromium(cdp_browsers=[browser1, browser2])
        pw1 = FakePlaywright(chromium)
        pw2 = FakePlaywright(chromium)
        pws = [pw1, pw2]

        class FakeFactory:
            async def start(self) -> FakePlaywright:
                return pws.pop(0)

        resolver = OzonBrowserResolver(make_settings(self._tmpdir.name))
        with (
            patch("tg_marketplace_parser.browser.async_playwright_factory", side_effect=FakeFactory),
            patch.dict(os.environ, {"OZON_BROWSER_CDP_URL": "http://shared-browser:9222"}),
        ):
            self.assertTrue(await resolver._ensure_context())
            self.assertIs(resolver._context, ctx1)

            browser1._connected = False
            self.assertTrue(await resolver._ensure_context())

            self.assertEqual(chromium.connect_over_cdp.await_count, 2)
            pw1.stop.assert_awaited_once()
            ctx1.close.assert_not_awaited()
            self.assertIs(resolver._context, ctx2)
