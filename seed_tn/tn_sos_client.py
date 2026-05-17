import asyncio
import logging
import random
from typing import Tuple, Optional, Dict

from playwright.async_api import async_playwright, Page

from .config import TNSeedConfig

log = logging.getLogger(__name__)

NAV_TIMEOUT = 30_000    # ms
FORM_TIMEOUT = 45_000   # ms — SPA render can be slow
WAIT_AFTER_SEARCH = (800, 1500)  # ms

# Portal URLs
PORTAL_SEARCHES_PATH = "/portal/public-searches"

# Step 1: click to open the Business Entity Search form
BIZ_SEARCH_BUTTON_SELECTOR = 'input[role="button"][aria-label="Business Entity Search"]'

# Step 2: click the Control Number tab inside the form
# The portal renders search-type tabs as buttons; try common label variants.
CN_TAB_SELECTORS = [
    'input[role="button"][aria-label="Control Number"]',
    'button[aria-label="Control Number"]',
    'a[aria-label="Control Number"]',
    'text=Control Number',
]

# Step 3: the actual text input that accepts the CN value
CN_INPUT_SELECTORS = [
    'input[placeholder*="ontrol"]',      # "Control Number" placeholder
    'input[aria-label*="ontrol"]',        # aria-label containing "ontrol"
    'input[name*="ontrol"]',
    'input[id*="ontrol"]',
    'input[data-val-property-name]',      # Kendo generic fallback
]


class TNSOSClient:
    """Client for Tennessee SOS Business Entity Search (control-number mode)."""

    def __init__(self, cfg: TNSeedConfig):
        self.cfg = cfg
        self._playwright = None
        self._browser = None
        self._context = None
        self._page: Optional[Page] = None

    @property
    def _portal_url(self) -> str:
        base = self.cfg.target_url.rstrip("/")
        return base + PORTAL_SEARCHES_PATH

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
        log.debug("Navigating to %s", url)
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT)
        except Exception as exc:
            log.warning("goto(%s) raised %s — continuing", url, exc)

    async def _find_cn_input(self, page: Page):
        """Try each known selector until one returns a visible input."""
        for sel in CN_INPUT_SELECTORS:
            loc = page.locator(sel)
            try:
                await loc.first.wait_for(state="visible", timeout=3_000)
                count = await loc.count()
                if count == 1:
                    log.debug("CN input matched by: %s", sel)
                    return loc.first
                elif count > 1:
                    log.debug("CN input matched (%d) by: %s — using first", count, sel)
                    return loc.first
            except Exception:
                continue
        return None

    async def _goto_cn_form(self, page: Page) -> bool:
        """Full SPA navigation to land on the Control Number search form.

        Flow:
          1. goto /portal/public-searches
          2. click 'Business Entity Search' button
          3. click 'Control Number' tab
          4. wait for CN text input to be visible

        Returns True if the CN input is ready, False on failure.
        """
        # Step 1 — load the portal search hub
        await self._goto(page, self._portal_url)
        try:
            await page.wait_for_selector(BIZ_SEARCH_BUTTON_SELECTOR, timeout=FORM_TIMEOUT)
        except Exception as exc:
            log.warning("Portal search hub never loaded: %s", exc)
            return False

        # Step 2 — click Business Entity Search to open the form
        log.debug("Clicking Business Entity Search...")
        await page.locator(BIZ_SEARCH_BUTTON_SELECTOR).click()
        await page.wait_for_timeout(1500)  # let SPA render

        # Step 3 — click the Control Number tab (try each selector)
        clicked_tab = False
        for sel in CN_TAB_SELECTORS:
            loc = page.locator(sel)
            try:
                await loc.first.wait_for(state="visible", timeout=5_000)
                await loc.first.click()
                log.debug("Clicked CN tab via: %s", sel)
                clicked_tab = True
                await page.wait_for_timeout(1000)
                break
            except Exception:
                continue

        if not clicked_tab:
            log.warning("Could not find/click the Control Number tab; trying to proceed anyway")

        # Step 4 — wait for the CN text input
        cn_input = await self._find_cn_input(page)
        if cn_input is None:
            # Last resort: dump all visible inputs for diagnostics
            inputs = await page.locator("input:visible").all()
            attrs = []
            for inp in inputs:
                attrs.append(
                    f"id={await inp.get_attribute('id')} "
                    f"name={await inp.get_attribute('name')} "
                    f"aria-label={await inp.get_attribute('aria-label')} "
                    f"placeholder={await inp.get_attribute('placeholder')}"
                )
            log.warning("CN input not found. Visible inputs: %s", attrs)
            return False

        log.debug("CN form ready.")
        return True

    async def _submit_search(self, page: Page, control_input) -> None:
        await control_input.press("Enter")
        try:
            await page.wait_for_selector(
                "table tbody tr, text=No Records Available",
                timeout=NAV_TIMEOUT,
            )
        except Exception:
            await page.wait_for_timeout(random.randint(*WAIT_AFTER_SEARCH))

    async def warmup(self) -> None:
        log.info("Starting warmup...")
        page = await self._ensure_browser()

        if self.cfg.warmup_url:
            await self._goto(page, self.cfg.warmup_url)
            await page.wait_for_timeout(random.randint(1000, 2000))

        ready = await self._goto_cn_form(page)
        await page.mouse.move(200, 200)
        await page.mouse.move(400, 400)
        await page.wait_for_timeout(random.randint(800, 1500))
        log.info("Warmup complete. Page title: %s | Form ready: %s", await page.title(), ready)

    async def fetch_control_number(self, cn: int) -> Tuple[str, Optional[Dict]]:
        """Fetch a single control number.

        Returns (status, entity) where status is one of:
        - 'found'      -> entity dict is populated
        - 'not_found'  -> no entity exists for this CN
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

            if await page.locator("text=Cloudflare").first.is_visible():
                log.warning("Cloudflare block detected for CN %s", cn_str)
                return "blocked", None

            control_input = await self._find_cn_input(page)
            if control_input is None:
                log.warning("CN %s: could not locate CN input", cn_str)
                return "error", None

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
