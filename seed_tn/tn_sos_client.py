import asyncio
import random

from .config import TNSeedConfig


class TNSOSClient:
    def __init__(self, cfg: TNSeedConfig):
        self.cfg = cfg
        # TODO: initialize Playwright / Camoufox browser and session pool

    async def warmup(self):
        # TODO: open portal, set cookies, navigate to search screen
        pass

    async def fetch_control_number(self, cn: int) -> tuple[str, dict | None]:
        """Return (status, entity) where status in {'found','not_found','blocked','error'}.

        entity is a dict compatible with db.upsert_entity() when status == 'found'.
        """
        # TODO: implement real scraping logic against TN SOS
        return "not_found", None

    async def delay(self):
        ms = random.randint(self.cfg.delay_min_ms, self.cfg.delay_max_ms)
        await asyncio.sleep(ms / 1000)
