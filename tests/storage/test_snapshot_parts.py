"""Durable news records across real SQLite snapshot publication and reclamation."""

import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from ygl_test_subject.infrastructure.sqlite import snapshots as collection_snapshots
from ygl_test_subject.infrastructure.sqlite.migrations import MigrationRunner
from ygl_test_subject.infrastructure.sqlite.sub_rows import dump_row as _dump
from ygl_test_subject.infrastructure.sqlite.sub_rows import load_row as _load
from ygl_test_subject.infrastructure.sqlite.sub_rows import put_job as _put_job

from tests.modules.ff14 import test_news as fixture
from yomihime_game_link_sdk.storage import OwnerScope


class SnapshotPartsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "test.db"
        self.open()
        migrations = Path(__file__).resolve().parents[2] / "sql"
        MigrationRunner(self.db, directory=migrations).apply()
        self.job = _put_job(self.db, fixture.KEY)
        self.base = fixture.observation([])

    def open(self):
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")

    async def collect(self, body, prior=None, **changes):
        listing = fixture.page([fixture.row(7)])
        source = SimpleNamespace()
        collector = fixture.NewsCollector(source)
        collector._page = AsyncMock(return_value=listing)
        collector._json = AsyncMock(
            return_value={"Code": "0", "Data": fixture.row(7, Content=body, **changes)}
        )
        return await collector._read(None, known_ids=["7"], prior=prior)

    def publish(self, identity, payload, encode=_dump):
        obj = replace(
            self.base, observation_id=identity, covered_ids=("7",), payload=payload
        )
        with self.db:
            collection_snapshots.save_snapshot(self.db, obj, self.job, encode)
            self.db.execute(
                "UPDATE b04_collection_jobs SET current_snapshot_id=? WHERE job_key=?",
                (identity, self.job),
            )
            collection_snapshots.prune_snapshots(self.db, 4)

    def read(self, identity):
        return collection_snapshots.read_snapshot(
            self.db, fixture.KEY, self.job, identity, None, _load
        )

    async def test_durable_lagging_cursor_shares_one_record_for_a_thousand_rounds(self):
        self.db.executescript("""
            CREATE TEMP TABLE counts (inserts INTEGER, deletes INTEGER);
            INSERT INTO counts VALUES (0,0);
            CREATE TEMP TRIGGER count_insert AFTER INSERT ON snapshot_parts
            BEGIN UPDATE counts SET inserts=inserts+1; END;
            CREATE TEMP TRIGGER count_delete AFTER DELETE ON snapshot_parts
            BEGIN UPDATE counts SET deletes=deletes+1; END;
        """)
        initial = await self.collect("最初的正文。")
        self.publish("first", initial)
        self.db.execute(
            "INSERT INTO b04_subscriptions(subscription_id,revision,owner_id,scope_kind,status,record_json) VALUES('lagging',1,'user','public','active','{}')"
        )
        self.db.execute(
            "INSERT INTO b04_evaluation_states(subscription_id,revision,state_json,cursor_json,snapshot_id) VALUES('lagging',1,'{}','null','first')"
        )
        stable = await self.collect("最初的正文。", self.read("first").payload)

        def no_body_encoding(value):
            text = _dump(value)
            self.assertNotIn("最初的正文", text)
            return text

        for tick in range(1000):
            self.publish(
                f"steady-{tick}", {**stable, "poll_round": tick + 2}, no_body_encoding
            )
        self.assertEqual(
            tuple(self.db.execute("SELECT * FROM counts").fetchone()), (1, 0)
        )
        changed = await self.collect("修改后的正文。", self.read("steady-999").payload)
        self.publish("edited", changed)
        self.assertEqual(
            tuple(self.db.execute("SELECT * FROM counts").fetchone()), (2, 0)
        )
        self.assertEqual(
            self.read("first").payload["articles"][0]["body_snapshot"], "最初的正文。"
        )
        self.assertEqual(
            self.read("edited").payload["articles"][0]["body_snapshot"],
            "修改后的正文。",
        )
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM collection_snapshots").fetchone()[0],
            2,
        )
        self.db.execute(
            "UPDATE b04_evaluation_states SET snapshot_id='edited' WHERE subscription_id='lagging'"
        )
        collection_snapshots.prune_snapshots(self.db, 4)
        self.assertEqual(
            tuple(self.db.execute("SELECT * FROM counts").fetchone()), (2, 1)
        )
        self.db.commit()
        self.db.close()
        self.open()
        self.assertEqual(self.read("edited").payload["articles"][0]["revision"], 2)
        self.assertFalse(self.db.execute("PRAGMA foreign_key_check").fetchall())

    async def test_changed_metadata_same_revision_is_exact_and_rollback_is_atomic(self):
        first = await self.collect("正文。")
        self.publish("first", first)
        before = self.read("first").payload
        second = await self.collect("正文。", before, PublishDate="2026/11/07 11:00:00")
        old, new = before["articles"][0], second["articles"][0]
        self.assertEqual(old["revision"], new["revision"])
        self.assertEqual(old["detail_digest"], new["detail_digest"])
        edited = await self.collect("中断的修改。", before)
        with self.assertRaises(RuntimeError), self.db:
            collection_snapshots.save_snapshot(
                self.db,
                replace(self.base, observation_id="interrupted", payload=edited),
                self.job,
                _dump,
            )
            raise RuntimeError("interrupt before publication")
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM snapshot_parts").fetchone()[0], 1
        )
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM snapshot_part_refs").fetchone()[0], 1
        )
        self.publish("second", second)
        self.assertEqual(
            self.read("second").payload["articles"][0]["published"], new["published"]
        )
        damaged = {**new, "detail_digest": "a" * 64}
        with self.assertRaisesRegex(ValueError, "does not match digest"):
            self.publish("damaged", {**second, "articles": [damaged]})
        self.assertFalse(self.db.execute("PRAGMA foreign_key_check").fetchall())

    def test_reads_preexisting_v1_parts_without_running_the_collector(self):
        body = '{"id":"7"}'
        digest = "389bf6f649e1a6dca027ed7b7d5124457a00a16e130fe39e18474dccf85094b9"
        payload = '{"articles":[[{"list_signature":"old","published":"2026-12-01"}]]}'
        with self.db:
            self.db.execute(
                "INSERT INTO snapshot_parts VALUES (?,?,?,?)",
                (self.job, digest, body, len(body)),
            )
            self.db.execute(
                "INSERT INTO collection_snapshots "
                "(snapshot_id,job_key,data_version,completeness,collected_at,"
                "covered_ids_json,payload_json,payload_bytes,shared_records) "
                "VALUES ('legacy',?,1,'complete','2026-12-01T00:00:00+00:00',"
                "'[]',?,?,1)",
                (self.job, payload, len(payload)),
            )
            self.db.execute(
                "INSERT INTO snapshot_part_refs VALUES ('legacy',0,?,?)",
                (self.job, digest),
            )

        (item,) = self.read("legacy").payload["articles"]
        self.assertEqual(
            dict(item),
            {
                "id": "7",
                "list_signature": "old",
                "published": "2026-12-01",
                "detail_digest": digest,
            },
        )

    def test_another_key_or_private_scope_keeps_arbitrary_payload_opaque(self):
        payload = {
            "layout": "record_array_v1",
            "payload": {"articles": [None]},
            "articles": [{"detail_digest": "bad"}],
        }
        for i, key in enumerate(
            (
                replace(fixture.KEY, module_id="other/other"),
                replace(fixture.KEY, source_id="other_source"),
                replace(fixture.KEY, key_version=2),
                replace(fixture.KEY, collector_id="other.collect"),
                replace(fixture.KEY, scope=OwnerScope.user("user")),
            )
        ):
            job = _put_job(self.db, key)
            obs = replace(
                self.base, key=key, observation_id=f"opaque-{i}", payload=payload
            )
            with self.db:
                collection_snapshots.save_snapshot(self.db, obs, job, _dump)
            actual = collection_snapshots.read_snapshot(
                self.db, key, job, obs.observation_id, None, _load
            )
            self.assertEqual(_dump(actual.payload), _dump(payload))
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM snapshot_parts").fetchone()[0], 0
        )
