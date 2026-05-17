import asyncio
import logging
import random
from typing import Tuple, Optional, Dict

from playwright.async_api import async_playwright, Page

from .config import TNSeedConfig

log = logging.getLogger(__name__)

NAV_TIMEOUT = 30_000       # ms — hard cap per page.goto
FORM_TIMEOUT = 45_000      # ms — longer wait; Turnstile can take a moment
WAIT_AFTER_SEARCH = (800, 1500)  # ms — give results time to render

# Single-page portal — both Business Name and Control Number inputs live here.
CN_SEARCH_URL_PATH = "/business-entity-search"

# Selector for the Control Number input (identified from live page source).
CN_INPUT_SELECTOR = 'input[aria-label="Control Number"]'

# Turnstile iframe appears while Cloudflare is verifying the visitor.
TURNSTILE_SELECTOR = "iframe[src*='challenges.cloudflare.com']"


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
        base = self.cfg.target_url.rstrip("/")
        # Strip any trailing path so we always hit the portal root correctly.
        # target_url is expected to be https://tncab.tnsos.gov
        return base + CN_SEARCH_URL_PATH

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
        """Navigate with a hard timeout; fall back gracefully on errors."""
        log.debug("Navigating to %s", url)
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT)
        except Exception as exc:
            log.warning("goto(%s) raised %s — continuing anyway", url, exc)

    async def _goto_cn_form(self, page: Page) -> bool:
        """Navigate to the search page and wait until the CN input is ready.

        Returns True if the form loaded successfully, False on timeout.
        Always navigates fresh so the previous iteration's results DOM is gone.
        """
        await self._goto(page, self._cn_form_url)

        # If Turnstile is present, wait for it to clear before proceeding.
        try:
            turnstile = page.locator(TURNSTILE_SELECTOR)
            if await turnstile.count() > 0:
                log.info("Turnstile detected — waiting for it to resolve...")
                await turnstile.wait_for(state="hidden", timeout=FORM_TIMEOUT)
                log.info("Turnstile cleared.")
        except Exception as exc:
            log.warning("Turnstile wait raised %s — proceeding anyway", exc)

        try:
            await page.wait_for_selector(
                CN_INPUT_SELECTOR,
                state="visible",
                timeout=FORM_TIMEOUT,
            )
            # Brief settle so the Kendo UI layer finishes rendering.
            await page.wait_for_timeout(500)
            return True
        except Exception as exc:
            log.warning("CN form input never appeared: %s", exc)
            return False

    async def _submit_search(self, page: Page, control_input) -> None:
        """Submit the search by pressing Enter on the CN input.

        Enter is the most reliable trigger on Kendo UI portals and avoids
        any strict-mode issues with multiple buttons in the DOM.
        """
        await control_input.press("Enter")
        # Wait for either a results table or a 'No Records' message.
        try:
            await page.wait_for_selector(
                "table tbody tr, text=No Records Available",
                timeout=NAV_TIMEOUT,
            )
        except Exception:
            # Fall through — caller will detect the empty/unexpected state.
            await page.wait_for_timeout(random.randint(*WAIT_AFTER_SEARCH))

    async def warmup(self) -> None:
        log.info("Starting warmup...")
        page = await self._ensure_browser()

        if self.cfg.warmup_url:
            await self._goto(page, self.cfg.warmup_url)
            await page.wait_for_timeout(random.randint(1000, 2000))

        await self._goto_cn_form(page)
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
            form_ready = await self._goto_cn_form(page)
            if not form_ready:
                log.warning("CN %s: form never loaded, skipping", cn_str)
                return "error", None

            title = await page.title()
            log.debug("Page title after nav: %s", title)

            if await page.locator("text=Cloudflare").first.is_visible():
                log.warning("Cloudflare block detected for CN %s", cn_str)
                return "blocked", None

            control_input = page.locator(CN_INPUT_SELECTOR)
            await control_input.fill(cn_str)

            await self._submit_search(page, control_input)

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
