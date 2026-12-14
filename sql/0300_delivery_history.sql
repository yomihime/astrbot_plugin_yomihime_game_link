-- The new maintenance queue starts empty. Capture the high keys with indexed
-- lookups; inspect existing payloads only in bounded background transactions.
CREATE TABLE b04_history_scan (
    kind TEXT PRIMARY KEY, after_key TEXT NOT NULL, through_key TEXT NOT NULL,
    adopted REAL NOT NULL, member_offset INTEGER NOT NULL DEFAULT 0
);
INSERT INTO b04_history_scan(kind,after_key,through_key,adopted)
    SELECT 'event','',idempotency_key,julianday('now') FROM b04_delivery_events
    ORDER BY idempotency_key DESC LIMIT 1;
INSERT INTO b04_history_scan(kind,after_key,through_key,adopted)
    SELECT 'envelope','',envelope_id,julianday('now') FROM b04_digest_envelopes
    ORDER BY envelope_id DESC LIMIT 1;
INSERT INTO b04_history_scan(kind,after_key,through_key,adopted)
    SELECT 'member','',json_array(window_id,recipient_key,subscription_id,subscription_revision,event_key,event_version),
    julianday('now') FROM b04_digest_members
    ORDER BY window_id DESC,recipient_key DESC,subscription_id DESC,subscription_revision DESC,event_key DESC,event_version DESC LIMIT 1;
INSERT INTO b04_history_scan(kind,after_key,through_key,adopted)
    SELECT 'window_member','',json_array(window_id,member_json),julianday('now') FROM b04_digest_window_members
    ORDER BY window_id DESC,member_json DESC LIMIT 1;
INSERT INTO b04_history_scan(kind,after_key,through_key,adopted)
    SELECT 'suppressed','',json_array(window_id,subscription_id,subscription_revision,event_key,event_version),
    julianday('now') FROM b04_public_event_suppressed
    ORDER BY window_id DESC,subscription_id DESC,subscription_revision DESC,event_key DESC,event_version DESC LIMIT 1;
CREATE TABLE b04_history_queue (
    kind TEXT NOT NULL, identity TEXT NOT NULL, check_at REAL NOT NULL,
    PRIMARY KEY(kind,identity)
);
CREATE INDEX b04_history_due ON b04_history_queue(kind,check_at,identity);
-- The direct envelope insertion port can carry associations only in JSON.
CREATE TABLE b04_history_envelope_refs (
    envelope_id TEXT NOT NULL REFERENCES b04_digest_envelopes(envelope_id) ON DELETE CASCADE,
    member_json TEXT NOT NULL, PRIMARY KEY(envelope_id,member_json)
);
CREATE INDEX b04_history_ref_event ON b04_history_envelope_refs(member_json,envelope_id);
CREATE TABLE b04_history_member_links (
    event_key TEXT NOT NULL,event_version INTEGER NOT NULL,subscription_id TEXT NOT NULL,
    subscription_revision INTEGER NOT NULL,window_id TEXT NOT NULL,recipient_key TEXT NOT NULL,
    PRIMARY KEY(event_key,event_version,subscription_id,subscription_revision,window_id,recipient_key)
) WITHOUT ROWID;
CREATE TRIGGER b04_history_member_insert AFTER INSERT ON b04_digest_members BEGIN
    INSERT OR IGNORE INTO b04_history_member_links VALUES
    (NEW.event_key,NEW.event_version,NEW.subscription_id,NEW.subscription_revision,NEW.window_id,NEW.recipient_key);
END;
CREATE TRIGGER b04_history_member_delete AFTER DELETE ON b04_digest_members BEGIN
    DELETE FROM b04_history_member_links
    WHERE (event_key,event_version,subscription_id,subscription_revision,window_id,recipient_key)=
    (OLD.event_key,OLD.event_version,OLD.subscription_id,OLD.subscription_revision,OLD.window_id,OLD.recipient_key);
END;
CREATE TABLE b04_history_window_links (
    member_json TEXT NOT NULL,window_id TEXT NOT NULL,PRIMARY KEY(member_json,window_id)
) WITHOUT ROWID;
CREATE TRIGGER b04_history_window_member_insert AFTER INSERT ON b04_digest_window_members BEGIN
    INSERT OR IGNORE INTO b04_history_window_links VALUES(NEW.member_json,NEW.window_id);
END;
CREATE TRIGGER b04_history_window_member_delete AFTER DELETE ON b04_digest_window_members BEGIN
    DELETE FROM b04_history_window_links WHERE member_json=OLD.member_json AND window_id=OLD.window_id;
END;
CREATE TRIGGER b04_history_suppressed_insert AFTER INSERT ON b04_public_event_suppressed BEGIN
    INSERT OR IGNORE INTO b04_history_queue VALUES
    ('suppressed',json_array(NEW.window_id,NEW.subscription_id,NEW.subscription_revision,NEW.event_key,NEW.event_version),
     coalesce(julianday(NEW.suppressed_at),julianday('now'))+30);
END;

-- The original public identity remains authoritative. A sent group also
-- needs its small routing fields for the Host's physical-group projection.
CREATE TABLE b04_retired_public_events (
    window_id TEXT NOT NULL,recipient_key TEXT NOT NULL,member_offset INTEGER,
    PRIMARY KEY(window_id,recipient_key)
);
CREATE TABLE b04_retired_public_groups (
    module_id TEXT NOT NULL,event_key TEXT NOT NULL,adapter_id TEXT NOT NULL,
    delivery_route TEXT NOT NULL,conversation_id TEXT NOT NULL,
    PRIMARY KEY(module_id,event_key,adapter_id,delivery_route,conversation_id)
) WITHOUT ROWID;

CREATE TRIGGER b04_event_history_insert AFTER INSERT ON b04_delivery_events
WHEN NEW.retry_at IS NULL AND NEW.state IN ('sent','cancelled','failed')
BEGIN
    INSERT OR REPLACE INTO b04_history_queue VALUES ('event',NEW.idempotency_key,julianday('now')+30);
END;
CREATE TRIGGER b04_event_history_change AFTER UPDATE OF state,retry_at,attempt_number ON b04_delivery_events
WHEN NEW.state IS NOT OLD.state OR NEW.retry_at IS NOT OLD.retry_at OR NEW.attempt_number!=OLD.attempt_number
BEGIN
    DELETE FROM b04_history_queue WHERE kind='event' AND identity=OLD.idempotency_key;
    INSERT INTO b04_history_queue SELECT 'event',NEW.idempotency_key,julianday('now')+30
        WHERE NEW.retry_at IS NULL AND NEW.state IN ('sent','cancelled','failed');
END;
CREATE TRIGGER b04_event_history_delete AFTER DELETE ON b04_delivery_events
BEGIN
    DELETE FROM b04_history_queue WHERE kind='event' AND identity=OLD.idempotency_key;
END;
CREATE TRIGGER b04_envelope_history_insert AFTER INSERT ON b04_digest_envelopes
WHEN NEW.retry_at IS NULL AND NEW.state IN ('sent','cancelled','failed')
BEGIN
    INSERT OR REPLACE INTO b04_history_queue VALUES ('envelope',NEW.envelope_id,julianday('now')+30);
END;
CREATE TRIGGER b04_envelope_history_change AFTER UPDATE OF state,retry_at,revision ON b04_digest_envelopes
WHEN NEW.state IS NOT OLD.state OR NEW.retry_at IS NOT OLD.retry_at
 OR (NEW.state IN ('sent','cancelled','failed') AND NEW.revision!=OLD.revision)
BEGIN
    DELETE FROM b04_history_queue WHERE kind='envelope' AND identity=OLD.envelope_id;
    INSERT INTO b04_history_queue SELECT 'envelope',NEW.envelope_id,julianday('now')+30
        WHERE NEW.retry_at IS NULL AND NEW.state IN ('sent','cancelled','failed');
END;
CREATE TRIGGER b04_envelope_history_delete AFTER DELETE ON b04_digest_envelopes
BEGIN
    DELETE FROM b04_history_queue WHERE kind='envelope' AND identity=OLD.envelope_id;
END;
