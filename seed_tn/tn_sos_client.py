import asyncio
import logging
import random
from typing import Tuple, Optional, Dict
from urllib.parse import urljoin

from playwright.async_api import async_playwright, Page

from .config import TNSeedConfig

log = logging.getLogger(__name__)

NAV_TIMEOUT = 30_000  # ms — hard cap per page.goto
WAIT_AFTER_SEARCH = (800, 1500)  # jitter range ms

# The hub landing page just shows a menu of search types.
# The actual control-number form lives one level deeper.
CN_SEARCH_PATH = "/control-number"


class TNSOSClient:
    """Client for Tennessee SOS Business Entity Search (control-number mode)."""

    def __init__(self, cfg: TNSeedConfig):
        self.cfg = cfg
        self._playwright = None
        self._browser = None
        self._context = None
        self._page: Optional[Page] = None

    @property
    def _cn_form_url(self) -> str:
        """URL of the control-number search form (not the hub landing page)."""
        base = self.cfg.target_url.rstrip("/")
        return base + CN_SEARCH_PATH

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
        """Navigate with a hard timeout; fall back gracefully if networkidle times out."""
        log.debug("Navigating to %s", url)
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT)
        except Exception as exc:
            log.warning("goto(%s) raised %s — continuing anyway", url, exc)

    async def _submit_search(self, page: Page, control_input) -> None:
        """Submit the control-number search form.

        Prefers pressing Enter on the input (works regardless of how the portal
        renders its submit element) with a button-click fallback.
        """
        # Primary: Enter key — triggers form submission without needing to locate
        # a submit button by accessible name (avoids strict-mode violations).
        await control_input.press("Enter")

        # Give the page a moment to react; if it didn't navigate/update, try
        # clicking the first button whose onclick/title looks like a submit.
        await page.wait_for_timeout(400)

        # Fallback: look for a button with title or tooltip exactly "Search"
        # (not partial — avoids matching 'How to use this search' etc.)
        for selector in [
            'button[data-val-tooltip="Search"]',
            'button[title="Search"]',
            'button[type="submit"]',
        ]:
            btn = page.locator(selector)
            if await btn.count() == 1:
                log.debug("Submit fallback: clicking %s", selector)
                await btn.click()
                return

    async def warmup(self) -> None:
        log.info("Starting warmup...")
        page = await self._ensure_browser()

        if self.cfg.warmup_url:
            await self._goto(page, self.cfg.warmup_url)
            await page.wait_for_timeout(random.randint(1000, 2000))

        # Warm up on the CN form URL directly, not the hub landing page.
        await self._goto(page, self._cn_form_url)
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
            # Always navigate to the CN form, not the hub landing page.
            await self._goto(page, self._cn_form_url)

            title = await page.title()
            log.debug("Page title after nav: %s", title)

            if await page.locator("text=Cloudflare").first.is_visible():
                log.warning("Cloudflare block detected for CN %s", cn_str)
                return "blocked", None

            control_input = page.locator('input[data-val-property-name="Filenumber"]')
            await control_input.fill(cn_str)

            await self._submit_search(page, control_input)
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
