-- A fixed per-installation seed keeps each local day's scheduled start stable
-- across restarts. Never append one row per day.
CREATE TABLE nightly_gc_state (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    seed BLOB NOT NULL,
    completed_day TEXT NOT NULL DEFAULT '',
    continuing_reclaim INTEGER NOT NULL DEFAULT 0 CHECK(continuing_reclaim IN (0,1))
);
INSERT INTO nightly_gc_state(singleton,seed) VALUES(1,randomblob(16));

-- SQLite checks referencing requests when an expired job is removed.
CREATE INDEX durable_job_requests_job ON durable_job_requests(job_id);
CREATE INDEX durable_jobs_expiry ON durable_jobs(expires_at,job_id) WHERE status<>'running';
