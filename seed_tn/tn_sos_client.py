import asyncio
import random
from typing import Tuple, Optional, Dict

from playwright.async_api import async_playwright, Page

from .config import TNSeedConfig


class TNSOSClient:
    """Client for Tennessee SOS Business Entity Search (control-number mode).

    This implementation uses Playwright in async mode. It is intentionally
    conservative: one browser/context/page per client, sequential requests per
    chunk, jittered delays, and simple Cloudflare / "no records" detection.

    You will likely tune selectors and anti-bot behavior once you see it run
    against the live site.
    """

    def __init__(self, cfg: TNSeedConfig):
        self.cfg = cfg
        self._playwright = None
        self._browser = None
        self._context = None
        self._page: Optional[Page] = None

    async def _ensure_browser(self) -> Page:
        if self._page is not None:
            return self._page

        # Start Playwright and a Firefox browser; Chromium is more common but
        # Firefox can sometimes look a bit more "real" to certain bot checks.
        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.firefox.launch(headless=False)

        # Basic, human-ish defaults; tweak as needed.
        self._context = await self._browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:135.0) "
                "Gecko/20100101 Firefox/135.0"
            ),
            viewport={"width": 1280, "height": 720},
        )
        self._page = await self._context.new_page()
        return self._page

    async def warmup(self) -> None:
        """Perform warmup navigation and allow Cloudflare to do its thing."""
        page = await self._ensure_browser()

        # Hit the portal, then the target search page.
        if self.cfg.warmup_url:
            await page.goto(self.cfg.warmup_url, wait_until="networkidle")
            await page.wait_for_timeout(random.randint(1000, 2000))

        await page.goto(self.cfg.target_url, wait_until="networkidle")

        # Small scroll + pause to look more like a human.
        await page.mouse.move(200, 200)
        await page.mouse.move(400, 400)
        await page.wait_for_timeout(random.randint(1000, 2000))

    async def fetch_control_number(self, cn: int) -> Tuple[str, Optional[Dict]]:
        """Fetch a single control number.

        Returns (status, entity) where status is one of:
        - 'found'      -> entity dict is populated
        - 'not_found'  -> no entity exists for this control number
        - 'blocked'    -> Cloudflare / WAF block detected
        - 'error'      -> unexpected error
        """
        page = await self._ensure_browser()
        cn_str = f"{cn:09d}"

        try:
            # Always start from the search page to keep DOM expectations simple.
            await page.goto(self.cfg.target_url, wait_until="networkidle")

            # Cloudflare / access-denied quick check.
            if await page.locator("text=Cloudflare").first.is_visible():
                return "blocked", None

            # Fill the control-number input. The id is GUID-ish, but
            # data-val-property-name="Filenumber" is stable across loads.
            control_input = page.locator('input[data-val-property-name="Filenumber"]')
            await control_input.fill(cn_str)

            # Click Search.
            await page.get_by_role("button", name="Search").click()
            await page.wait_for_timeout(random.randint(800, 1500))

            # Check for Cloudflare again after the request.
            if await page.locator("text=Cloudflare").first.is_visible():
                return "blocked", None

            # Detect "No Records Available" in the results table.
            no_records = page.locator("text=No Records Available")
            if await no_records.first.is_visible():
                return "not_found", None

            # Otherwise, assume at least one row exists. For now, just parse
            # the first row of the results table without clicking Details.
            row = page.locator("table tbody tr").first
            if not await row.is_visible():
                # Unexpected shape; treat as error so the caller can log HTML.
                return "error", None

            cells = row.locator("td")

            # Based on the screenshot: [Details] | Control No. | Name |
            # Other Names Used | Entity Type | Status | Formed In | Registration Date
            control_number = (await cells.nth(1).inner_text()).strip()
            name = (await cells.nth(2).inner_text()).strip()
            entity_type = (await cells.nth(4).inner_text()).strip()
            status = (await cells.nth(5).inner_text()).strip()
            formed_in = (await cells.nth(6).inner_text()).strip()
            registration_date = (await cells.nth(7).inner_text()).strip()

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

        except Exception:
            # Let the caller log HTML / error details; classify as error.
            return "error", None

    async def delay(self) -> None:
        ms = random.randint(self.cfg.delay_min_ms, self.cfg.delay_max_ms)
        await asyncio.sleep(ms / 1000)
