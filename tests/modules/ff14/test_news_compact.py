"""Public checkpoints with synthetic HTTP and an isolated SQLite database."""

import json
import sqlite3
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from ygl_test_subject.core.contracts.subscriptions import validate_evaluation_decision
from ygl_test_subject.infrastructure.sqlite import snapshots as collection_snapshots
from ygl_test_subject.infrastructure.sqlite.migrations import MigrationRunner
from ygl_test_subject.infrastructure.sqlite.sub_rows import dump_row as _dump
from ygl_test_subject.infrastructure.sqlite.sub_rows import load_row as _load
from ygl_test_subject.infrastructure.sqlite.sub_rows import put_job as _put_job
from ygl_test_subject.modules.ff14.features.news import (
    RECENT_DETAILS,
    NewsCollector,
    NewsEvaluator,
    article,
)

from tests.modules.ff14.test_news import (
    INVOCATION,
    KEY,
    NOW,
    VIEW,
    observation,
    page,
    row,
)
from yomihime_game_link_sdk.services import HttpResponse
from yomihime_game_link_sdk.subscriptions import CollectionView, EvaluationState


class Archive:
    def __init__(self, size):
        self.ids = list(range(size, 0, -1))
        self.body = "公告正文" * 256
        self.edits = {}

    def detail(self, key):
        return row(key, Content=self.edits.get(key, self.body))

    async def fetch(self, request):
        query = dict(request.query)
        if request.path.endswith("newsList"):
            start = int(query["pageIndex"]) * 50
            ids = self.ids[start : start + 50]
            data = page(
                [
                    {"Id": key, "Title": f"Synthetic news {key}", "CategoryCode": 8325}
                    for key in ids
                ],
                pages=(len(self.ids) + 49) // 50,
                total=len(self.ids),
            )
        else:
            data = {"Code": "0", "Data": self.detail(int(query["id"]))}
        return HttpResponse(200, {}, json.dumps(data).encode())

    async def poll(self, previous):
        services = SimpleNamespace(
            scopes=SimpleNamespace(
                bind=AsyncMock(return_value=SimpleNamespace(http=self))
            )
        )
        return await NewsCollector(services, clock=lambda: NOW).collect(
            CollectionView(KEY, invocation=INVOCATION), KEY.parameters, previous
        )


def evaluate(current, state=None, previous=None):
    decision = NewsEvaluator().evaluate_checkpoint(
        VIEW,
        current,
        EvaluationState(1, state) if state is not None else None,
        previous,
    )
    return validate_evaluation_decision(VIEW, current, decision)


class CompactNewsTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_legacy_directory_migrates_once_and_reuses_fifty_sqlite_parts(
        self,
    ):
        archive = Archive(1600)
        # All legacy articles have full verified details and lack part digests.
        template = article(archive.detail(1))
        articles = [
            {
                **template,
                "id": str(key),
                "title": f"Synthetic news {key}",
                "version": article(archive.detail(key))["version"],
                "revision": 4,
            }
            for key in archive.ids
        ]
        previous = replace(observation([]), payload={"articles": articles})
        old_state = {
            "schema": 4,
            "seen": [r["id"] for r in articles],
            "last_revisions": {r["id"]: 4 for r in articles},
            "pending": [],
        }
        current = await archive.poll(previous)
        decision = evaluate(current, old_state, previous)
        self.assertEqual(decision.events, ())
        self.assertEqual(set(decision.state), {"schema", "pending"})
        self.assertEqual(
            [r["id"] for r in current.payload["articles"] if "detail_digest" in r],
            [str(i) for i in archive.ids[:RECENT_DETAILS]],
        )
        self.assertTrue(
            all(
                set(r) == {"id", "version", "revision"}
                for r in current.payload["articles"][RECENT_DETAILS:]
            )
        )
        self.assertLess(
            len(_dump(current.payload).encode()),
            len(_dump(previous.payload).encode()) // 10,
        )

        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        MigrationRunner(
            db,
            directory=Path(__file__).resolve().parents[3] / "sql",
        ).apply()
        job = _put_job(db, KEY)
        collection_snapshots.save_snapshot(db, current, job, _dump)
        pinned = collection_snapshots.read_snapshot(
            db, KEY, job, current.observation_id, None, _load
        )
        again = await archive.poll(pinned)
        self.assertEqual(evaluate(again, decision.state, pinned).events, ())
        collection_snapshots.save_snapshot(db, again, job, _dump)
        self.assertEqual(
            db.execute("SELECT COUNT(*) FROM snapshot_parts").fetchone()[0],
            RECENT_DETAILS,
        )
        self.assertEqual(
            db.execute("SELECT COUNT(*) FROM snapshot_part_refs").fetchone()[0],
            RECENT_DETAILS * 2,
        )

    async def test_compact_archive_edit_survives_delayed_evaluation_and_does_not_replay(
        self,
    ):
        archive = Archive(100)
        old = observation([archive.detail(key) for key in archive.ids])
        first = await archive.poll(old)
        baseline = evaluate(first)
        # Seed from an actual collector workset: the unchanged headline and
        # list leave the archive edit to the bounded detail rotation.
        archive.edits[1] = "新增条款。"
        current = first
        for _ in range(18):
            previous = current
            current = await archive.poll(previous)
            changed = next(r for r in current.payload["articles"] if r["id"] == "1")
            if changed["revision"] == 2:
                break
        self.assertEqual(changed["summary"], "新增条款。")
        immediate = evaluate(current, baseline.state, first)
        self.assertEqual(len(immediate.events), 1)
        self.assertEqual(immediate.events[0].display_data.title, "Synthetic news 1")
        later = await archive.poll(current)
        compact = next(r for r in later.payload["articles"] if r["id"] == "1")
        self.assertEqual(set(compact), {"id", "version", "revision"})
        resumed = evaluate(later, baseline.state, first)
        self.assertEqual(
            [e.event_key for e in resumed.events],
            [e.event_key for e in immediate.events],
        )
        self.assertTrue(
            resumed.events[0].display_data.ordered_blocks[1].links[0].url.endswith("/1")
        )
        self.assertEqual(evaluate(later, resumed.state, later).events, ())

    async def test_pending_new_detail_is_sent_once_and_silent_for_a_new_subscriber(
        self,
    ):
        archive = Archive(55)
        old = await archive.poll(None)
        baseline = evaluate(old)
        archive.ids[0:0] = list(range(90, 70, -1))
        current = await archive.poll(old)
        waiting = evaluate(current, baseline.state, old)
        just_subscribed = evaluate(current)
        self.assertEqual(just_subscribed.events, ())
        self.assertEqual(len(waiting.state["awaiting"]), 8)
        events = list(waiting.events)
        for _ in range(8):
            previous = current
            current = await archive.poll(previous)
            waiting = evaluate(current, _load(_dump(waiting.state)), previous)
            just_subscribed = evaluate(current, just_subscribed.state, previous)
            self.assertEqual(just_subscribed.events, ())
            events.extend(waiting.events)
        self.assertEqual(
            [event.event_key.split(":")[3] for event in events],
            [str(key) for key in range(90, 70, -1)],
        )
        self.assertEqual(set(waiting.state), {"schema", "pending"})

    async def test_head_change_during_rotation_postpones_forgetting_until_stable(self):
        archive = Archive(402)
        old = observation([archive.detail(key) for key in archive.ids])
        current = await archive.poll(old)
        archive.ids.remove(1)
        archive.ids.insert(0, 500)
        for _ in range(2):
            current = await archive.poll(current)
        self.assertEqual(current.payload["coverage"]["next_page"], 1)
        self.assertIn("1", {r["id"] for r in current.payload["articles"]})
        for _ in range(3):
            current = await archive.poll(current)
        self.assertEqual(current.payload["coverage"]["next_page"], 1)
        self.assertNotIn("1", {r["id"] for r in current.payload["articles"]})
