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
XHR_CAPTURE_TIMEOUT = 25_000  # ms to collect all XHR responses after submit

# Direct URL — the CN search form is accessible without any hub navigation.
BSEARCH_URL = "https://tncab.tnsos.gov/portal/business-entity-search"

# Stealth instance — reuse across calls
_stealth = Stealth()


def _is_json_xhr(response) -> bool:
    """Return True for XHR/fetch responses that look like JSON API calls."""
    ct = response.headers.get("content-type", "")
    return "json" in ct or response.url.endswith((".json",))


class TNSOSClient:
    """Client for Tennessee SOS Business Entity Search (control-number mode)."""

    def __init__(self, cfg: TNSeedConfig):
        self.cfg = cfg
        self._playwright = None
        self._browser = None
        self._context = None
        self._page: Optional[Page] = None
        self._form_loaded: bool = False
        self._api_url_fragment: Optional[str] = None  # learned at runtime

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

        try:
            await page.locator("input").nth(1).wait_for(state="visible", timeout=5_000)
            self._form_loaded = True
            log.debug("Search form ready")
            return True
        except Exception:
            log.warning("Search form inputs not visible after load")
            return False

    async def _fill_and_submit(self, page: Page, cn_str: str) -> None:
        try:
            clear = page.locator('button:has-text("Clear"), input[value="Clear"]').first
            if await clear.is_visible():
                await clear.click()
                await page.wait_for_timeout(500)
        except Exception:
            pass

        cn_input = page.locator("input").nth(1)
        await cn_input.wait_for(state="visible", timeout=5_000)
        await cn_input.fill("")
        await cn_input.fill(cn_str)

        actual = await cn_input.input_value()
        if actual != cn_str:
            log.warning("fill() mismatch: expected %r got %r — retrying with type()", cn_str, actual)
            await cn_input.click(click_count=3)
            await cn_input.type(cn_str, delay=50)

        log.debug("CN input value confirmed: %r", await cn_input.input_value())

        search_btn = page.locator('button:has-text("Search")').first
        await search_btn.wait_for(state="visible", timeout=5_000)
        await search_btn.click()

    async def _capture_search_response(self, page: Page, cn_str: str) -> Optional[dict]:
        """
        Collect all XHR responses for XHR_CAPTURE_TIMEOUT ms after submit.
        Log every URL so we can identify the real API endpoint.
        Return the first payload that has a 'Data' or 'Total' key, or None.
        """
        captured: list[dict] = []
        seen_urls: list[str] = []

        async def on_response(response):
            url = response.url
            status = response.status
            ct = response.headers.get("content-type", "")
            # Log every non-asset response
            if not any(ext in url for ext in (".js", ".css", ".png", ".ico", ".woff")):
                log.warning("XHR: status=%s ct=%r url=%s", status, ct[:40], url)
            if "json" not in ct:
                return
            try:
                payload = await response.json()
                seen_urls.append(url)
                log.warning("JSON response from %s — keys: %s", url, list(payload.keys()) if isinstance(payload, dict) else type(payload))
                if isinstance(payload, dict) and ("Data" in payload or "Total" in payload):
                    captured.append(payload)
                    # Learn the fragment for future calls
                    if self._api_url_fragment is None:
                        # Extract last path segment as the fragment
                        fragment = url.rstrip("/").split("/")[-1].split("?")[0]
                        if fragment:
                            self._api_url_fragment = fragment
                            log.info("Learned API URL fragment: %r", fragment)
            except Exception as exc:
                log.debug("Could not parse JSON from %s: %s", url, exc)

        page.on("response", on_response)
        try:
            await self._fill_and_submit(page, cn_str)
            # Wait for responses to arrive
            await page.wait_for_timeout(XHR_CAPTURE_TIMEOUT)
        finally:
            page.remove_listener("response", on_response)

        if not captured:
            log.warning("CN %s: no JSON response with Data/Total keys captured. All JSON URLs: %s", cn_str, seen_urls)
            return None

        return captured[0]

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

            payload = await self._capture_search_response(page, cn_str)

            if payload is None:
                return "error", None

            log.debug("CN %s payload: %s", cn_str, str(payload)[:300])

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
