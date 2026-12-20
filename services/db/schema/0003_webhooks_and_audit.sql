-- Webhook deliveries, credential metadata and the audit trail.

CREATE TABLE IF NOT EXISTS webhook_deliveries (
    delivery_id   TEXT PRIMARY KEY,          -- X-GitHub-Delivery; dedup key
    event         TEXT NOT NULL,
    repository    TEXT,
    received_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    job_id        UUID REFERENCES build_jobs(id) ON DELETE SET NULL,
    outcome       TEXT NOT NULL DEFAULT 'accepted'
);
CREATE INDEX IF NOT EXISTS webhook_deliveries_received_idx
    ON webhook_deliveries (received_at DESC);

-- Credential METADATA. Deliberately no value column: a secret value must
-- never reach this database, and omitting the column makes that structural
-- rather than a convention someone can forget.
CREATE TABLE IF NOT EXISTS credential_metadata (
    name           TEXT NOT NULL,
    scope          TEXT NOT NULL,
    app_id         TEXT,
    present        BOOLEAN NOT NULL DEFAULT FALSE,
    last_checked_at TIMESTAMPTZ,
    expires_at     TIMESTAMPTZ,
    PRIMARY KEY (name, COALESCE(app_id, '')),
    CONSTRAINT credential_scope_known CHECK (scope IN ('shared','app'))
);

CREATE TABLE IF NOT EXISTS audit_log (
    id          BIGSERIAL PRIMARY KEY,
    at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    actor       TEXT NOT NULL,
    actor_role  TEXT,
    action      TEXT NOT NULL,
    target      TEXT,
    outcome     TEXT,
    detail      TEXT
);
CREATE INDEX IF NOT EXISTS audit_log_at_idx ON audit_log (at DESC);
CREATE INDEX IF NOT EXISTS audit_log_action_idx ON audit_log (action, at DESC);
