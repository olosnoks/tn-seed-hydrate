from .config import TNSeedConfig
from .db import get_conn


def get_last_scanned(cfg: TNSeedConfig) -> int:
    with get_conn(cfg) as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT MAX(control_number) FROM tn_control_scan
            WHERE status IN ('found','not_found')
            """
        )
        row = cur.fetchone()
        return int(row[0]) if row and row[0] is not None else cfg.cn_start - 1


def record_scan(conn, control_number: int, status: str):
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO tn_control_scan (control_number, status, last_attempted_at, attempts)
            VALUES (%s, %s, NOW(), 1)
            ON CONFLICT (control_number)
            DO UPDATE SET
                status = EXCLUDED.status,
                last_attempted_at = EXCLUDED.last_attempted_at,
                attempts = tn_control_scan.attempts + 1;
            """,
            (control_number, status),
        )
    conn.commit()


def next_chunk(cfg: TNSeedConfig) -> range:
    last = get_last_scanned(cfg)
    start = max(last + 1, cfg.cn_start)
    end = min(start + cfg.cn_chunk_size - 1, cfg.cn_end)
    if start > cfg.cn_end:
        return range(0, 0)
    return range(start, end + 1)
