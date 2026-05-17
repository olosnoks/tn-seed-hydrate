import asyncio
import logging
import sys

from .config import TNSeedConfig
from .db import get_conn, upsert_entity
from .control_queue import get_last_scanned, record_scan
from .tn_sos_client import TNSOSClient


log = logging.getLogger(__name__)


async def handle_control_number(cfg: TNSeedConfig, client: TNSOSClient, cn: int):
    try:
        status, entity = await client.fetch_control_number(cn)
        if status == "found" and entity:
            with get_conn(cfg) as conn:
                upsert_entity(conn, entity)
                record_scan(conn, cn, "found")
        else:
            with get_conn(cfg) as conn:
                record_scan(conn, cn, status)
    except Exception:
        with get_conn(cfg) as conn:
            record_scan(conn, cn, "error")
    finally:
        await client.delay()


async def main_async():
    cfg = TNSeedConfig.from_env()
    client = TNSOSClient(cfg)
    try:
        await client.warmup()

        resume_from = get_last_scanned(cfg) + 1
        start = max(resume_from, cfg.cn_start)
        log.info("Scanning CNs %d – %d (resuming from %d)", cfg.cn_start, cfg.cn_end, start)

        if start > cfg.cn_end:
            log.info("Scan range already complete (start=%d > end=%d). Exiting.", start, cfg.cn_end)
            return

        for cn in range(start, cfg.cn_end + 1):
            await handle_control_number(cfg, client, cn)

        log.info("Scan complete.")
    finally:
        await client.close()


def main():
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main_async())
    sys.exit(0)


if __name__ == "__main__":
    main()
