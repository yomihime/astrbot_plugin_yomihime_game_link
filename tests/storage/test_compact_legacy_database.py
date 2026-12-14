import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from ygl_test_subject.core.contracts.subscriptions import ObservationCursor
from ygl_test_subject.infrastructure.sqlite.sub_rows import dump_row as _dump
from ygl_test_subject.infrastructure.sqlite.sub_rows import load_row as _load
from ygl_test_subject.scripts import compact_legacy_database as compact

from yomihime_game_link_sdk.storage import OwnerScope
from yomihime_game_link_sdk.subscriptions import (
    CollectionKey,
    NormalizedInput,
    Observation,
    ObservationCompleteness,
)


def cursor(key):
    return _dump(ObservationCursor(key, 1, ObservationCompleteness.PARTIAL, ("event",)))


def observation(db, key, payload, job="job"):
    collection = CollectionKey(
        "sample/game", job, 1, "source", NormalizedInput({}), OwnerScope.public()
    )
    now = datetime(2026, 1, 1, tzinfo=UTC)
    partial = payload.get("kind") == "public_event_projection"
    completeness = (
        ObservationCompleteness.PARTIAL if partial else ObservationCompleteness.COMPLETE
    )
    encoded = _dump(
        Observation(
            key,
            collection,
            1,
            now,
            now,
            completeness,
            ("event",) if partial else (),
            payload,
        )
    )
    db.execute(
        "INSERT INTO b04_observations VALUES (?,?,?,?,?,?)",
        (key, job, 1, completeness.value, json.dumps(payload), encoded),
    )


class CompactLegacyDatabaseTests(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.root = Path(sandbox.name)
        self.path = self.root / "runtime.sqlite3"
        with closing(sqlite3.connect(self.path)) as db:
            scripts = [
                compact.Migration.from_path(path)
                for path in compact.MIGRATIONS.glob("*.sql")
                if int(path.name[:4]) in compact.V012_VERSIONS
            ]
            compact.MigrationRunner(db, migrations=scripts).apply()
            db.execute(
                "INSERT INTO b04_collection_jobs(job_key,key_json,scope_kind,observation_id) VALUES ('job','{}','public','current')"
            )
            db.execute(
                "INSERT INTO b04_collection_jobs(job_key,key_json,scope_kind,observation_id) VALUES ('other','{}','public','background')"
            )
            db.execute(
                "INSERT INTO b04_background_jobs VALUES ('other','module','principal',1,'digest',1,1,1)"
            )
            db.execute(
                "INSERT INTO b04_subscriptions(subscription_id,revision,owner_id,scope_kind,status,record_json) VALUES ('s',1,'owner','public','active','{}')"
            )
            db.execute(
                "INSERT INTO b04_evaluation_states(subscription_id,revision,state_json,cursor_json) VALUES ('s',1,'{}',?)",
                (cursor("projection"),),
            )
            observation(
                db,
                "projection",
                {"kind": "public_event_projection", "source_observation_id": "older"},
            )
            observation(db, "older", {"content": "旧"})
            observation(db, "current", {})
            observation(db, "background", {}, job="other")
            for i in range(12):
                observation(db, str(i), {"discardable": "x" * 32_000})
            db.execute(
                "UPDATE managed_master_key SET generation=1,source='environment',key_check=? WHERE singleton=1",
                (bytes(range(256)),),
            )
            db.commit()

    def test_copy_preserves_legacy_schema_business_and_reference_closure(self):
        target = self.root / "candidate"
        original = self.path.read_bytes()
        with closing(
            sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)
        ) as source:
            source.execute("BEGIN")
            schema = compact._known_schema(source)
            keep = compact._retained(source)
            self.assertEqual(keep, {"current", "older", "projection", "background"})
            target.touch()
            compact._copy(source, self.path, target, schema, keep)
        self.assertEqual(original, self.path.read_bytes())
        self.assertLess(target.stat().st_size, self.path.stat().st_size)
        with closing(sqlite3.connect(target)) as db:
            self.assertEqual(compact._known_schema(db), schema)
            self.assertEqual(compact._retained(db), keep)
            stored = db.execute(
                "SELECT observation_json FROM b04_observations WHERE observation_id='projection'"
            ).fetchone()[0]
            self.assertEqual(_load(stored).payload["source_observation_id"], "older")
            self.assertEqual(
                _load(
                    db.execute(
                        "SELECT cursor_json FROM b04_evaluation_states"
                    ).fetchone()[0]
                ).covered_ids,
                ("event",),
            )
            self.assertEqual(
                {
                    r[0]
                    for r in db.execute("SELECT observation_id FROM b04_observations")
                },
                keep,
            )
            self.assertEqual(
                db.execute("SELECT key_check FROM managed_master_key").fetchone()[0],
                bytes(range(256)),
            )
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_online_cleanup_resumes_and_preserves_each_legacy_reference(self):
        from ygl_test_subject.infrastructure.sqlite.database import SQLiteDatabase
        from ygl_test_subject.infrastructure.sqlite.legacy_obs import (
            prune_legacy_observations,
        )

        async def exercise():
            db = SQLiteDatabase(self.path)
            try:
                await db.executor.initialize()
                checks = 0

                def interrupted():
                    nonlocal checks
                    checks += 1
                    if checks == 8:
                        raise asyncio.CancelledError

                with self.assertRaises(asyncio.CancelledError):
                    await prune_legacy_observations(db.executor, interrupted)
                removed = await prune_legacy_observations(db.executor, lambda: None)
                self.assertGreater(removed, 0)
                self.assertLess(removed, 12)
                self.assertEqual(
                    await prune_legacy_observations(db.executor, lambda: None), 0
                )
                self.assertEqual(
                    await db.executor.run_read(
                        lambda unit: {
                            row[0]
                            for row in unit.execute(
                                "SELECT observation_id FROM b04_observations"
                            )
                        }
                    ),
                    {"current", "older", "projection", "background"},
                )
            finally:
                await db.executor.close()

        asyncio.run(exercise())

    def test_unknown_schema_cursor_dangling_reference_and_fence(self):
        cases = [
            ("CREATE TABLE extra(x)", "unknown_schema_object"),
            (
                "UPDATE schema_migrations SET checksum='modified' WHERE version=0",
                "unsupported_migration_history",
            ),
            (
                "UPDATE private_storage_epoch SET state='fenced',operation_id='old'",
                "private_storage_transition",
            ),
            (
                "UPDATE b04_evaluation_states SET cursor_json='{}'",
                "unknown_evaluation_cursor",
            ),
            (
                "DELETE FROM b04_observations WHERE observation_id='older'",
                "invalid_or_dangling_snapshot",
            ),
        ]
        for query, error in cases:
            with self.subTest(error=error), closing(sqlite3.connect(self.path)) as db:
                db.execute("BEGIN")
                db.execute(query)
                with self.assertRaisesRegex(compact.Refused, error):
                    compact._known_schema(db)
                    compact._retained(db)
                db.rollback()

    def test_compact_upgraded_database_retains_post_upgrade_writes_and_composite_keys(
        self,
    ):
        target = self.root / "modern-candidate"
        with closing(sqlite3.connect(self.path)) as db:
            scripts = [
                compact.Migration.from_path(p)
                for p in compact.MIGRATIONS.glob("*.sql")
                if int(p.name[:4]) in compact.V012_VERSIONS + (260, 270)
            ]
            compact.MigrationRunner(db, migrations=scripts).apply()
            db.execute(
                "INSERT INTO collection_snapshots(snapshot_id,job_key,data_version,completeness,"
                "collected_at,covered_ids_json,payload_json,payload_bytes,shared_records)"
                " VALUES ('latest','job',1,'complete','today','[]','{}',2,1)"
            )
            db.execute(
                "UPDATE b04_collection_jobs SET observation_id=NULL,current_snapshot_id='latest' WHERE job_key='job'"
            )
            db.execute(
                "UPDATE b04_evaluation_states SET cursor_json='null',snapshot_id='latest',revision=2"
            )
            for index, digest in enumerate(("a" * 64, "b" * 64)):
                db.execute(
                    "INSERT INTO snapshot_parts VALUES ('job',?,?,?)",
                    (digest, str(index), 1),
                )
                db.execute(
                    "INSERT INTO snapshot_part_refs VALUES ('latest',?,'job',?)",
                    (index, digest),
                )
            db.commit()
            schema = compact._known_schema(db)
            keep = compact._retained(db, upgraded=True)
            self.assertEqual(keep, {"background"})
            target.touch()
            compact._copy(db, self.path, target, schema, keep)
        with closing(sqlite3.connect(target)) as db:
            self.assertEqual(compact._known_schema(db), schema)
            self.assertEqual(
                db.execute("SELECT MAX(version) FROM schema_migrations").fetchone(),
                (270,),
            )
            self.assertEqual(
                db.execute(
                    "SELECT snapshot_id,revision FROM b04_evaluation_states"
                ).fetchone(),
                ("latest", 2),
            )
            self.assertEqual(
                db.execute(
                    "SELECT r.position,p.payload_json FROM snapshot_part_refs r "
                    "JOIN snapshot_parts p USING(job_key,part_digest) ORDER BY r.position"
                ).fetchall(),
                [(0, "0"), (1, "1")],
            )
            self.assertEqual(
                db.execute("SELECT observation_id FROM b04_observations").fetchall(),
                [("background",)],
            )

    def test_scoped_resource_paths_survive_current_schema_compaction(self):
        target = self.root / "paths-candidate"
        rows = [
            ("asset_a", '["public",null,null,null]', "cache/core/raw/icon.png", 1),
            (
                "asset_a",
                '["user","local",null,null]',
                "resources/core/assets/af20.bin",
                0,
            ),
        ]
        with closing(sqlite3.connect(self.path)) as db:
            compact.MigrationRunner(db, directory=compact.MIGRATIONS).apply()
            db.executemany("INSERT INTO resource_paths VALUES (?,?,?,?)", rows)
            db.execute(
                "UPDATE nightly_gc_state SET completed_day='2026-12-10',continuing_reclaim=1"
            )
            nightly_state = db.execute("SELECT * FROM nightly_gc_state").fetchall()
            db.commit()
            target.touch()
            schema = compact._known_schema(db)
            compact._copy(
                db, self.path, target, schema, compact._retained(db, upgraded=True)
            )
        with closing(sqlite3.connect(target)) as db:
            self.assertEqual(compact._known_schema(db), schema)
            self.assertEqual(
                db.execute("SELECT max(version) FROM schema_migrations").fetchone(),
                (340,),
            )
            self.assertEqual(db.execute("PRAGMA auto_vacuum").fetchone(), (2,))
            self.assertEqual(
                db.execute("SELECT * FROM nightly_gc_state").fetchall(), nightly_state
            )
            self.assertEqual(
                db.execute(
                    "SELECT * FROM resource_paths ORDER BY scope_key"
                ).fetchall(),
                rows,
            )

    def test_cache_budget_backfill_and_post_upgrade_writes_survive_compaction(self):
        target = self.root / "budget-candidate"
        insert = (
            "INSERT INTO cache_entries(rowid,cache_key,visibility,payload_json,expires_at,revision) "
            "VALUES (?,?,'public','{}','2027-01-01',?)"
        )
        with closing(sqlite3.connect(self.path)) as db:
            db.executemany(insert, [(22, "old", 25), (37, "pending", 26)])
            db.commit()
            scripts = [
                compact.Migration.from_path(path)
                for path in compact.MIGRATIONS.glob("*.sql")
                if int(path.name[:4]) <= 280
            ]
            compact.MigrationRunner(db, migrations=scripts).apply()
            db.execute("UPDATE cache_entries SET accounted_bytes=2 WHERE rowid=22")
            db.execute("UPDATE cache_budget_state SET scan_after=22")
            db.execute(insert, (44, "new", 39))
            db.execute(
                "UPDATE cache_public_access SET used_at=100 WHERE cache_key='old'"
            )
            db.execute(
                "UPDATE cache_public_access SET used_at=101 WHERE cache_key='new'"
            )
            db.execute("UPDATE cache_revision_floor SET retired_revision=19")
            db.commit()
            target.touch()
            compact._copy(
                db,
                self.path,
                target,
                compact._known_schema(db),
                compact._retained(db, upgraded=True),
            )
        with closing(sqlite3.connect(target)) as db:
            self.assertEqual(
                db.execute("SELECT max(version) FROM schema_migrations").fetchone(),
                (280,),
            )
            self.assertEqual(
                db.execute(
                    "SELECT rowid,accounted_bytes FROM cache_entries ORDER BY rowid"
                ).fetchall(),
                [(22, 2), (37, None), (44, 2)],
            )
            self.assertEqual(
                db.execute("SELECT * FROM cache_budget_state").fetchone(),
                (1, 4, 2, 22, 37, 0),
            )
            self.assertEqual(
                db.execute(
                    "SELECT * FROM cache_public_access ORDER BY used_at"
                ).fetchall(),
                [("old", 100), ("new", 101)],
            )
            self.assertEqual(
                db.execute(
                    "SELECT retired_revision FROM cache_revision_floor"
                ).fetchone(),
                (19,),
            )
            db.execute("DELETE FROM cache_entries WHERE rowid=44")
            self.assertEqual(
                db.execute(
                    "SELECT total_bytes,entry_count FROM cache_budget_state"
                ).fetchone(),
                (2, 1),
            )
            self.assertEqual(
                db.execute(
                    "SELECT retired_revision FROM cache_revision_floor"
                ).fetchone(),
                (39,),
            )

    @unittest.skipUnless(os.name == "nt", "Windows known-folder layout")
    def test_windows_legacy_plan_accepts_empty_scaffolding_but_rejects_selectors(self):
        from ygl_test_subject.infrastructure.windows import private as private_storage

        local = self.root / "profile"
        instance = (
            local
            / "yomihime-game-link"
            / "instances"
            / compact.instance_identity(self.root)
        )
        (instance / "storage").mkdir(parents=True)
        with patch.object(
            private_storage, "current_user_local_app_data", return_value=local
        ):
            self.assertEqual(compact.run(self.root)["schema_version"], 250)
            (instance / "active.json").write_text("{}")
            with self.assertRaisesRegex(compact.Refused, "ambiguous_layout"):
                compact.run(self.root)

    def test_journal_refused_and_output_never_overwritten(self):
        sidecar = Path(str(self.path) + "-journal")
        sidecar.touch()
        with self.assertRaisesRegex(compact.Refused, "journal_or_wal_present"):
            compact._check_offline_file(self.path)
        sidecar.unlink()
        # Exercise the common CLI path independently of the native OS ACL fixture.
        with patch.object(compact, "_source_file", return_value=self.path):
            self.assertEqual(compact.run(self.root)["retained"], 4)
            with self.assertRaisesRegex(compact.Refused, "new_candidate"):
                compact.run(self.root, self.path)

    def test_offline_conversion_preserves_rows_and_only_rebuilds_once(self):
        with closing(sqlite3.connect(self.path)) as db:
            compact.MigrationRunner(db, directory=compact.MIGRATIONS).apply()
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE spare(value BLOB)")
            db.execute("INSERT INTO spare VALUES(zeroblob(2097152))")
            db.execute("DELETE FROM spare")
            db.execute("UPDATE cache_budget_state SET scan_through=1")
            db.commit()
        with self.assertRaisesRegex(compact.Refused, "cache_backfill_pending"):
            compact.enable_incremental(self.path)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("UPDATE cache_budget_state SET scan_through=NULL")
            db.commit()
        result = compact.enable_incremental(self.path)
        self.assertTrue(result["rebuilt"])
        self.assertEqual(result["after_bytes"], self.path.stat().st_size)
        self.assertLess(result["after_bytes"], result["before_bytes"])
        self.assertFalse(compact.enable_incremental(self.path)["rebuilt"])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA auto_vacuum").fetchone(), (2,))
            self.assertEqual(
                db.execute("SELECT count(*) FROM b04_observations").fetchone(), (16,)
            )
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    @unittest.skipUnless(os.name == "posix", "POSIX directory access and publication")
    def test_plan_then_publish_private_candidate(self):
        with tempfile.TemporaryDirectory() as outside:
            output = Path(outside) / "private" / "candidate.db"
            plan = compact.run(self.root)
            self.assertEqual(plan["observations"], 16)
            self.assertFalse(output.parent.exists())
            result = compact.run(self.root, output)
            self.assertEqual(result["candidate_bytes"], output.stat().st_size)
            self.assertEqual(output.stat().st_mode & 0o077, 0)
            with self.assertRaisesRegex(compact.Refused, "new_candidate"):
                compact.run(self.root, output)


if __name__ == "__main__":
    unittest.main()
