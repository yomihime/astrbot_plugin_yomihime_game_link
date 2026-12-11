ALTER TABLE collection_snapshots ADD COLUMN shared_records INTEGER NOT NULL DEFAULT 0 CHECK(shared_records IN (0,1));
CREATE TABLE snapshot_parts (
    job_key TEXT NOT NULL REFERENCES b04_collection_jobs(job_key),
    part_digest TEXT NOT NULL CHECK(length(part_digest)=64),
    payload_json TEXT NOT NULL,
    payload_bytes INTEGER NOT NULL CHECK(payload_bytes>=0),
    PRIMARY KEY (job_key, part_digest)
) WITHOUT ROWID;

CREATE UNIQUE INDEX collection_snapshot_identity ON collection_snapshots(snapshot_id,job_key);
CREATE TABLE snapshot_part_refs (
    snapshot_id TEXT NOT NULL,
    position INTEGER NOT NULL CHECK(position>=0),
    job_key TEXT NOT NULL,
    part_digest TEXT NOT NULL,
    PRIMARY KEY (snapshot_id, position),
    FOREIGN KEY (snapshot_id, job_key) REFERENCES collection_snapshots(snapshot_id, job_key)
        ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED,
    FOREIGN KEY (job_key, part_digest) REFERENCES snapshot_parts(job_key, part_digest)
) WITHOUT ROWID;
CREATE INDEX snapshot_part_owners ON snapshot_part_refs(job_key, part_digest);

CREATE TABLE snapshot_part_gc (
    job_key TEXT NOT NULL,
    part_digest TEXT NOT NULL,
    PRIMARY KEY (job_key, part_digest)
);
CREATE TRIGGER snapshot_part_release AFTER DELETE ON snapshot_part_refs
WHEN NOT EXISTS (
    SELECT 1 FROM snapshot_part_refs WHERE job_key=OLD.job_key AND part_digest=OLD.part_digest
)
BEGIN
    INSERT OR IGNORE INTO snapshot_part_gc VALUES (OLD.job_key,OLD.part_digest);
END;
