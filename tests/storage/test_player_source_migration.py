"""The source dimension preserves old authorities, pending sessions and receipts."""

import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from ygl_test_subject.infrastructure.sqlite.migrations import (
    MigrationChecksumError,
    MigrationRunner,
)


class SourceMigration(unittest.TestCase):
    def test_unassigned_history_and_new_account_uniqueness(self):
        db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        runner = MigrationRunner(
            db,
            directory=Path(__file__).resolve().parents[2] / "sql",
        )
        before = [m for m in runner.registered if m.version <= 320]
        self.assertEqual(MigrationRunner(db, migrations=before).apply(), 320)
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
        self.assertEqual(runner.apply(), 340)
        upgraded = observations()
        for table in tables[:2]:
            self.assertEqual(upgraded[table], [(*row, "") for row in old[table]])
        self.assertEqual(upgraded[tables[2]], old[tables[2]])
        self.assertEqual(runner.apply(), 340)
        self.assertEqual(upgraded, observations())
        self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        sql = "INSERT INTO grants(grant_id,revision,principal_id,module_id,account_id,scopes_json,status,source_id) VALUES(?,1,'owner','test/game','same','[]','revoked',?)"
        for source in ("", "east", "west"):
            db.execute(sql, (f"new-{source}", source))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(sql, ("duplicate", source))

    def test_interrupted_output_table_replacement_restores_release_data(self):
        db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(db.close)
        current = MigrationRunner(db, Path(__file__).resolve().parents[2] / "sql")
        released = [m for m in current.registered if m.version <= 310]
        self.assertEqual(MigrationRunner(db, migrations=released).apply(), 310)
        db.execute("PRAGMA foreign_keys=ON")
        db.execute(
            "INSERT INTO grants(grant_id,revision,principal_id,module_id,account_id,"
            "scopes_json,status) VALUES('grant',3,'owner','test/game','id','[]','active')"
        )
        db.execute(
            "INSERT INTO login_sessions(session_id,principal_id,module_id,generation,"
            "status,expires_at) VALUES('old','owner','test/game',2,'pending','2099-01-01')"
        )
        db.execute(
            "INSERT INTO b04_root_outputs(root_invocation_id,output_identity,"
            "payload_fingerprint,state,output_outcome,owner_token,claimed_at,"
            "lease_expires_at,receipt_status,platform_message_id,updated_at,"
            "claim_generation) VALUES('root','output',?,'completed','message',"
            "'owner','2026-01-01','2026-01-02','accepted','receipt','2026-01-01',4)",
            ("a" * 64,),
        )
        before = list(db.iterdump())
        receipt = db.execute("SELECT * FROM b04_root_outputs").fetchone()
        interrupted = []

        def interrupt_rename(action, database, table, *_):
            if action == sqlite3.SQLITE_ALTER_TABLE and table == "b04_root_outputs_new":
                interrupted.append(database)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        db.set_authorizer(interrupt_rename)
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                current.apply()
        finally:
            db.set_authorizer(None)
        self.assertEqual(interrupted, ["main"])
        self.assertFalse(db.in_transaction)
        self.assertEqual(list(db.iterdump()), before)
        for _ in range(2):
            self.assertEqual(current.apply(), 340)
            self.assertEqual(
                db.execute("SELECT * FROM b04_root_outputs").fetchall(), [receipt]
            )
            self.assertEqual(
                db.execute("SELECT grant_id,revision,source_id FROM grants").fetchall(),
                [("grant", 3, "")],
            )
            self.assertEqual(
                db.execute(
                    "SELECT session_id,generation,source_id FROM login_sessions"
                ).fetchall(),
                [("old", 2, "")],
            )
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_upgrade_from_released_and_player_histories(self):
        directory = Path(__file__).resolve().parents[2] / "sql"
        for history in ("release", "exchange-only", "player", "tampered"):
            with (
                self.subTest(history=history),
                closing(sqlite3.connect(":memory:")) as db,
            ):
                current = MigrationRunner(db, directory=directory)
                if history == "release":
                    before = [m for m in current.registered if m.version <= 310]
                else:
                    before = [m for m in current.registered if m.version <= 250]
                    for m in current.registered:
                        if m.version == 320 or (
                            m.version == 330 and history != "exchange-only"
                        ):
                            before.append(replace(m, version=m.version - 60))
                MigrationRunner(db, migrations=before).apply()
                if history != "release":
                    db.execute(
                        "INSERT INTO player_exchange_submissions VALUES('sample','pending',1)"
                    )
                if history == "tampered":
                    db.execute(
                        "UPDATE schema_migrations SET checksum = 'changed' WHERE version = 270"
                    )
                db.commit()

                def receipts():
                    return dict(
                        db.execute("SELECT name,applied_at FROM schema_migrations")
                    )

                previous = receipts()
                if history == "tampered":
                    with self.assertRaises(MigrationChecksumError):
                        current.apply()
                    self.assertEqual(
                        db.execute(
                            "SELECT max(version) FROM schema_migrations"
                        ).fetchone(),
                        (270,),
                    )
                    self.assertEqual(receipts(), previous)
                    continue
                self.assertEqual(current.apply(), 340)
                self.assertEqual(current.apply(), 340)
                self.assertEqual(
                    dict(db.execute("SELECT version,name FROM schema_migrations")),
                    {m.version: m.name for m in current.registered},
                )
                self.assertTrue(previous.items() <= receipts().items())
                self.assertEqual(
                    db.execute(
                        "SELECT attempt FROM player_exchange_submissions"
                    ).fetchall(),
                    [] if history == "release" else [("pending",)],
                )
                self.assertEqual(
                    db.execute("PRAGMA integrity_check").fetchone(), ("ok",)
                )
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
