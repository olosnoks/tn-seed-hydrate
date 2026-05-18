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
XHR_WAIT_MS = 12_000

BSEARCH_URL = "https://tncab.tnsos.gov/portal/business-entity-search"

_stealth = Stealth()


class TNSOSClient:
    """Client for Tennessee SOS Business Entity Search (control-number mode).

    Flow per CN:
      1. Attach XHR response listener FIRST (before any interaction)
      2. Dismiss any open Kendo help/modal window via JS
      3. Fill input[1] (Control No.) with the zero-padded CN
      4. Invoke the Search button's onclick handler directly via JS
      5. Wait up to XHR_WAIT_MS for a JSON response with Data/Total keys
      6. Parse Data[0] from the captured payload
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
        """Force-close any open Kendo window via JS, then fall back to UI clicks."""
        try:
            closed = await page.evaluate("""
                () => {
                    let count = 0;
                    document.querySelectorAll('.k-window').forEach(w => {
                        const widget = window.kendo && kendo.widgetInstance(w);
                        if (widget && widget.close) { widget.close(); count++; }
                        else { w.remove(); count++; }
                    });
                    const overlay = document.querySelector('.k-overlay');
                    if (overlay) overlay.remove();
                    return count;
                }
            """)
            if closed:
                log.info("Dismissed %d Kendo window(s) via JS", closed)
                await page.wait_for_timeout(300)
                return
        except Exception as exc:
            log.debug("JS modal dismiss failed: %s", exc)

        try:
            window = page.locator(".k-window").first
            if not await window.is_visible():
                return
            log.info("Modal still visible — trying UI dismiss")
            for sel in [".k-window .k-window-titlebar .k-button", ".k-window .k-window-action"]:
                try:
                    btn = page.locator(sel).first
                    if await btn.is_visible():
                        await btn.click(timeout=2_000)
                        await page.wait_for_timeout(300)
                        if not await window.is_visible():
                            return
                except Exception:
                    continue
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(300)
        except Exception as exc:
            log.debug("UI modal dismiss failed: %s", exc)

    # ------------------------------------------------------------------
    # Form helpers
    # ------------------------------------------------------------------

    async def _load_search_form(self, page: Page) -> bool:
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
        """Fill Control No. input and trigger search via JS onclick (skips visibility)."""
        await self._dismiss_any_modal(page)

        # Best-effort clear via Clear_ button
        try:
            await page.evaluate("""
                () => {
                    const btn = document.querySelector('[id^="Clear_"]');
                    if (btn && btn.onclick) btn.onclick();
                }
            """)
            await page.wait_for_timeout(300)
        except Exception:
            pass

        # Fill Control No. (second input on the page)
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

        # Invoke the Search button's onclick directly — bypasses visibility/overlay
        triggered = await page.evaluate("""
            () => {
                const btn = document.querySelector('[id^="Search_"]');
                if (!btn) return 'no_button';
                if (typeof btn.onclick === 'function') {
                    btn.onclick();
                    return 'onclick';
                }
                const attr = btn.getAttribute('onclick') || '';
                const match = attr.match(/window\\["([^"]+)"\\]/);
                if (match && typeof window[match[1]] === 'function') {
                    window[match[1]]();
                    return 'window_fn:' + match[1];
                }
                btn.click();
                return 'click';
            }
        """)
        log.debug("Search triggered via: %s", triggered)

    # ------------------------------------------------------------------
    # XHR capture
    # ------------------------------------------------------------------

    async def _capture_search_response(self, page: Page, cn_str: str) -> Optional[dict]:
        captured: list[dict] = []

        async def on_response(response):
            url = response.url
            ct = response.headers.get("content-type", "")
            status = response.status

            # Log every non-asset response for diagnostics
            if not any(url.endswith(ext) for ext in (".js", ".css", ".png", ".woff2", ".ico")):
                log.debug("XHR: status=%d ct=%r url=%s", status, ct, url)

            # Try to parse JSON from any non-binary, non-html response
            if status != 200:
                return
            skip_types = ("text/html", "text/css", "image/", "font/", "application/javascript")
            if any(s in ct for s in skip_types):
                return

            try:
                payload = await response.json()
                if isinstance(payload, dict) and ("Data" in payload or "Total" in payload):
                    log.info("Captured Data/Total JSON from %s", url)
                    captured.append(payload)
                else:
                    log.debug("JSON response (no Data/Total): %s — keys: %s", url,
                               list(payload.keys()) if isinstance(payload, dict) else type(payload).__name__)
            except Exception:
                pass

        # Attach BEFORE submitting to avoid race condition
        page.on("response", on_response)
        try:
            await self._fill_and_submit(page, cn_str)
            deadline = asyncio.get_event_loop().time() + XHR_WAIT_MS / 1000
            while not captured and asyncio.get_event_loop().time() < deadline:
                await page.wait_for_timeout(200)
        finally:
            page.remove_listener("response", on_response)

        if not captured:
            log.warning("CN %s: no Data/Total JSON captured within %dms", cn_str, XHR_WAIT_MS)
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
