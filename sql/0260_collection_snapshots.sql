-- New writes only. The large legacy observation table is not read or rewritten.
CREATE TABLE collection_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    job_key TEXT NOT NULL REFERENCES b04_collection_jobs(job_key),
    data_version INTEGER NOT NULL CHECK(data_version >= 1),
    completeness TEXT NOT NULL CHECK(completeness IN ('complete','partial')),
    source_observed_at TEXT,
    collected_at TEXT NOT NULL,
    covered_ids_json TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    payload_bytes INTEGER NOT NULL CHECK(payload_bytes >= 0),
    source_snapshot_id TEXT REFERENCES collection_snapshots(snapshot_id)
);
CREATE INDEX collection_snapshots_source ON collection_snapshots(source_snapshot_id)
    WHERE source_snapshot_id IS NOT NULL;

ALTER TABLE b04_collection_jobs ADD COLUMN current_snapshot_id TEXT REFERENCES collection_snapshots(snapshot_id);
ALTER TABLE b04_collection_jobs ADD COLUMN last_failure_code TEXT;
ALTER TABLE b04_collection_jobs ADD COLUMN last_failure_at TEXT;
ALTER TABLE b04_collection_jobs ADD COLUMN failure_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE b04_evaluation_states ADD COLUMN snapshot_id TEXT REFERENCES collection_snapshots(snapshot_id);
CREATE INDEX collection_jobs_snapshot ON b04_collection_jobs(current_snapshot_id) WHERE current_snapshot_id IS NOT NULL;
CREATE INDEX evaluation_states_snapshot ON b04_evaluation_states(snapshot_id) WHERE snapshot_id IS NOT NULL;

-- Legacy cleanup can take a consistent snapshot of references, then release
-- the reader between batches. The legacy graph can only shrink from here,
-- including for pre-upgrade connections which initialized before this DDL.
CREATE TRIGGER retired_observation_insert BEFORE INSERT ON b04_observations
BEGIN
    SELECT RAISE(ABORT,'legacy observation storage retired');
END;
CREATE TRIGGER retired_observation_update BEFORE UPDATE ON b04_observations
BEGIN
    SELECT RAISE(ABORT,'legacy observation storage retired');
END;
CREATE TRIGGER retired_job_insert BEFORE INSERT ON b04_collection_jobs
WHEN NEW.observation_id IS NOT NULL
BEGIN
    SELECT RAISE(ABORT,'legacy job reference retired');
END;
CREATE TRIGGER retired_job_reference BEFORE UPDATE OF observation_id,current_snapshot_id ON b04_collection_jobs
WHEN NEW.observation_id IS NOT NULL
 AND (NEW.observation_id IS NOT OLD.observation_id OR NEW.current_snapshot_id IS NOT NULL)
BEGIN
    SELECT RAISE(ABORT,'legacy job reference retired');
END;
CREATE TRIGGER retired_evaluation_insert BEFORE INSERT ON b04_evaluation_states
WHEN NEW.snapshot_id IS NULL OR NEW.cursor_json<>'null'
BEGIN
    SELECT RAISE(ABORT,'legacy evaluation cursor retired');
END;
CREATE TRIGGER retired_evaluation_reference BEFORE UPDATE OF snapshot_id,cursor_json ON b04_evaluation_states
WHEN (NEW.snapshot_id IS NULL AND (OLD.snapshot_id IS NOT NULL OR NEW.cursor_json IS NOT OLD.cursor_json))
 OR (NEW.snapshot_id IS NOT NULL AND NEW.cursor_json<>'null')
BEGIN
    SELECT RAISE(ABORT,'legacy evaluation cursor retired');
END;

CREATE TABLE snapshot_gc (snapshot_id TEXT PRIMARY KEY);
-- A background declaration owns a baseline only while it can schedule work.
-- Recoverable subscriptions retain their own checkpoints independently.
UPDATE b04_collection_jobs SET observation_id=NULL
WHERE observation_id IS NOT NULL
  AND job_key IN (SELECT job_key FROM b04_background_jobs WHERE active=0)
  AND NOT EXISTS (SELECT 1 FROM b04_subscription_jobs s WHERE s.job_key=b04_collection_jobs.job_key);
CREATE TRIGGER removed_background_release AFTER UPDATE OF active ON b04_background_jobs
WHEN OLD.active=1 AND NEW.active=0
 AND NOT EXISTS (SELECT 1 FROM b04_subscription_jobs WHERE job_key=OLD.job_key)
BEGIN
    UPDATE b04_collection_jobs SET current_snapshot_id=NULL, observation_id=NULL WHERE job_key=OLD.job_key;
END;
CREATE TRIGGER collection_job_release AFTER UPDATE OF current_snapshot_id ON b04_collection_jobs
WHEN OLD.current_snapshot_id IS NOT NULL AND OLD.current_snapshot_id IS NOT NEW.current_snapshot_id
BEGIN
    INSERT OR IGNORE INTO snapshot_gc VALUES (OLD.current_snapshot_id);
END;
CREATE TRIGGER evaluation_release AFTER UPDATE OF snapshot_id ON b04_evaluation_states
WHEN OLD.snapshot_id IS NOT NULL AND OLD.snapshot_id IS NOT NEW.snapshot_id
BEGIN
    INSERT OR IGNORE INTO snapshot_gc VALUES (OLD.snapshot_id);
END;
CREATE TRIGGER evaluation_end AFTER DELETE ON b04_evaluation_states
WHEN OLD.snapshot_id IS NOT NULL
BEGIN
    INSERT OR IGNORE INTO snapshot_gc VALUES (OLD.snapshot_id);
END;
CREATE TRIGGER projection_release AFTER DELETE ON collection_snapshots
WHEN OLD.source_snapshot_id IS NOT NULL
BEGIN
    INSERT OR IGNORE INTO snapshot_gc VALUES (OLD.source_snapshot_id);
END;
CREATE TRIGGER cancelled_subscription_end AFTER UPDATE OF status ON b04_subscriptions
WHEN NEW.status='cancelled' AND OLD.status<>'cancelled'
BEGIN
    DELETE FROM b04_evaluation_states WHERE subscription_id=NEW.subscription_id;
END;
CREATE TRIGGER detached_collection_release AFTER DELETE ON b04_subscription_jobs
WHEN NOT EXISTS (SELECT 1 FROM b04_subscription_jobs WHERE job_key=OLD.job_key)
 AND NOT EXISTS (SELECT 1 FROM b04_background_jobs WHERE job_key=OLD.job_key AND active=1)
BEGIN
    UPDATE b04_collection_jobs SET current_snapshot_id=NULL, observation_id=NULL WHERE job_key=OLD.job_key;
END;
CREATE TRIGGER reassociated_collection_release AFTER UPDATE OF job_key ON b04_subscription_jobs
WHEN NEW.job_key<>OLD.job_key
 AND NOT EXISTS (SELECT 1 FROM b04_subscription_jobs WHERE job_key=OLD.job_key)
 AND NOT EXISTS (SELECT 1 FROM b04_background_jobs WHERE job_key=OLD.job_key AND active=1)
BEGIN
    UPDATE b04_collection_jobs SET current_snapshot_id=NULL, observation_id=NULL WHERE job_key=OLD.job_key;
END;
