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
SPA_BOOTSTRAP_WAIT = 4_000
XHR_WAIT_MS = 8_000   # ms to wait for JSON response after submit

BSEARCH_URL = "https://tncab.tnsos.gov/portal/business-entity-search"

_stealth = Stealth()


class TNSOSClient:
    """Client for Tennessee SOS Business Entity Search (control-number mode).

    Flow per CN:
      1. Dismiss any open Kendo help/modal window
      2. Fill input[1] (Control No.) with the zero-padded CN
      3. Click the real Search button  (id starts with 'Search_')
      4. Collect the JSON XHR response via a page 'response' listener
      5. Parse Data[0] from the confirmed payload shape
    """

    def __init__(self, cfg: TNSeedConfig):
        self.cfg = cfg
        self._playwright = None
        self._browser = None
        self._context = None
        self._page: Optional[Page] = None
        self._form_loaded: bool = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def close(self) -> None:
        for attr in ("_page", "_context", "_browser", "_playwright"):
            obj = getattr(self, attr)
            if obj is None:
                continue
            try:
                if attr == "_page" and not obj.is_closed():
                    await obj.close()
                elif attr == "_playwright":
                    await obj.stop()
                else:
                    await obj.close()
            except Exception:
                pass
            setattr(self, attr, None)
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

    # ------------------------------------------------------------------
    # Modal handling
    # ------------------------------------------------------------------

    async def _dismiss_any_modal(self, page: Page) -> None:
        """Close any open Kendo window (help popup, error dialog, etc.)."""
        try:
            window = page.locator(".k-window").first
            if not await window.is_visible():
                return
            log.info("Modal detected — dismissing before search")
            # Try close button inside the window titlebar first
            for sel in [
                ".k-window .k-window-titlebar .k-button",
                ".k-window .k-window-action",
                ".k-window button:has-text('Close')",
                ".k-window button:has-text('OK')",
            ]:
                try:
                    btn = page.locator(sel).first
                    if await btn.is_visible():
                        await btn.click(timeout=3_000)
                        await page.wait_for_timeout(400)
                        if not await window.is_visible():
                            log.info("Modal dismissed via %s", sel)
                            return
                except Exception:
                    continue
            # Fallback: Escape key
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(400)
            if not await window.is_visible():
                log.info("Modal dismissed via Escape")
                return
            # Last resort: force-click the overlay
            try:
                overlay = page.locator(".k-overlay").first
                if await overlay.is_visible():
                    await overlay.click(force=True, timeout=2_000)
                    await page.wait_for_timeout(400)
            except Exception:
                pass
        except Exception as exc:
            log.debug("_dismiss_any_modal: %s", exc)

    # ------------------------------------------------------------------
    # Form helpers
    # ------------------------------------------------------------------

    async def _load_search_form(self, page: Page) -> bool:
        """Navigate to the search page once; re-navigate only if the form disappears."""
        if self._form_loaded:
            try:
                await page.locator("input").nth(1).wait_for(state="visible", timeout=2_000)
                return True
            except Exception:
                log.warning("Form inputs gone — re-navigating")
                self._form_loaded = False

        log.debug("Navigating to %s", BSEARCH_URL)
        try:
            await page.goto(BSEARCH_URL, wait_until="networkidle", timeout=NAV_TIMEOUT)
        except Exception as exc:
            log.warning("goto raised %s — continuing", exc)

        await page.wait_for_timeout(SPA_BOOTSTRAP_WAIT)

        # Dismiss any help modal that auto-opens on first visit
        await self._dismiss_any_modal(page)

        try:
            await page.locator("input").nth(1).wait_for(state="visible", timeout=5_000)
            self._form_loaded = True
            log.debug("Search form ready")
            return True
        except Exception:
            log.warning("Search form inputs not visible after load")
            return False

    async def _fill_and_submit(self, page: Page, cn_str: str) -> None:
        """Dismiss any modal, fill Control No. input, click the real Search button."""
        await self._dismiss_any_modal(page)

        # Clear button (best-effort)
        try:
            clear = page.locator('[id^="Clear_"]').first
            if await clear.is_visible():
                await clear.click(timeout=3_000)
                await page.wait_for_timeout(400)
        except Exception:
            pass

        # input[1] = Control No. field (input[0] = Business Name)
        cn_input = page.locator("input").nth(1)
        await cn_input.wait_for(state="visible", timeout=5_000)
        await cn_input.fill("")
        await cn_input.fill(cn_str)

        actual = await cn_input.input_value()
        if actual != cn_str:
            log.warning("fill() mismatch: expected %r got %r — retrying with type()", cn_str, actual)
            await cn_input.click(click_count=3)
            await cn_input.type(cn_str, delay=50)

        log.debug("CN input confirmed: %r", await cn_input.input_value())

        # The real Search button has id starting with 'Search_'
        search_btn = page.locator('[id^="Search_"]').first
        await search_btn.wait_for(state="visible", timeout=5_000)
        await search_btn.click()
        log.debug("Search button clicked")

    # ------------------------------------------------------------------
    # XHR capture
    # ------------------------------------------------------------------

    async def _capture_search_response(self, page: Page, cn_str: str) -> Optional[dict]:
        """Attach response listener, submit, wait XHR_WAIT_MS, return first Data/Total payload."""
        captured: list[dict] = []

        async def on_response(response):
            ct = response.headers.get("content-type", "")
            if "json" not in ct:
                return
            try:
                payload = await response.json()
                if isinstance(payload, dict) and ("Data" in payload or "Total" in payload):
                    log.debug("Captured API response from %s", response.url)
                    captured.append(payload)
            except Exception:
                pass

        page.on("response", on_response)
        try:
            await self._fill_and_submit(page, cn_str)
            # Poll until we have a result or timeout
            deadline = asyncio.get_event_loop().time() + XHR_WAIT_MS / 1000
            while not captured and asyncio.get_event_loop().time() < deadline:
                await page.wait_for_timeout(200)
        finally:
            page.remove_listener("response", on_response)

        if not captured:
            log.warning("CN %s: no Data/Total JSON response captured within %dms", cn_str, XHR_WAIT_MS)
            return None

        return captured[0]

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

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
                log.warning("CN %s: form never loaded", cn_str)
                return "error", None

            if await page.locator("text=Cloudflare").first.is_visible():
                log.warning("Cloudflare block for CN %s", cn_str)
                return "blocked", None

            payload = await self._capture_search_response(page, cn_str)

            if payload is None:
                return "error", None

            total = payload.get("Total", 0)
            if total == 0 or not payload.get("Data"):
                log.debug("CN %s not found (Total=0)", cn_str)
                return "not_found", None

            rec = payload["Data"][0]
            raw_date = rec.get("RegistrationDate") or ""
            reg_date = raw_date[:10] if raw_date else None

            log.info("CN %s FOUND: %s", cn_str, rec.get("DisplayName"))

            return "found", {
                "control_number": rec.get("FileNumber") or cn_str,
                "name": rec.get("DisplayName") or "",
                "status": rec.get("Status") or "",
                "entity_type": rec.get("EntityType") or "",
                "formed_in": rec.get("StateName") or rec.get("StateCode") or "",
                "registration_date": reg_date,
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
