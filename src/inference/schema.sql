CREATE TABLE IF NOT EXISTS budget (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    capacity bigint NOT NULL CHECK (capacity >= 0)
);

CREATE TABLE IF NOT EXISTS jobs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    key text UNIQUE NOT NULL CHECK (length(key) BETWEEN 1 AND 200),
    prompt text NOT NULL,
    provider text NOT NULL CHECK (provider IN ('fake', 'ollama', 'openai')),
    model text NOT NULL,
    ceiling bigint NOT NULL CHECK (ceiling >= 0),
    max_attempts integer NOT NULL CHECK (max_attempts BETWEEN 1 AND 10),
    timeout_seconds integer NOT NULL CHECK (timeout_seconds BETWEEN 1 AND 3600),
    state text NOT NULL DEFAULT 'queued'
        CHECK (state IN ('queued','running','succeeded','failed','cancelled')),
    generation integer NOT NULL DEFAULT 0 CHECK (generation BETWEEN 0 AND max_attempts),
    available timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires timestamptz,
    result text,
    reason text,
    CHECK ((state = 'running') = (expires IS NOT NULL)),
    CHECK ((state = 'succeeded') = (result IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS ready ON jobs (available,id) WHERE state = 'queued';
CREATE INDEX IF NOT EXISTS expired ON jobs (expires) WHERE state = 'running';

CREATE TABLE IF NOT EXISTS attempts (
    job bigint REFERENCES jobs NOT NULL,
    generation integer NOT NULL,
    started timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished timestamptz,
    outcome text,
    reserved bigint NOT NULL CHECK (reserved >= 0),
    charged bigint CHECK (charged BETWEEN 0 AND reserved),
    PRIMARY KEY (job,generation),
    CHECK ((finished IS NULL) = (charged IS NULL)),
    CHECK ((finished IS NULL) = (outcome IS NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active ON attempts (job) WHERE finished IS NULL;

ALTER TABLE attempts ADD COLUMN IF NOT EXISTS metadata jsonb
    CHECK (metadata IS NULL OR (outcome IS NOT DISTINCT FROM 'succeeded'
                               AND jsonb_typeof(metadata) = 'object'));

-- Upgrade databases created before the openai provider. Idempotent: the
-- constraint is recreated with the same name and definition on every init.
ALTER TABLE jobs DROP CONSTRAINT IF EXISTS jobs_provider_check;
ALTER TABLE jobs ADD CONSTRAINT jobs_provider_check
    CHECK (provider IN ('fake', 'ollama', 'openai'));
