import asyncio
import logging
import random
from typing import Tuple, Optional, Dict

from playwright.async_api import async_playwright, Page
from playwright_stealth import Stealth

from .config import TNSeedConfig

log = logging.getLogger(__name__)

NAV_TIMEOUT = 45_000
FORM_TIMEOUT = 30_000
SPA_HYDRATION_WAIT = 3_000
WAIT_AFTER_SEARCH = (800, 1500)

# Direct URL — the CN search form is accessible without any hub navigation.
BIZ_SEARCH_URL = "https://tncab.tnsos.gov/portal/business-entity-search"

# Selectors for the Control Number input.
CN_INPUT_SELECTORS = [
    'input[placeholder="Control Number"]',
    'input[placeholder*="ontrol"]',
    'input[aria-label*="ontrol"]',
    'input[name*="ontrol"]',
    'input[id*="ontrol"]',
]

# Kendo grid loading overlay — present while the XHR is in-flight, gone when done.
# We wait for it to appear (search started) then disappear (results ready).
KENDO_LOADING = ".k-loading-mask, .k-grid-loading"

# Stealth instance — reuse across calls
_stealth = Stealth()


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
            locale="en-US",
            timezone_id="America/Chicago",
        )
        await _stealth.apply_stealth_async(self._context)
        self._page = await self._context.new_page()
        log.info("Browser ready (stealth mode active).")
        return self._page

    async def _dump_page_state(self, page: Page, label: str = "diagnostic") -> None:
        """Save screenshot + HTML snippet for debugging."""
        try:
            path = f"/tmp/tn_sos_{label}.png"
            await page.screenshot(path=path, full_page=False)
            log.warning("Screenshot saved to %s", path)
        except Exception as exc:
            log.warning("Screenshot failed: %s", exc)
        try:
            snippet = await page.evaluate("() => document.documentElement.outerHTML.slice(0, 3000)")
            log.warning("=== PAGE HTML (%s) ===\n%s", label, snippet)
        except Exception as exc:
            log.warning("HTML dump failed: %s", exc)
        try:
            log.warning("Page title=%r url=%s", await page.title(), page.url)
        except Exception:
            pass

    async def _load_search_form(self, page: Page) -> bool:
        """
        Navigate directly to the Business Entity Search form and wait for
        the Control Number input to be visible.
        """
        log.debug("Navigating to %s", BIZ_SEARCH_URL)
        try:
            await page.goto(BIZ_SEARCH_URL, wait_until="networkidle", timeout=NAV_TIMEOUT)
        except Exception as exc:
            log.warning("goto raised %s — continuing", exc)

        await page.wait_for_timeout(SPA_HYDRATION_WAIT)

        for sel in CN_INPUT_SELECTORS:
            try:
                await page.locator(sel).first.wait_for(state="visible", timeout=3_000)
                log.debug("CN input visible via selector: %s", sel)
                return True
            except Exception:
                continue

        log.warning("CN input not found after loading form")
        await self._dump_page_state(page, label="form-load-fail")
        return False

    async def _find_cn_input(self, page: Page):
        """Return the Control Number input locator, or None."""
        for sel in CN_INPUT_SELECTORS:
            loc = page.locator(sel).first
            try:
                await loc.wait_for(state="visible", timeout=2_000)
                return loc
            except Exception:
                continue

        try:
            all_inp = await page.locator("input").all()
            attrs = [
                f"placeholder={await i.get_attribute('placeholder')} "
                f"aria-label={await i.get_attribute('aria-label')} "
                f"name={await i.get_attribute('name')} id={await i.get_attribute('id')}"
                for i in all_inp
            ]
            log.warning("CN input not found. All inputs: %s", attrs)
        except Exception:
            pass
        return None

    async def _clear_form(self, page: Page) -> None:
        """Click the Clear button to reset the form between searches."""
        try:
            clear_btn = page.locator('button:has-text("Clear"), input[value="Clear"]').first
            if await clear_btn.is_visible():
                await clear_btn.click()
                await page.wait_for_timeout(300)
        except Exception:
            pass

    async def _submit_and_wait(self, page: Page, cn_input) -> None:
        """
        Submit the search and wait for Kendo to finish loading.

        Strategy:
          1. Click Search (or press Enter)
          2. Wait up to 2 s for the Kendo loading overlay to appear
             (fast grids may skip this — that’s fine, we just continue)
          3. Wait for the loading overlay to disappear — this is when
             results (or "No Records Available") are actually in the DOM
          4. Hard fallback: if no overlay ever showed, wait for networkidle
        """
        try:
            search_btn = page.locator('button:has-text("Search"), input[value="Search"]').first
            if await search_btn.is_visible():
                await search_btn.click()
            else:
                await cn_input.press("Enter")
        except Exception:
            await cn_input.press("Enter")

        # Step 2: wait for loading mask to appear (confirms the XHR fired)
        loading_appeared = False
        try:
            await page.locator(KENDO_LOADING).first.wait_for(state="visible", timeout=2_000)
            loading_appeared = True
            log.debug("Kendo loading overlay appeared")
        except Exception:
            pass  # Fast response or no overlay — proceed anyway

        if loading_appeared:
            # Step 3: wait for it to go away — results are ready
            try:
                await page.locator(KENDO_LOADING).first.wait_for(state="hidden", timeout=FORM_TIMEOUT)
                log.debug("Kendo loading overlay cleared")
            except Exception:
                log.warning("Kendo loading overlay never cleared — proceeding anyway")
        else:
            # Step 4: fallback — brief networkidle wait
            try:
                await page.wait_for_load_state("networkidle", timeout=10_000)
            except Exception:
                await page.wait_for_timeout(random.randint(*WAIT_AFTER_SEARCH))

    async def warmup(self) -> None:
        log.info("Starting warmup...")
        page = await self._ensure_browser()
        ready = await self._load_search_form(page)
        await page.mouse.move(200, 200)
        await page.mouse.move(400, 400)
        await page.wait_for_timeout(random.randint(800, 1500))
        log.info("Warmup complete. Page title: %s | Form ready: %s", await page.title(), ready)

    async def fetch_control_number(self, cn: int) -> Tuple[str, Optional[Dict]]:
        page = await self._ensure_browser()
        cn_str = f"{cn:09d}"
        log.info("Fetching CN %s", cn_str)

        try:
            form_ready = await self._load_search_form(page)
            if not form_ready:
                log.warning("CN %s: form never loaded, skipping", cn_str)
                return "error", None

            if await page.locator("text=Cloudflare").first.is_visible():
                log.warning("Cloudflare block detected for CN %s", cn_str)
                return "blocked", None

            await self._clear_form(page)
            cn_input = await self._find_cn_input(page)
            if cn_input is None:
                log.warning("CN %s: could not locate CN input", cn_str)
                return "error", None

            await cn_input.fill(cn_str)
            await self._submit_and_wait(page, cn_input)

            if await page.locator("text=Cloudflare").first.is_visible():
                log.warning("Cloudflare block after search for CN %s", cn_str)
                return "blocked", None

            # Check no-results FIRST — this row is always in the DOM;
            # we need to confirm it’s visible (i.e. Kendo is showing it).
            if await page.locator("text=No Records Available").first.is_visible():
                log.debug("CN %s not found", cn_str)
                return "not_found", None

            # Look for a real data row — one that has a td with actual text content
            row = page.locator("table tbody tr").first
            if not await row.is_visible():
                log.warning("CN %s: grid has no visible rows after search", cn_str)
                await self._dump_page_state(page, label=f"cn-{cn_str}-unexpected")
                return "error", None

            cells = row.locator("td")
            cell_count = await cells.count()
            if cell_count < 8:
                log.warning("CN %s: only %d cells in row (expected 8+), dumping", cn_str, cell_count)
                await self._dump_page_state(page, label=f"cn-{cn_str}-cols")
                return "error", None

            # Column order: 0=checkbox 1=Control No. 2=Name 3=Other Names
            #               4=Entity Type 5=Status 6=Formed In 7=Registration Date
            control_number = (await cells.nth(1).inner_text()).strip()
            name = (await cells.nth(2).inner_text()).strip()
            entity_type = (await cells.nth(4).inner_text()).strip()
            status = (await cells.nth(5).inner_text()).strip()
            formed_in = (await cells.nth(6).inner_text()).strip()
            registration_date = (await cells.nth(7).inner_text()).strip()

            log.info("CN %s FOUND: %s", cn_str, name)

            return "found", {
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

        except Exception as exc:
            log.error("CN %s error: %s", cn_str, exc)
            return "error", None

    async def delay(self) -> None:
        ms = random.randint(self.cfg.delay_min_ms, self.cfg.delay_max_ms)
        await asyncio.sleep(ms / 1000)
