import asyncio
import logging
import random
from typing import Tuple, Optional, Dict

from playwright.async_api import async_playwright, Page
from playwright_stealth import stealth_async

from .config import TNSeedConfig

log = logging.getLogger(__name__)

NAV_TIMEOUT = 30_000
FORM_TIMEOUT = 45_000
WAIT_AFTER_SEARCH = (800, 1500)

PORTAL_SEARCHES_PATH = "/portal/public-searches"

# Ordered list of selectors to find the 'Business Entity Search' entry point.
# The portal is a Kendo SPA — the button may be rendered as input, button,
# anchor, div, or a custom role element.
BIZ_SEARCH_SELECTORS = [
    'input[role="button"][aria-label="Business Entity Search"]',
    'button[aria-label="Business Entity Search"]',
    '[role="button"][aria-label="Business Entity Search"]',
    'text="Business Entity Search"',
    '[title="Business Entity Search"]',
    '[data-val-tooltip="Business Entity Search"]',
]

# Ordered selectors for the Control Number text input.
CN_INPUT_SELECTORS = [
    'input[aria-label*="ontrol"]',
    'input[placeholder*="ontrol"]',
    'input[name*="ontrol"]',
    'input[id*="ontrol"]',
    'input[data-val-property-name*="ile"]',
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
            locale="en-US",
            timezone_id="America/Chicago",
        )
        self._page = await self._context.new_page()
        # Apply stealth patches to evade Cloudflare Turnstile bot detection
        await stealth_async(self._page)
        log.info("Browser ready (stealth mode active).")
        return self._page

    async def _goto(self, page: Page, url: str) -> None:
        log.debug("Navigating to %s", url)
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT)
        except Exception as exc:
            log.warning("goto(%s) raised %s — continuing", url, exc)

    async def _dump_hub_elements(self, page: Page) -> None:
        """Log all interactive elements on the hub page for selector diagnostics."""
        try:
            # Dump buttons
            buttons = await page.locator("button, input[type='button'], input[type='submit'], [role='button']").all()
            log.warning("=== HUB DIAGNOSTIC: %d button-like elements ===", len(buttons))
            for el in buttons:
                log.warning(
                    "  TAG=%s role=%s aria-label=%s title=%s text=%s",
                    await el.evaluate("e => e.tagName"),
                    await el.get_attribute("role"),
                    await el.get_attribute("aria-label"),
                    await el.get_attribute("title"),
                    (await el.inner_text())[:60].strip(),
                )
            # Dump all elements containing 'Business' in text or attributes
            biz = await page.locator("[aria-label*='Business'], [title*='Business'], [data-val-tooltip*='Business']").all()
            log.warning("=== HUB DIAGNOSTIC: %d 'Business' attribute elements ===", len(biz))
            for el in biz:
                log.warning(
                    "  TAG=%s aria-label=%s title=%s tooltip=%s text=%s",
                    await el.evaluate("e => e.tagName"),
                    await el.get_attribute("aria-label"),
                    await el.get_attribute("title"),
                    await el.get_attribute("data-val-tooltip"),
                    (await el.inner_text())[:60].strip(),
                )
        except Exception as exc:
            log.warning("Hub diagnostic dump failed: %s", exc)

    async def _click_biz_search(self, page: Page) -> bool:
        """Find and click the Business Entity Search entry point.

        Tries each known selector in order. If none work, dumps hub
        diagnostics and returns False.
        """
        for sel in BIZ_SEARCH_SELECTORS:
            loc = page.locator(sel).first
            try:
                await loc.wait_for(state="visible", timeout=3_000)
                await loc.click()
                log.info("Clicked Business Entity Search via: %s", sel)
                await page.wait_for_timeout(1500)
                return True
            except Exception:
                continue

        log.warning("Could not find Business Entity Search button — dumping hub elements:")
        await self._dump_hub_elements(page)
        return False

    async def _find_cn_input(self, page: Page):
        """Return the Control Number input locator, or None."""
        for sel in CN_INPUT_SELECTORS:
            loc = page.locator(sel).first
            try:
                await loc.wait_for(state="visible", timeout=2_000)
                log.debug("CN input matched by: %s", sel)
                return loc
            except Exception:
                continue

        # Position fallback: second visible text input (Name=0, CN=1)
        try:
            all_inputs = page.locator('input[type="text"]:visible, input:not([type]):visible')
            if await all_inputs.count() >= 2:
                log.debug("CN input: using position fallback (index 1)")
                return all_inputs.nth(1)
        except Exception:
            pass

        # Diagnostics dump
        try:
            all_inp = await page.locator("input").all()
            attrs = [
                f"type={await i.get_attribute('type')} id={await i.get_attribute('id')} "
                f"name={await i.get_attribute('name')} aria-label={await i.get_attribute('aria-label')} "
                f"placeholder={await i.get_attribute('placeholder')} role={await i.get_attribute('role')}"
                for i in all_inp
            ]
            log.warning("CN input not found. All inputs: %s", attrs)
        except Exception:
            pass

        return None

    async def _goto_cn_form(self, page: Page) -> bool:
        """Navigate the SPA to the Business Entity Search form."""
        await self._goto(page, self._portal_url)

        # Wait for the page to settle enough to find the hub buttons
        await page.wait_for_timeout(2000)

        clicked = await self._click_biz_search(page)
        if not clicked:
            return False

        cn_input = await self._find_cn_input(page)
        if cn_input is None:
            log.warning("CN input not found after opening Business Entity Search form")
            return False

        await page.wait_for_timeout(300)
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
