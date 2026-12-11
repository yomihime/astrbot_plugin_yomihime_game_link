"""Upgrade and bounded maintenance probes against the actual migration SQL."""

import json
import sqlite3
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ygl_test_subject.infrastructure.sqlite import delivery_history


class DeliveryHistoryUpgradeTests(unittest.TestCase):
    def test_old_rows_adopt_by_key_and_blocked_rows_do_not_starve_later_events(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("PRAGMA foreign_keys=ON")
        migrations = sorted(
            (
                Path(__file__).resolve().parents[2] / "infrastructure/sqlite/migrations"
            ).glob("*.sql")
        )
        for path in migrations:
            if path.name[:4] < "0300":
                db.executescript(path.read_text(encoding="utf-8"))
        now = datetime.now(UTC)
        old = (now - timedelta(days=45)).isoformat()
        payload = json.dumps(
            {"fields": {"attempt": {"fields": {"completed_at": {"$datetime": old}}}}}
        )

        def insert(i, state, retry=None):
            db.execute(
                "INSERT INTO b04_delivery_events(event_key,event_version,subscription_id,"
                "subscription_revision,owner_id,idempotency_key,state,retry_at,event_json) "
                "VALUES (?,1,'s',1,'o',?,?,?,?)",
                (f"e{i:04}", f"key{i:04}", state, retry, payload),
            )

        for i in range(130):
            insert(i, "sent")
        for i, state in enumerate(
            ("pending", "sending", "unknown", "failed", "cancelled"), 200
        ):
            insert(i, state, now.isoformat() if state == "failed" else None)
        db.execute(
            "INSERT INTO b04_digest_windows VALUES ('w','UTC','sched',?,?,?,'first','skip',1,'{}')",
            (old,) * 3,
        )
        for i in range(40):
            db.execute(
                "INSERT INTO b04_digest_members VALUES ('w','r','s',1,?,1,'{}')",
                (f"e{i:04}",),
            )
        db.execute("INSERT INTO b04_digest_window_members VALUES ('w','e0040')")
        db.execute(
            "INSERT INTO b04_public_event_suppressed VALUES ('w','s',1,'e',1,'member_limit',?)",
            (old,),
        )
        db.execute(
            "INSERT INTO b04_digest_envelopes VALUES ('active','w','other','ready',1,NULL,NULL,NULL,NULL,?)",
            (
                json.dumps(
                    {
                        "fields": {
                            "members": ["e0041"],
                            "member_receipts": [{"fields": {"member": "e0043"}}],
                        }
                    }
                ),
            ),
        )
        migration = next(p for p in migrations if p.name.startswith("0300"))
        db.executescript(migration.read_text(encoding="utf-8"))
        self.assertEqual(
            db.execute("SELECT count(*) FROM b04_history_queue").fetchone()[0], 0
        )
        self.assertEqual(
            db.execute("SELECT count(*) FROM b04_history_member_links").fetchone()[0], 0
        )
        # A terminal write racing adoption keeps its full post-write grace.
        db.execute(
            "UPDATE b04_delivery_events SET state='failed' WHERE event_key='e0042'"
        )
        for _ in range(30):
            if not delivery_history.prune(db, now, lambda key: key[0]):
                break
        else:
            self.fail("blocked history prevented completion of the bounded pass")
        saved = {
            row[0] for row in db.execute("SELECT event_key FROM b04_delivery_events")
        }
        self.assertEqual(saved, {f"e{i:04}" for i in (*range(44), *range(200, 205))})
        self.assertEqual(
            db.execute("SELECT count(*) FROM b04_public_event_suppressed").fetchone()[
                0
            ],
            0,
        )
        self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
