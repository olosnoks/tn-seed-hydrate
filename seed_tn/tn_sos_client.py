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

# The "No Records Available" text is present in the DOM on initial page load
# (inside a hidden Kendo placeholder row). We must NEVER check it before the
# Kendo loading overlay has appeared+cleared, and must always check for real
# data rows first — a found row takes priority over any no-records text.
NO_RECORDS_TEXT = "No records available"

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
        self._submitted: bool = False    # tracks whether a search was submitted this cycle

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
        """
        Close a visible k-window by any means. Call only AFTER reading its text.
        """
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

            # Unknown modal — log it, dismiss, treat as error
            await self._dump_page_state(page, label="modal-unknown")
            await self._dismiss_modal(page)
            return "error"

        except Exception as exc:
            log.warning("_check_kendo_modal error: %s", exc)
            return None

    async def _load_search_form(self, page: Page) -> bool:
        """
        Navigate to the Business Entity Search form ONCE per session.
        On subsequent calls, just confirm the CN input is still visible.
        Re-navigate only if the input is gone.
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
        """
        Fill the CN input using Playwright's fill() which drives the framework-level
        ControlValueAccessor that Angular ReactiveFormsModule registers on inputs.
        """
        try:
            await cn_input.wait_for(state="visible", timeout=3_000)
        except Exception:
            pass

        await cn_input.fill(cn_str)

        actual = await cn_input.input_value()
        if actual != cn_str:
            log.warning("fill() value mismatch: expected %r got %r — retrying with type()", cn_str, actual)
            await cn_input.click(click_count=3)
            await cn_input.type(cn_str, delay=50)
        else:
            log.debug("CN input filled: %r confirmed", cn_str)

    async def _submit_and_wait(self, page: Page, cn_input) -> bool:
        """Submit the search and wait for Kendo to finish loading.

        Returns True if the Kendo loading overlay appeared (confirming a real
        XHR was triggered), False if none of the submit attempts produced one.

        Submit strategy (three attempts, first success wins):
          1. Invoke the button's DoSearch_ onclick handler via page.evaluate()
          2. Press Enter on the focused CN input
          3. force-click the Search button
        """
        await page.wait_for_timeout(800)

        submitted = False

        # Attempt 1: call DoSearch_ directly via the button's onclick attribute.
        try:
            called = await page.evaluate(
                """
                () => {
                    const btn = document.querySelector('button[id^="Search_"]');
                    if (!btn) return false;
                    const match = (btn.getAttribute('onclick') || '').match(/DoSearch_(\\w+)/);
                    if (!match) return false;
                    const fn = window['DoSearch_' + match[1]];
                    if (typeof fn !== 'function') return false;
                    fn();
                    return true;
                }
                """
            )
            if called:
                submitted = True
                log.debug("Submitted via DoSearch_ evaluate()")
            else:
                log.warning("DoSearch_ evaluate returned false — button or handler not found")
        except Exception as exc:
            log.warning("DoSearch_ evaluate failed: %s", exc)

        # Attempt 2: press Enter on the CN input.
        if not submitted:
            try:
                await cn_input.focus()
                await cn_input.press("Enter")
                submitted = True
                log.debug("Submitted via Enter key")
            except Exception as exc:
                log.warning("Enter-key submit failed: %s", exc)

        # Attempt 3: force-click the Search button.
        if not submitted:
            try:
                search_btn = page.locator('button[id^="Search_"]').first
                await search_btn.click(force=True, timeout=10_000)
                submitted = True
                log.debug("Submitted via force-click on Search button")
            except Exception as exc:
                log.warning("Force-click submit also failed: %s", exc)

        if not submitted:
            log.error("All submit attempts failed — cannot proceed")
            return False

        # Wait for the Kendo loading overlay to appear then clear.
        # If it never appears within 3s the XHR may have fired synchronously
        # (or the submit silently failed); fall through to the settle poll.
        loading_appeared = False
        try:
            await page.locator(KENDO_LOADING).first.wait_for(state="visible", timeout=3_000)
            loading_appeared = True
            log.debug("Kendo loading overlay appeared")
        except Exception:
            pass

        if loading_appeared:
            try:
                await page.locator(KENDO_LOADING).first.wait_for(state="hidden", timeout=FORM_TIMEOUT)
                log.debug("Kendo loading overlay cleared")
            except Exception:
                log.warning("Kendo loading overlay never cleared — proceeding anyway")
        else:
            log.warning("Kendo loading overlay never appeared — submit may not have fired")
            await page.wait_for_timeout(random.randint(*WAIT_AFTER_SEARCH))

        return loading_appeared

    async def _row_has_data(self, row) -> bool:
        return await row.locator("td").count() >= ROW_MIN_CELLS

    async def _wait_for_grid_settle(
        self,
        page: Page,
        cn_str: str,
        cn_input,
        loading_appeared: bool,
    ) -> str:
        """
        Poll until the Kendo grid reaches a definitive state. Returns:
          "found"     – a data row with >= ROW_MIN_CELLS tds is present
          "not_found" – grid shows no-records state after a confirmed XHR
          "error"     – modal with unrecognised text appeared, or submit failed
          "timeout"   – poll loop expired without a definitive state

        IMPORTANT: data rows are checked BEFORE the "No Records Available" text.
        That placeholder text exists in the DOM on page load and must never be
        trusted until we have confirmed a real search XHR completed.
        """
        MAX_HELP_RETRIES = 2
        help_retries = 0

        # If the Kendo overlay never appeared the submit likely didn't fire.
        # Return error immediately instead of misreading the blank initial grid.
        if not loading_appeared:
            log.warning("CN %s: submit produced no Kendo overlay — treating as error", cn_str)
            await self._dump_page_state(page, label=f"cn-{cn_str}-no-overlay")
            return "error"

        deadline = asyncio.get_event_loop().time() + GRID_SETTLE_TIMEOUT / 1000
        while asyncio.get_event_loop().time() < deadline:
            modal_result = await self._check_kendo_modal(page)

            if modal_result == "help":
                if help_retries >= MAX_HELP_RETRIES:
                    log.warning("CN %s: help modal appeared %d times — giving up", cn_str, help_retries + 1)
                    return "error"
                help_retries += 1
                log.info("CN %s: re-filling and re-submitting after help modal (attempt %d)", cn_str, help_retries)
                await page.wait_for_timeout(800)
                fresh_input = await self._find_cn_input(page)
                if fresh_input is None:
                    log.warning("CN %s: CN input gone after help modal — giving up", cn_str)
                    return "error"
                await self._fill_cn_input(page, fresh_input, cn_str)
                reloading = await self._submit_and_wait(page, fresh_input)
                deadline = asyncio.get_event_loop().time() + GRID_SETTLE_TIMEOUT / 1000
                if not reloading:
                    return "error"
                continue

            if modal_result is not None:
                return modal_result

            # Check for real data rows FIRST — a found row wins over any text.
            try:
                rows = page.locator("table tbody tr")
                count = await rows.count()
                for i in range(count):
                    row = rows.nth(i)
                    if await self._row_has_data(row):
                        return "found"
            except Exception:
                pass

            # Only treat no-records text as authoritative AFTER confirming the
            # Kendo overlay already appeared+cleared (loading_appeared=True).
            try:
                no_rec = page.locator(
                    "text=No records available, .k-grid-norecords, [class*='norecords']"
                ).first
                if await no_rec.is_visible():
                    log.warning("CN %s: no-records state confirmed", cn_str)
                    await self._dump_page_state(page, label=f"cn-{cn_str}-not_found")
                    return "not_found"
            except Exception:
                pass

            await page.wait_for_timeout(GRID_SETTLE_POLL)

        log.warning("Grid did not settle within %dms — proceeding anyway", GRID_SETTLE_TIMEOUT)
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

            rows = page.locator("table tbody tr")
            found_row = None
            for i in range(await rows.count()):
                row = rows.nth(i)
                if await self._row_has_data(row):
                    found_row = row
                    break

            if found_row is None:
                log.warning("CN %s: grid_state=found but row gone on scrape", cn_str)
                await self._dump_page_state(page, label=f"cn-{cn_str}-unexpected")
                return "error", None

            cells = found_row.locator("td")
            # Col layout (confirmed from live DOM):
            #   0 = Details button
            #   1 = Control Number
            #   2 = Name
            #   3 = Other Names
            #   4 = Entity Type
            #   5 = Status
            #   6 = Formed In
            #   7 = Registration Date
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
