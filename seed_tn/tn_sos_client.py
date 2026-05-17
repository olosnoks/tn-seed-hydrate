import asyncio
import logging
import random
from typing import Tuple, Optional, Dict

from playwright.async_api import async_playwright, Page

from .config import TNSeedConfig

log = logging.getLogger(__name__)

NAV_TIMEOUT = 30_000    # ms
FORM_TIMEOUT = 45_000   # ms
WAIT_AFTER_SEARCH = (800, 1500)  # ms

PORTAL_SEARCHES_PATH = "/portal/public-searches"

# Clicks this button to open the Business Entity Search form
BIZ_SEARCH_BUTTON_SELECTOR = 'input[role="button"][aria-label="Business Entity Search"]'

# Ordered list of selectors to find the Control Number input.
# The form has two visible inputs: one for Name, one for Control Number.
# We try the most specific selectors first and fall back to position-based.
CN_INPUT_SELECTORS = [
    'input[aria-label*="ontrol"]',
    'input[placeholder*="ontrol"]',
    'input[name*="ontrol"], input[id*="ontrol"]',
    'input[data-val-property-name*="ile"]',   # Kendo: "Filenumber"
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
        return self.cfg.target_url.rstrip("/") + PORTAL_SEARCHES_PATH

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
        """Return the first visible Control Number input, or None.

        Tries specific selectors first, then falls back to inspecting all
        visible text inputs and picking the second one (Name is first,
        Control Number is second in the two-field form).
        """
        for sel in CN_INPUT_SELECTORS:
            loc = page.locator(sel).first
            try:
                await loc.wait_for(state="visible", timeout=2_000)
                log.debug("CN input matched by: %s", sel)
                return loc
            except Exception:
                continue

        # Position-based fallback: grab all visible text inputs, CN is index 1
        try:
            all_inputs = page.locator('input[type="text"]:visible, input:not([type]):visible')
            count = await all_inputs.count()
            log.debug("Position fallback: %d visible text inputs found", count)
            if count >= 2:
                log.debug("Using input at index 1 (second field) as CN input")
                return all_inputs.nth(1)
        except Exception as exc:
            log.warning("Position fallback failed: %s", exc)

        # Diagnostics dump
        try:
            all_inp = await page.locator("input").all()
            attrs = []
            for inp in all_inp:
                attrs.append(
                    f"type={await inp.get_attribute('type')} "
                    f"id={await inp.get_attribute('id')} "
                    f"name={await inp.get_attribute('name')} "
                    f"aria-label={await inp.get_attribute('aria-label')} "
                    f"placeholder={await inp.get_attribute('placeholder')} "
                    f"role={await inp.get_attribute('role')}"
                )
            log.warning("CN input not found. All inputs on page: %s", attrs)
        except Exception:
            pass

        return None

    async def _goto_cn_form(self, page: Page) -> bool:
        """Navigate the SPA to the Business Entity Search form.

        Flow:
          1. goto /portal/public-searches
          2. click 'Business Entity Search' to render the two-field form
          3. wait for the Control Number input to be visible

        Returns True if the CN input is ready, False on failure.
        """
        await self._goto(page, self._portal_url)

        try:
            await page.wait_for_selector(BIZ_SEARCH_BUTTON_SELECTOR, timeout=FORM_TIMEOUT)
        except Exception as exc:
            log.warning("Portal hub never loaded: %s", exc)
            return False

        log.debug("Clicking 'Business Entity Search'...")
        await page.locator(BIZ_SEARCH_BUTTON_SELECTOR).click()

        # Wait for the form to render (SPA — no page reload)
        await page.wait_for_timeout(1500)

        cn_input = await self._find_cn_input(page)
        if cn_input is None:
            log.warning("CN input not found after opening form")
            return False

        # Brief settle for any remaining Kendo animation
        await page.wait_for_timeout(300)
        return True

    async def _submit_search(self, page: Page, control_input) -> None:
        """Submit by pressing Enter on the CN input and waiting for results."""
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
