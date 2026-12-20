-- Build jobs, artifacts and deployment records.

CREATE TABLE IF NOT EXISTS build_jobs (
    id                UUID PRIMARY KEY,
    idempotency_key   TEXT NOT NULL UNIQUE,
    app_id            TEXT NOT NULL REFERENCES applications(app_id) ON DELETE CASCADE,
    repository        TEXT NOT NULL,
    sha               TEXT NOT NULL,
    ref               TEXT,
    platform          TEXT NOT NULL DEFAULT 'all',
    priority          INTEGER NOT NULL DEFAULT 100,
    state             TEXT NOT NULL,
    attempts          INTEGER NOT NULL DEFAULT 0,
    max_attempts      INTEGER NOT NULL DEFAULT 3,
    available_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    lease_owner       TEXT,
    lease_expires_at  TIMESTAMPTZ,
    failure_category  TEXT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT build_state_known CHECK (state IN
        ('queued','running','succeeded','failed','dead_letter','cancelled')),
    CONSTRAINT attempts_within_max CHECK (attempts <= max_attempts)
);

-- Matches the claim query: state + availability + priority.
CREATE INDEX IF NOT EXISTS build_jobs_claimable_idx
    ON build_jobs (state, available_at, priority);
CREATE INDEX IF NOT EXISTS build_jobs_app_idx ON build_jobs (app_id, state);

CREATE TABLE IF NOT EXISTS job_events (
    id        BIGSERIAL PRIMARY KEY,
    job_id    UUID NOT NULL REFERENCES build_jobs(id) ON DELETE CASCADE,
    at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    kind      TEXT NOT NULL,
    detail    TEXT
);
CREATE INDEX IF NOT EXISTS job_events_job_idx ON job_events (job_id, id);

CREATE TABLE IF NOT EXISTS artifacts (
    key           TEXT PRIMARY KEY,
    job_id        UUID REFERENCES build_jobs(id) ON DELETE SET NULL,
    app_id        TEXT NOT NULL,
    sha           TEXT NOT NULL,
    filename      TEXT NOT NULL,
    content_type  TEXT NOT NULL,
    size_bytes    BIGINT NOT NULL,
    sha256        TEXT NOT NULL,
    is_release    BOOLEAN NOT NULL DEFAULT FALSE,
    stored_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT size_non_negative CHECK (size_bytes >= 0)
);
CREATE INDEX IF NOT EXISTS artifacts_app_idx ON artifacts (app_id, stored_at DESC);

CREATE TABLE IF NOT EXISTS deployments (
    id             BIGSERIAL PRIMARY KEY,
    app_id         TEXT NOT NULL,
    provider       TEXT NOT NULL,
    track          TEXT,
    artifact_key   TEXT REFERENCES artifacts(key) ON DELETE SET NULL,
    status         TEXT NOT NULL,
    provider_ref   TEXT,
    detail         TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT deployment_status_known CHECK (status IN
        ('pending','uploading','uploaded','submitted','released','failed'))
);
CREATE INDEX IF NOT EXISTS deployments_app_idx ON deployments (app_id, created_at DESC);
