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

# Grid settle: how long to poll for a settled grid state (ms)
GRID_SETTLE_TIMEOUT = 15_000
GRID_SETTLE_POLL = 200

# Direct URL — the CN search form is accessible without any hub navigation.
BSEARCH_URL = "https://tncab.tnsos.gov/portal/business-entity-search"

# Selectors for the Control Number input.
CN_INPUT_SELECTORS = [
    'input[placeholder="Control Number"]',
    'input[placeholder*="ontrol"]',
    'input[aria-label*="ontrol"]',
    'input[name*="ontrol"]',
    'input[id*="ontrol"]',
]

# Kendo grid loading overlay — present while the XHR is in-flight, gone when done.
KENDO_LOADING = ".k-loading-mask, .k-grid-loading"

# Kendo modal window selectors
KENDO_WINDOW = ".k-window"
KENDO_OVERLAY = ".k-overlay"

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
        self._form_loaded: bool = False  # navigate only once per session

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

    async def _dismiss_kendo_modals(self, page: Page) -> None:
        """
        Dismiss any open Kendo modal dialogs that would block pointer events.

        The TN SOS portal occasionally pops up a k-window dialog (session
        timeout warning, cookie notice, or error popup) after XHRs. While
        open, a k-overlay div intercepts all pointer events to the rest of
        the page, causing every subsequent click to time out.

        Strategy:
          1. Check if a .k-window is visible at all — bail early if not.
          2. Try clicking standard dismiss buttons inside the window.
          3. Fall back to pressing Escape.
          4. Last resort: force-click the overlay to dismiss it.
        """
        try:
            window = page.locator(KENDO_WINDOW).first
            if not await window.is_visible():
                return

            log.warning("Kendo modal detected — attempting to dismiss")

            # Try standard close/confirm buttons first
            dismiss_selectors = [
                f"{KENDO_WINDOW} button:has-text('Close')",
                f"{KENDO_WINDOW} button:has-text('OK')",
                f"{KENDO_WINDOW} button:has-text('Cancel')",
                f"{KENDO_WINDOW} button:has-text('Dismiss')",
                f"{KENDO_WINDOW} .k-window-titlebar .k-button",
                f"{KENDO_WINDOW} .k-window-action",
            ]
            for sel in dismiss_selectors:
                try:
                    btn = page.locator(sel).first
                    if await btn.is_visible():
                        await btn.click(timeout=3_000)
                        await page.wait_for_timeout(300)
                        if not await window.is_visible():
                            log.info("Modal dismissed via button: %s", sel)
                            return
                except Exception:
                    continue

            # Try Escape key
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(500)
            if not await window.is_visible():
                log.info("Modal dismissed via Escape")
                return

            # Force-click the overlay as last resort
            try:
                overlay = page.locator(KENDO_OVERLAY).first
                if await overlay.is_visible():
                    await overlay.click(force=True, timeout=3_000)
                    await page.wait_for_timeout(300)
                    log.info("Modal dismissed via overlay force-click")
            except Exception:
                pass

            # If still visible, log and continue — the caller will handle failure
            if await window.is_visible():
                log.warning("Could not dismiss Kendo modal — proceeding anyway")
                await self._dump_page_state(page, label="modal-stuck")

        except Exception as exc:
            log.warning("_dismiss_kendo_modals error: %s", exc)

    async def _load_search_form(self, page: Page) -> bool:
        """
        Navigate to the Business Entity Search form ONCE per session.
        On subsequent calls, just confirm the CN input is still visible
        (e.g. after a Clear). Re-navigate only if the input is gone.
        """
        if self._form_loaded:
            # Fast path: just confirm the input is still there
            for sel in CN_INPUT_SELECTORS:
                try:
                    await page.locator(sel).first.wait_for(state="visible", timeout=2_000)
                    return True
                except Exception:
                    continue
            # Input gone — maybe a redirect; re-navigate
            log.warning("CN input disappeared — re-navigating")
            self._form_loaded = False

        log.debug("Navigating to %s", BSEARCH_URL)
        try:
            await page.goto(BSEARCH_URL, wait_until="networkidle", timeout=NAV_TIMEOUT)
        except Exception as exc:
            log.warning("goto raised %s — continuing", exc)

        await page.wait_for_timeout(SPA_HYDRATION_WAIT)

        for sel in CN_INPUT_SELECTORS:
            try:
                await page.locator(sel).first.wait_for(state="visible", timeout=3_000)
                log.debug("CN input visible via selector: %s", sel)
                self._form_loaded = True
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
        # Always dismiss any blocking modal before touching the form
        await self._dismiss_kendo_modals(page)
        try:
            clear_btn = page.locator('button:has-text("Clear"), input[value="Clear"]').first
            if await clear_btn.is_visible():
                await clear_btn.click()
                await page.wait_for_timeout(400)
        except Exception:
            pass

    async def _fill_cn_input(self, cn_input, cn_str: str) -> None:
        """
        Properly set value on a Kendo/Angular input.

        `page.fill()` sets the DOM value directly but does NOT dispatch
        the synthetic `input` / `change` events that Angular two-way binding
        listens to.  We must:
          1. click to focus
          2. click(click_count=3) to select-all (clears previous value)
          3. type() character-by-character — this dispatches real keystroke
             events that Angular picks up
        """
        await cn_input.click()
        await cn_input.click(click_count=3)
        await cn_input.type(cn_str, delay=40)   # 40 ms inter-key delay

    async def _submit_and_wait(self, page: Page, cn_input) -> None:
        """
        Submit the search and wait for Kendo to finish loading.
        """
        try:
            search_btn = page.locator('button:has-text("Search"), input[value="Search"]').first
            if await search_btn.is_visible():
                await search_btn.click()
            else:
                await cn_input.press("Enter")
        except Exception:
            await cn_input.press("Enter")

        # Wait for loading mask to appear (confirms XHR fired)
        loading_appeared = False
        try:
            await page.locator(KENDO_LOADING).first.wait_for(state="visible", timeout=3_000)
            loading_appeared = True
            log.debug("Kendo loading overlay appeared")
        except Exception:
            pass  # Fast response or no overlay — proceed anyway

        if loading_appeared:
            try:
                await page.locator(KENDO_LOADING).first.wait_for(state="hidden", timeout=FORM_TIMEOUT)
                log.debug("Kendo loading overlay cleared")
            except Exception:
                log.warning("Kendo loading overlay never cleared — proceeding anyway")
        else:
            # Brief fixed wait — enough for the XHR to fire and DOM to update
            await page.wait_for_timeout(random.randint(*WAIT_AFTER_SEARCH))

    async def _wait_for_grid_settle(self, page: Page) -> None:
        """
        Poll until the Kendo grid is in a definitive state:
          - At least one data row with >= 8 tds is visible, OR
          - The 'No Records Available' text is visible.

        This replaces the unreliable networkidle fallback which fires as soon
        as the XHR completes but before Angular/Kendo has finished rendering
        the result rows into the DOM.
        """
        deadline = asyncio.get_event_loop().time() + GRID_SETTLE_TIMEOUT / 1000
        while asyncio.get_event_loop().time() < deadline:
            # Dismiss any modal that may have appeared during the XHR
            await self._dismiss_kendo_modals(page)

            # Check for the empty-state sentinel first (cheapest path)
            try:
                if await page.locator("text=No Records Available").first.is_visible():
                    return
            except Exception:
                pass

            # Check for at least one rendered data row
            try:
                rows = page.locator("table tbody tr")
                count = await rows.count()
                for i in range(count):
                    row = rows.nth(i)
                    if not await row.is_visible():
                        continue
                    if await row.locator("td").count() >= 8:
                        return  # Grid has data rows — settled
            except Exception:
                pass

            await page.wait_for_timeout(GRID_SETTLE_POLL)

        log.warning("Grid did not settle within %dms — proceeding anyway", GRID_SETTLE_TIMEOUT)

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

            # Dismiss any modal before touching anything on the page
            await self._dismiss_kendo_modals(page)

            if await page.locator("text=Cloudflare").first.is_visible():
                log.warning("Cloudflare block detected for CN %s", cn_str)
                return "blocked", None

            await self._clear_form(page)

            cn_input = await self._find_cn_input(page)
            if cn_input is None:
                log.warning("CN %s: could not locate CN input", cn_str)
                return "error", None

            # Use click(click_count=3)+type so Kendo/Angular bindings fire
            await self._fill_cn_input(cn_input, cn_str)
            await self._submit_and_wait(page, cn_input)

            # Wait for the grid to reach a definitive rendered state before
            # attempting to read rows (also dismisses any modal mid-flight).
            await self._wait_for_grid_settle(page)

            if await page.locator("text=Cloudflare").first.is_visible():
                log.warning("Cloudflare block after search for CN %s", cn_str)
                return "blocked", None

            # "No Records Available" row is always in DOM — check visibility
            if await page.locator("text=No Records Available").first.is_visible():
                log.debug("CN %s not found", cn_str)
                return "not_found", None

            # A real data row has >= 8 tds; the no-data row has 1 colspan td
            rows = page.locator("table tbody tr")
            found_row = None
            for i in range(await rows.count()):
                row = rows.nth(i)
                if not await row.is_visible():
                    continue
                cells = row.locator("td")
                if await cells.count() >= 8:
                    found_row = row
                    break

            if found_row is None:
                log.warning("CN %s: no data rows found (grid still empty)", cn_str)
                await self._dump_page_state(page, label=f"cn-{cn_str}-unexpected")
                return "error", None

            cells = found_row.locator("td")
            # Column order: 0=checkbox 1=Control No. 2=Name 3=Other Names
            #               4=Entity Type 5=Status 6=Formed In 7=Registration Date
            control_number = (await cells.nth(1).inner_text()).strip()
            name           = (await cells.nth(2).inner_text()).strip()
            entity_type    = (await cells.nth(4).inner_text()).strip()
            status         = (await cells.nth(5).inner_text()).strip()
            formed_in      = (await cells.nth(6).inner_text()).strip()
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
            log.error("CN %s error: %s", cn_str, exc, exc_info=True)
            return "error", None

    async def delay(self) -> None:
        ms = random.randint(self.cfg.delay_min_ms, self.cfg.delay_max_ms)
        await asyncio.sleep(ms / 1000)
