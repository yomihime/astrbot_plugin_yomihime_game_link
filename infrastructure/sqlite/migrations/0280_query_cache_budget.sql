-- Freeze only the upper rowid, using SQLite's last-leaf lookup. Old payloads
-- are measured by the maintenance worker after startup.
ALTER TABLE cache_entries ADD COLUMN accounted_bytes INTEGER;
CREATE TABLE cache_budget_state (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    total_bytes INTEGER NOT NULL,
    entry_count INTEGER NOT NULL,
    scan_after INTEGER,
    scan_through INTEGER,
    trimming INTEGER NOT NULL DEFAULT 0
);
INSERT INTO cache_budget_state(singleton,total_bytes,entry_count,scan_through)
    SELECT 1,0,0,max(rowid) FROM cache_entries;
CREATE TABLE cache_public_access (
    cache_key TEXT PRIMARY KEY,
    used_at INTEGER NOT NULL
);
CREATE INDEX cache_public_oldest ON cache_public_access(used_at,cache_key);

CREATE TRIGGER cache_budget_insert AFTER INSERT ON cache_entries
BEGIN
    UPDATE cache_budget_state SET total_bytes=total_bytes+coalesce(NEW.accounted_bytes,0),
        entry_count=entry_count+(NEW.accounted_bytes IS NOT NULL) WHERE singleton=1;
    INSERT INTO cache_public_access(cache_key,used_at)
        SELECT NEW.cache_key,CAST((julianday('now')-2440587.5)*86400000 AS INTEGER)
        WHERE NEW.visibility='public' AND NEW.accounted_bytes IS NOT NULL
        ON CONFLICT(cache_key) DO UPDATE SET used_at=excluded.used_at;
    UPDATE cache_entries SET accounted_bytes=length(CAST(NEW.payload_json AS BLOB))
        WHERE rowid=NEW.rowid AND NEW.accounted_bytes IS NULL;
END;
CREATE TRIGGER cache_budget_update AFTER UPDATE OF accounted_bytes ON cache_entries
BEGIN
    UPDATE cache_budget_state SET total_bytes=total_bytes+coalesce(NEW.accounted_bytes,0)-coalesce(OLD.accounted_bytes,0),
        entry_count=entry_count+(NEW.accounted_bytes IS NOT NULL)-(OLD.accounted_bytes IS NOT NULL) WHERE singleton=1;
    INSERT INTO cache_public_access(cache_key,used_at)
        SELECT NEW.cache_key,CAST((julianday('now')-2440587.5)*86400000 AS INTEGER)
        WHERE NEW.visibility='public' AND NEW.accounted_bytes IS NOT NULL
        ON CONFLICT(cache_key) DO UPDATE SET used_at=excluded.used_at;
END;
CREATE TRIGGER cache_budget_legacy_update AFTER UPDATE OF payload_json ON cache_entries
WHEN NEW.accounted_bytes IS OLD.accounted_bytes
 AND NEW.accounted_bytes IS NOT length(CAST(NEW.payload_json AS BLOB))
BEGIN
    UPDATE cache_entries SET accounted_bytes=length(CAST(NEW.payload_json AS BLOB)) WHERE rowid=NEW.rowid;
END;
CREATE TRIGGER cache_budget_delete AFTER DELETE ON cache_entries
BEGIN
    UPDATE cache_budget_state SET total_bytes=total_bytes-coalesce(OLD.accounted_bytes,0),
        entry_count=entry_count-(OLD.accounted_bytes IS NOT NULL) WHERE singleton=1;
    DELETE FROM cache_public_access WHERE OLD.visibility='public' AND cache_key=OLD.cache_key
        AND NOT EXISTS (SELECT 1 FROM cache_entries WHERE cache_key=OLD.cache_key AND visibility='public');
END;
