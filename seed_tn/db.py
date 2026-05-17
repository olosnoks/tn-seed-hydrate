import psycopg2
from contextlib import contextmanager

from .config import TNSeedConfig


def make_conn(cfg: TNSeedConfig):
    return psycopg2.connect(
        host=cfg.db_host,
        port=cfg.db_port,
        dbname=cfg.db_name,
        user=cfg.db_user,
        password=cfg.db_password,
    )


@contextmanager
def get_conn(cfg: TNSeedConfig):
    conn = make_conn(cfg)
    try:
        yield conn
    finally:
        conn.close()


def upsert_entity(conn, entity: dict):
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO entities (
                state, control_number, name, status, entity_type,
                formed_in, registration_date, principal_address,
                mailing_address, registered_agent_name,
                registered_agent_address, raw_source_url
            )
            VALUES (
                'TN', %(control_number)s, %(name)s, %(status)s,
                %(entity_type)s, %(formed_in)s, %(registration_date)s,
                %(principal_address)s, %(mailing_address)s,
                %(registered_agent_name)s, %(registered_agent_address)s,
                %(raw_source_url)s
            )
            ON CONFLICT (state, control_number)
            DO UPDATE SET
                name = EXCLUDED.name,
                status = EXCLUDED.status,
                entity_type = EXCLUDED.entity_type,
                formed_in = EXCLUDED.formed_in,
                registration_date = EXCLUDED.registration_date,
                principal_address = EXCLUDED.principal_address,
                mailing_address = EXCLUDED.mailing_address,
                registered_agent_name = EXCLUDED.registered_agent_name,
                registered_agent_address = EXCLUDED.registered_agent_address,
                raw_source_url = EXCLUDED.raw_source_url,
                updated_at = NOW();
            """,
            entity,
        )
    conn.commit()
