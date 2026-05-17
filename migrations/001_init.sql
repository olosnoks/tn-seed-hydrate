CREATE TABLE IF NOT EXISTS entities (
    id BIGSERIAL PRIMARY KEY,
    state TEXT NOT NULL,
    control_number TEXT NOT NULL,
    name TEXT NOT NULL,
    status TEXT,
    entity_type TEXT,
    formed_in TEXT,
    registration_date DATE,
    principal_address TEXT,
    mailing_address TEXT,
    registered_agent_name TEXT,
    registered_agent_address TEXT,
    raw_source_url TEXT,

    hydrated_at TIMESTAMPTZ,
    hydrate_attempts INT NOT NULL DEFAULT 0,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    UNIQUE (state, control_number)
);

CREATE INDEX IF NOT EXISTS idx_entities_state_status
    ON entities (state, status);

CREATE INDEX IF NOT EXISTS idx_entities_state_hydrate
    ON entities (state, hydrated_at, hydrate_attempts);

CREATE TABLE IF NOT EXISTS tn_control_scan (
    control_number BIGINT PRIMARY KEY,
    status TEXT NOT NULL,
    last_attempted_at TIMESTAMPTZ,
    attempts INT NOT NULL DEFAULT 0
);
