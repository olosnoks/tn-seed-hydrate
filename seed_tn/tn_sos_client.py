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
SPA_BOOTSTRAP_WAIT = 4_000   # wait for Angular JS to finish bootstrapping the page
WAIT_AFTER_SEARCH = (800, 1500)

# How long to wait after the Kendo overlay disappears before reading rows.
# The grid re-renders asynchronously after the XHR resolves, so we give it a
# brief moment to paint before declaring not_found.
POST_OVERLAY_SETTLE_MS = 600

# Grid settle: how long to poll for a settled grid state (ms)
GRID_SETTLE_TIMEOUT = 15_000
GRID_SETTLE_POLL = 200

# Minimum number of tds (including hidden ones) that a real data row must have.
# Col layout: 0=Details btn  1=CN  2=Name  3=Other Names  4=Type  5=Status
#             6=Formed In  7=Reg Date  → 8 total
# Use 3 as a safe floor that won't match the single-cell "No Records" placeholder.
ROW_MIN_CELLS = 3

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

# Keywords that indicate a "no results" modal (case-insensitive)
NO_RESULT_KEYWORDS = ("no record", "not found", "no result", "no match", "no data", "0 result")

# Keywords that indicate an informational/help modal — safe to dismiss and retry
HELP_MODAL_KEYWORDS = ("search help", "how to use", "to use the search")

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
        self._form_loaded: bool = False

    async def close(self) -> None:
        """Cleanly shut down browser and playwright to avoid GC RuntimeError."""
        try:
            if self._page and not self._page.is_closed():
                await self._page.close()
        except Exception:
            pass
        try:
            if self._context:
                await self._context.close()
        except Exception:
            pass
        try:
            if self._browser:
                await self._browser.close()
        except Exception:
            pass
        try:
            if self._playwright:
                await self._playwright.stop()
        except Exception:
            pass
        self._page = None
        self._context = None
        self._browser = None
        self._playwright = None
        log.info("Browser closed cleanly.")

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
            snippet = await page.evaluate("() => document.documentElement.outerHTML.slice(0, 8000)")
            log.warning("=== PAGE HTML (%s) ===\n%s", label, snippet)
        except Exception as exc:
            log.warning("HTML dump failed: %s", exc)
        try:
            log.warning("Page title=%r url=%s", await page.title(), page.url)
        except Exception:
            pass

    async def _dismiss_modal(self, page: Page) -> None:
        """Close a visible k-window by any means. Call only AFTER reading its text."""
        window = page.locator(KENDO_WINDOW).first
        for sel in [
            f"{KENDO_WINDOW} button:has-text('Close')",
            f"{KENDO_WINDOW} button:has-text('OK')",
            f"{KENDO_WINDOW} button:has-text('Cancel')",
            f"{KENDO_WINDOW} .k-window-titlebar .k-button",
            f"{KENDO_WINDOW} .k-window-action",
        ]:
            try:
                btn = page.locator(sel).first
                if await btn.is_visible():
                    await btn.click(timeout=3_000)
                    await page.wait_for_timeout(300)
                    if not await window.is_visible():
                        return
            except Exception:
                continue

        await page.keyboard.press("Escape")
        await page.wait_for_timeout(400)
        if not await window.is_visible():
            return

        try:
            overlay = page.locator(KENDO_OVERLAY).first
            if await overlay.is_visible():
                await overlay.click(force=True, timeout=3_000)
                await page.wait_for_timeout(300)
        except Exception:
            pass

    async def _check_kendo_modal(self, page: Page) -> Optional[str]:
        """
        Inspect any visible Kendo modal and return a result sentinel:
          "not_found" – modal text indicates no matching records
          "help"      – modal is an informational/help popup (safe to dismiss & retry)
          "error"     – modal text is something else (server error, etc.)
          None        – no modal visible
        """
        try:
            window = page.locator(KENDO_WINDOW).first
            if not await window.is_visible():
                return None

            text = (await window.inner_text()).strip().lower()
            log.warning("Kendo modal text: %r", text[:200])

            if any(kw in text for kw in NO_RESULT_KEYWORDS):
                await self._dismiss_modal(page)
                return "not_found"

            if any(kw in text for kw in HELP_MODAL_KEYWORDS):
                log.info("Search-help modal detected — dismissing and will retry submit")
                await self._dismiss_modal(page)
                return "help"

            await self._dump_page_state(page, label="modal-unknown")
            await self._dismiss_modal(page)
            return "error"

        except Exception as exc:
            log.warning("_check_kendo_modal error: %s", exc)
            return None

    async def _load_search_form(self, page: Page) -> bool:
        """
        Navigate to the Business Entity Search form ONCE per session.
        Re-navigate only if the CN input disappears.
        """
        if self._form_loaded:
            for sel in CN_INPUT_SELECTORS:
                try:
                    await page.locator(sel).first.wait_for(state="visible", timeout=2_000)
                    return True
                except Exception:
                    continue
            log.warning("CN input disappeared — re-navigating")
            self._form_loaded = False

        log.debug("Navigating to %s", BSEARCH_URL)
        try:
            await page.goto(BSEARCH_URL, wait_until="networkidle", timeout=NAV_TIMEOUT)
        except Exception as exc:
            log.warning("goto raised %s — continuing", exc)

        await page.wait_for_timeout(SPA_BOOTSTRAP_WAIT)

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
        try:
            clear_btn = page.locator('button:has-text("Clear"), input[value="Clear"]').first
            if await clear_btn.is_visible():
                await clear_btn.click()
                await page.wait_for_timeout(800)
        except Exception:
            pass

    async def _fill_cn_input(self, page: Page, cn_input, cn_str: str) -> None:
        """Fill the CN input, falling back to type() if fill() doesn't stick."""
        try:
            await cn_input.wait_for(state="visible", timeout=3_000)
        except Exception:
            pass

        await cn_input.fill(cn_str)

        actual = await cn_input.input_value()
        if actual != cn_str:
            log.warning("fill() mismatch: expected %r got %r — retrying with type()", cn_str, actual)
            await cn_input.click(click_count=3)
            await cn_input.type(cn_str, delay=50)
        else:
            log.debug("CN input filled: %r confirmed", cn_str)

    async def _submit_and_wait(self, page: Page, cn_input) -> bool:
        """Trigger the search and wait for the Kendo loading overlay to appear AND clear.

        Returns True only when the overlay appeared AND disappeared (XHR complete).
        Returns False if submit failed or overlay never appeared.

        Submit attempts in order:
          1. btn.onclick() — calls the DoSearch_ handler directly
          2. Enter key on the CN input
          3. Normal click on the Search button
        """
        await page.wait_for_timeout(800)

        submitted = False

        # Attempt 1: invoke the button's onclick handler directly.
        try:
            called = await page.evaluate(
                """() => {
                    const btn = document.querySelector('button[id^="Search_"]');
                    if (!btn || typeof btn.onclick !== 'function') return false;
                    btn.onclick();
                    return true;
                }"""
            )
            if called:
                submitted = True
                log.debug("Submitted via btn.onclick()")
            else:
                log.warning("btn.onclick() returned false — trying fallbacks")
        except Exception as exc:
            log.warning("btn.onclick() evaluate failed: %s", exc)

        # Attempt 2: press Enter on the CN input.
        if not submitted:
            try:
                await cn_input.focus()
                await cn_input.press("Enter")
                submitted = True
                log.debug("Submitted via Enter key")
            except Exception as exc:
                log.warning("Enter-key submit failed: %s", exc)

        # Attempt 3: normal click on the Search button.
        if not submitted:
            try:
                search_btn = page.locator('button[id^="Search_"]').first
                await search_btn.click(timeout=10_000)
                submitted = True
                log.debug("Submitted via button click")
            except Exception as exc:
                log.warning("Button click submit failed: %s", exc)

        if not submitted:
            log.error("All submit attempts failed")
            return False

        # Wait for the Kendo loading overlay to appear (confirms XHR fired).
        loading_appeared = False
        try:
            await page.locator(KENDO_LOADING).first.wait_for(state="visible", timeout=5_000)
            loading_appeared = True
            log.debug("Kendo loading overlay appeared")
        except Exception:
            log.warning("Kendo loading overlay never appeared — submit may not have fired")

        if not loading_appeared:
            return False

        # Wait for overlay to clear (XHR complete).
        try:
            await page.locator(KENDO_LOADING).first.wait_for(state="hidden", timeout=FORM_TIMEOUT)
            log.debug("Kendo loading overlay cleared")
        except Exception:
            log.warning("Kendo loading overlay never cleared — proceeding anyway")

        # Give Angular/Kendo a moment to re-render rows after the XHR resolves.
        await page.wait_for_timeout(POST_OVERLAY_SETTLE_MS)

        return True

    async def _row_has_data(self, row) -> bool:
        return await row.locator("td").count() >= ROW_MIN_CELLS

    async def _find_data_row(self, page: Page):
        """Return the first tbody row with >= ROW_MIN_CELLS tds, or None."""
        try:
            rows = page.locator("table tbody tr")
            for i in range(await rows.count()):
                row = rows.nth(i)
                if await self._row_has_data(row):
                    return row
            # DEBUG — remove after diagnosis
            tbody_html = await page.evaluate(
                "() => document.querySelector('table tbody')?.innerHTML?.slice(0, 1500) ?? 'NO TBODY'"
            )
            log.warning("_find_data_row: no qualifying rows. tbody HTML: %s", tbody_html)
        except Exception:
            pass
        return None

    async def _wait_for_grid_settle(
        self,
        page: Page,
        cn_str: str,
        cn_input,
        loading_appeared: bool,
    ) -> str:
        """
        After _submit_and_wait returns True the overlay has already cleared and
        POST_OVERLAY_SETTLE_MS has elapsed, so the grid is in its final state.

        Returns:
          "found"     – a data row with >= ROW_MIN_CELLS tds is present
          "not_found" – XHR completed but no qualifying rows exist
          "error"     – unrecognised modal, or submit never fired
          "timeout"   – poll loop expired (should be rare)
        """
        MAX_HELP_RETRIES = 2
        help_retries = 0

        if not loading_appeared:
            log.warning("CN %s: XHR never fired — submit failed", cn_str)
            await self._dump_page_state(page, label=f"cn-{cn_str}-no-overlay")
            return "error"

        deadline = asyncio.get_event_loop().time() + GRID_SETTLE_TIMEOUT / 1000
        while asyncio.get_event_loop().time() < deadline:
            # Check for modals first (no-records popup, help popup, error popup).
            modal_result = await self._check_kendo_modal(page)

            if modal_result == "help":
                if help_retries >= MAX_HELP_RETRIES:
                    log.warning("CN %s: help modal appeared %d times — giving up", cn_str, help_retries + 1)
                    return "error"
                help_retries += 1
                log.info("CN %s: re-submitting after help modal (attempt %d)", cn_str, help_retries)
                await page.wait_for_timeout(800)
                fresh_input = await self._find_cn_input(page)
                if fresh_input is None:
                    return "error"
                await self._fill_cn_input(page, fresh_input, cn_str)
                reloading = await self._submit_and_wait(page, fresh_input)
                deadline = asyncio.get_event_loop().time() + GRID_SETTLE_TIMEOUT / 1000
                if not reloading:
                    return "error"
                # _submit_and_wait already waited for overlay + settle; check rows now.
                row = await self._find_data_row(page)
                return "found" if row is not None else "not_found"

            if modal_result is not None:
                return modal_result

            # No modal — read the grid directly.
            # The overlay already cleared (plus POST_OVERLAY_SETTLE_MS) before
            # we entered this method, so whatever is in the tbody is final.
            row = await self._find_data_row(page)
            if row is not None:
                return "found"

            log.debug("CN %s: no data rows after settle — not_found", cn_str)
            return "not_found"

        log.warning("Grid did not settle within %dms", GRID_SETTLE_TIMEOUT)
        await self._dump_page_state(page, label=f"cn-{cn_str}-timeout")
        return "timeout"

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
                log.warning("CN %s: could not locate CN input after clear", cn_str)
                return "error", None

            await self._fill_cn_input(page, cn_input, cn_str)
            loading_appeared = await self._submit_and_wait(page, cn_input)

            grid_state = await self._wait_for_grid_settle(page, cn_str, cn_input, loading_appeared)

            if await page.locator("text=Cloudflare").first.is_visible():
                log.warning("Cloudflare block after search for CN %s", cn_str)
                return "blocked", None

            if grid_state == "not_found":
                log.debug("CN %s not found", cn_str)
                return "not_found", None

            if grid_state in ("error", "timeout"):
                log.warning("CN %s: grid_state=%s", cn_str, grid_state)
                return "error", None

            found_row = await self._find_data_row(page)
            if found_row is None:
                log.warning("CN %s: grid_state=found but row gone on scrape", cn_str)
                await self._dump_page_state(page, label=f"cn-{cn_str}-unexpected")
                return "error", None

            cells = found_row.locator("td")
            # Col layout: 0=Details btn  1=CN  2=Name  3=Other Names
            #             4=Type  5=Status  6=Formed In  7=Reg Date
            control_number    = (await cells.nth(1).inner_text()).strip()
            name              = (await cells.nth(2).inner_text()).strip()
            entity_type       = (await cells.nth(4).inner_text()).strip()
            status            = (await cells.nth(5).inner_text()).strip()
            formed_in         = (await cells.nth(6).inner_text()).strip()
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
