import asyncio
import logging

from .config import TNSeedConfig
from .db import get_conn, upsert_entity
from .control_queue import next_chunk, record_scan
from .tn_sos_client import TNSOSClient


log = logging.getLogger(__name__)


async def process_chunk(cfg: TNSeedConfig):
    rng = next_chunk(cfg)
    if not rng:
        log.info("No more control numbers to scan.")
        return False

    client = TNSOSClient(cfg)
    await client.warmup()

    # Process sequentially for now. Once the basic behavior is stable you can
    # reintroduce concurrency and multiple client instances per container.
    for cn in rng:
        await handle_control_number(cfg, client, cn)
    return True


async def handle_control_number(cfg: TNSeedConfig, client: TNSOSClient, cn: int):
    status = "error"
    entity = None
    try:
        status, entity = await client.fetch_control_number(cn)
        if status == "found" and entity:
            with get_conn(cfg) as conn:
                upsert_entity(conn, entity)
                record_scan(conn, cn, "found")
        elif status in ("not_found", "blocked", "error"):
            with get_conn(cfg) as conn:
                record_scan(conn, cn, status)
    except Exception:
        with get_conn(cfg) as conn:
            record_scan(conn, cn, "error")
    finally:
        await client.delay()


async def main_async():
    cfg = TNSeedConfig.from_env()
    while await process_chunk(cfg):
        pass


def main():
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main_async())


if __name__ == "__main__":
    main()
