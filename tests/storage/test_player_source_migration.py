"""The source dimension preserves old authorities, pending sessions and receipts."""

import sqlite3
import unittest
from pathlib import Path

from ygl_test_subject.infrastructure.sqlite.migrations import MigrationRunner


class SourceMigration(unittest.TestCase):
    def test_unassigned_history_and_new_account_uniqueness(self):
        db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        runner = MigrationRunner(
            db,
            directory=Path(__file__).resolve().parents[2]
            / "infrastructure/sqlite/migrations",
        )
        before = [m for m in runner.registered if m.version <= 260]
        self.assertEqual(MigrationRunner(db, migrations=before).apply(), 260)
        db.execute("PRAGMA foreign_keys=ON")
        for i, status in enumerate(("active", "revoked", "expired"), 1):
            db.execute(
                "INSERT INTO grants(grant_id,revision,principal_id,module_id,account_id,scopes_json,status) VALUES(?,?,'owner','test/game',?,'[]',?)",
                (f"original-{i}", i, f"test-{i}", status),
            )
        db.execute(
            "INSERT INTO login_sessions(session_id,principal_id,module_id,generation,status,expires_at) VALUES('old','owner','test/game',2,'pending','2099-01-01')"
        )
        db.execute(
            "INSERT INTO player_exchange_submissions VALUES('pending','attempt',1)"
        )
        tables = ("grants", "login_sessions", "player_exchange_submissions")

        def observations():
            return {
                t: [tuple(row) for row in db.execute(f"SELECT * FROM {t} ORDER BY 1")]
                for t in tables
            }

        old = observations()
        self.assertEqual(runner.apply(), 270)
        upgraded = observations()
        for table in tables[:2]:
            self.assertEqual(upgraded[table], [(*row, "") for row in old[table]])
        self.assertEqual(upgraded[tables[2]], old[tables[2]])
        self.assertEqual(runner.apply(), 270)
        self.assertEqual(upgraded, observations())
        self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        sql = "INSERT INTO grants(grant_id,revision,principal_id,module_id,account_id,scopes_json,status,source_id) VALUES(?,1,'owner','test/game','same','[]','revoked',?)"
        for source in ("", "east", "west"):
            db.execute(sql, (f"new-{source}", source))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(sql, ("duplicate", source))
