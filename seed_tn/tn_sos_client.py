import asyncio
import logging
import random
from typing import Tuple, Optional, Dict

from playwright.async_api import async_playwright, Page

from .config import TNSeedConfig

log = logging.getLogger(__name__)

NAV_TIMEOUT = 30_000  # ms — hard cap per page.goto
WAIT_AFTER_SEARCH = (800, 1500)  # jitter range ms


class TNSOSClient:
    """Client for Tennessee SOS Business Entity Search (control-number mode)."""

    def __init__(self, cfg: TNSeedConfig):
        self.cfg = cfg
        self._playwright = None
        self._browser = None
        self._context = None
        self._page: Optional[Page] = None

    async def _ensure_browser(self) -> Page:
        if self._page is not None:
            return self._page

        log.info("Launching headless Firefox...")
        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.firefox.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        self._context = await self._browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:135.0) "
                "Gecko/20100101 Firefox/135.0"
            ),
            viewport={"width": 1280, "height": 720},
        )
        self._page = await self._context.new_page()
        log.info("Browser ready.")
        return self._page

    async def _goto(self, page: Page, url: str) -> None:
        """Navigate with a hard timeout; fall back to domcontentloaded if networkidle times out."""
        log.debug("Navigating to %s", url)
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT)
        except Exception as exc:
            log.warning("goto(%s) raised %s — continuing anyway", url, exc)

    async def _click_search(self, page: Page) -> None:
        """Click the Search submit button, avoiding other buttons that fuzzy-match 'Search'.

        The TNCaB portal (Kendo UI) renders helper buttons whose titles contain
        'Search' (e.g. 'How to use this search', 'Back to Searches'), which causes
        Playwright strict-mode violations when using get_by_role with a loose name.

        Strategy (tried in order):
        1. CSS attribute selector on data-val-tooltip="Search" (most specific)
        2. button[title="Search"] (title attribute exact match)
        3. get_by_role with exact=True (accessibility-name exact match)
        """
        # Strategy 1: Kendo button with tooltip exactly "Search"
        btn = page.locator('button[data-val-tooltip="Search"]')
        count = await btn.count()
        if count == 1:
            await btn.click()
            return

        # Strategy 2: title attribute exact match
        btn = page.locator('button[title="Search"]')
        count = await btn.count()
        if count == 1:
            await btn.click()
            return

        # Strategy 3: role + exact name match (avoids partial substring hits)
        await page.get_by_role("button", name="Search", exact=True).click()

    async def warmup(self) -> None:
        log.info("Starting warmup...")
        page = await self._ensure_browser()

        if self.cfg.warmup_url:
            await self._goto(page, self.cfg.warmup_url)
            await page.wait_for_timeout(random.randint(1000, 2000))

        await self._goto(page, self.cfg.target_url)
        await page.mouse.move(200, 200)
        await page.mouse.move(400, 400)
        await page.wait_for_timeout(random.randint(1000, 2000))
        log.info("Warmup complete. Page title: %s", await page.title())

    async def fetch_control_number(self, cn: int) -> Tuple[str, Optional[Dict]]:
        """Fetch a single control number.

        Returns (status, entity) where status is one of:
        - 'found'      -> entity dict is populated
        - 'not_found'  -> no entity exists for this control number
        - 'blocked'    -> Cloudflare / WAF block detected
        - 'error'      -> unexpected error
        """
        page = await self._ensure_browser()
        cn_str = f"{cn:09d}"
        log.info("Fetching CN %s", cn_str)

        try:
            await self._goto(page, self.cfg.target_url)

            title = await page.title()
            log.debug("Page title after nav: %s", title)

            if await page.locator("text=Cloudflare").first.is_visible():
                log.warning("Cloudflare block detected for CN %s", cn_str)
                return "blocked", None

            control_input = page.locator('input[data-val-property-name="Filenumber"]')
            await control_input.fill(cn_str)

            await self._click_search(page)
            await page.wait_for_timeout(random.randint(*WAIT_AFTER_SEARCH))

            if await page.locator("text=Cloudflare").first.is_visible():
                log.warning("Cloudflare block after search for CN %s", cn_str)
                return "blocked", None

            no_records = page.locator("text=No Records Available")
            if await no_records.first.is_visible():
                log.debug("CN %s not found", cn_str)
                return "not_found", None

            row = page.locator("table tbody tr").first
            if not await row.is_visible():
                log.warning("CN %s: unexpected page shape", cn_str)
                return "error", None

            cells = row.locator("td")
            control_number = (await cells.nth(1).inner_text()).strip()
            name = (await cells.nth(2).inner_text()).strip()
            entity_type = (await cells.nth(4).inner_text()).strip()
            status = (await cells.nth(5).inner_text()).strip()
            formed_in = (await cells.nth(6).inner_text()).strip()
            registration_date = (await cells.nth(7).inner_text()).strip()

            log.info("CN %s FOUND: %s", cn_str, name)

            entity = {
                "control_number": control_number or cn_str,
                "name": name,
                "status": status,
                "entity_type": entity_type,
                "formed_in": formed_in,
                "registration_date": registration_date or None,
                "principal_address": None,
                "mailing_address": None,
                "registered_agent_name": None,
                "registered_agent_address": None,
                "raw_source_url": page.url,
            }

            return "found", entity

        except Exception as exc:
            log.error("CN %s error: %s", cn_str, exc)
            return "error", None

    async def delay(self) -> None:
        ms = random.randint(self.cfg.delay_min_ms, self.cfg.delay_max_ms)
        await asyncio.sleep(ms / 1000)
