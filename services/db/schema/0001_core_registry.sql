-- Core registry: repositories, applications, and their identifiers.
-- Credential REFERENCES only; no credential value is ever stored here.

CREATE TABLE IF NOT EXISTS repositories (
    id                BIGINT PRIMARY KEY,              -- GitHub repository id
    full_name         TEXT NOT NULL UNIQUE,
    default_branch    TEXT,
    private           BOOLEAN NOT NULL DEFAULT TRUE,
    archived          BOOLEAN NOT NULL DEFAULT FALSE,
    installation_id   BIGINT,
    onboarded_at      TIMESTAMPTZ,
    last_seen_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS applications (
    app_id                  TEXT PRIMARY KEY,
    repository_id           BIGINT NOT NULL REFERENCES repositories(id) ON DELETE CASCADE,
    project_root            TEXT NOT NULL DEFAULT '.',
    android_application_id  TEXT,
    ios_bundle_id           TEXT,
    lifecycle_state         TEXT NOT NULL DEFAULT 'DRAFT',
    flutter_version         TEXT,
    enabled_platforms       TEXT[] NOT NULL DEFAULT '{}',
    enabled_stores          TEXT[] NOT NULL DEFAULT '{}',
    created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT lifecycle_state_known CHECK (lifecycle_state IN
        ('DRAFT','CONFIGURED','BUILDING','QA','READY','UPLOADED','SUBMITTED',
         'RELEASED','FAILED','BLOCKED'))
);

-- Two apps publishing under one store identifier is unrecoverable at the
-- store, so the database refuses it rather than relying on the validator.
CREATE UNIQUE INDEX IF NOT EXISTS applications_android_id_unique
    ON applications (android_application_id) WHERE android_application_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS applications_ios_bundle_unique
    ON applications (ios_bundle_id) WHERE ios_bundle_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS applications_repository_idx ON applications (repository_id);
