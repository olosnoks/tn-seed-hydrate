import asyncio
import random
from typing import Tuple, Optional, Dict

from .config import TNSeedConfig


class TNSOSClient:
    """Thin client responsible for talking to the TN SOS Business Entity Search.

    This is intentionally minimal: it owns the browser/session lifecycle and knows
    how to submit a control-number search and interpret the result shape. The
    seed orchestration lives in main.py / control_queue.py.
    """

    def __init__(self, cfg: TNSeedConfig):
        self.cfg = cfg
        # TODO: initialize Playwright / Camoufox browser and session pool here
        # e.g., start one browser per container and reuse a single context/page
        # for the whole chunk, or a small pool if you want parallel tabs.

    async def warmup(self) -> None:
        """Perform any warmup navigation (portal landing, cookies, etc.).

        Called once per chunk before individual control-number searches. Keep it
        fast and idempotent.
        """
        # TODO: open self.cfg.warmup_url and then navigate to self.cfg.target_url
        return None

    async def fetch_control_number(self, cn: int) -> Tuple[str, Optional[Dict]]:
        """Fetch a single control number.

        Returns (status, entity) where status is one of:
        - 'found'      -> entity dict is populated
        - 'not_found'  -> no entity exists for this control number
        - 'blocked'    -> WAF / captcha / unexpected access-denied page
        - 'error'      -> transient error, HTML captured by diagnostics

        The entity dict must be compatible with db.upsert_entity().
        """
        # The TN SOS UI expects a 9-digit, zero-padded string, e.g. 002039656.
        cn_str = f"{cn:09d}"

        # TODO: implement real scraping logic:
        #  - go to self.cfg.target_url
        #  - fill the control-number input with cn_str
        #  - click Search
        #  - detect result vs "No records available" vs block
        #  - if found, click Details (if necessary) and normalize fields into
        #    an entity dict like:
        #    {
        #        "control_number": cn_str,
        #        "name": ...,
        #        "status": ...,
        #        "entity_type": ...,
        #        "formed_in": ...,
        #        "registration_date": ...,
        #        "principal_address": ...,
        #        "mailing_address": ...,
        #        "registered_agent_name": ...,
        #        "registered_agent_address": ...,
        #        "raw_source_url": current_page_url,
        #    }

        # For now, return a stub so the rest of the pipeline can be tested.
        return "not_found", None

    async def delay(self) -> None:
        ms = random.randint(self.cfg.delay_min_ms, self.cfg.delay_max_ms)
        await asyncio.sleep(ms / 1000)
