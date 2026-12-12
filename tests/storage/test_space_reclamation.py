import asyncio
import sqlite3
import threading
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from ygl_test_subject.bootstrap.coordinator import CoordinatorKernelV1
from ygl_test_subject.infrastructure.sqlite import reclaim as space_reclamation
from ygl_test_subject.infrastructure.sqlite.database import (
    SQLiteDatabase,
    SQLiteUnitOfWork,
)
from ygl_test_subject.services.runtime_effect_gate import (
    EffectRejected,
    RuntimeEffectGate,
)


class _SpaceReclamationFixture(unittest.IsolatedAsyncioTestCase):
    legacy = False

    async def asyncSetUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "runtime.sqlite3"
        if self.legacy:
            with closing(sqlite3.connect(self.path)) as connection:
                connection.execute("PRAGMA auto_vacuum=NONE")
                connection.execute("CREATE TABLE old_schema_marker(id INTEGER)")
        self.db = SQLiteDatabase(self.path)
        await self.db.executor.initialize()
        self.addAsyncCleanup(self.db.executor.close)
        self.enterContext(
            patch.object(space_reclamation, "_MIN_FREE_BYTES", 512 * 1024)
        )
        with closing(self.db.connect()) as connection:
            connection.execute("CREATE TABLE gc_sample(k INTEGER PRIMARY KEY,v BLOB)")
            connection.execute("INSERT INTO gc_sample VALUES(1,x'002aff')")
            connection.execute("INSERT INTO gc_sample VALUES(2,zeroblob(2097152))")
            connection.execute("DELETE FROM gc_sample WHERE k=2")
            self.assertEqual(
                connection.execute("PRAGMA auto_vacuum").fetchone()[0],
                0 if self.legacy else 2,
            )
        self.original = self.path.stat().st_size

    def assert_preserved(self):
        with closing(self.db.connect()) as connection:
            self.assertEqual(
                [tuple(row) for row in connection.execute("SELECT * FROM gc_sample")],
                [(1, b"\x00\x2a\xff")],
            )
            self.assertEqual(
                connection.execute("PRAGMA integrity_check").fetchone()[0], "ok"
            )
            self.assertFalse(connection.execute("PRAGMA foreign_key_check").fetchall())

    async def bind_gate(self, current):
        kernel = CoordinatorKernelV1()
        scope = (self.path.parent, object())
        receipt = await kernel.acquire_core(scope, object(), 0, "a" * 64)
        token = receipt["owner_token"]

        async def release():
            async def done():
                return True

            kernel.sync_fence(
                scope,
                token,
                done,
                done,
                lambda token, _: dict(
                    owner_token=token,
                    tracked_inflight=0,
                    cleanup_complete=True,
                    durable_fence=True,
                    resources_closed=True,
                ),
            )
            await kernel.await_quiet(scope, token)
            self.assertTrue(kernel.release_scope(scope, token))

        self.addAsyncCleanup(release)
        with closing(self.db.connect()) as db:
            db.execute(
                "INSERT INTO runtime_owners VALUES ('core',?,1,0,1,1,0,?,?)",
                (token, "a" * 64, kernel.boot_id),
            )
        gate = RuntimeEffectGate(kernel, scope, token, 1, installation_guard=current)
        self.db.executor.bind_effect_guard(gate)
        return gate


class SpaceReclamationTests(_SpaceReclamationFixture):
    legacy = True

    async def test_reclaims_existing_free_pages_once_without_deleting_any_rows(self):
        status, recovered = await self.db.executor.reclaim_free_space()
        self.assertEqual(status, "compacted")
        self.assertGreater(recovered, 2_000_000)
        self.assertEqual(recovered, self.original - self.path.stat().st_size)
        with closing(self.db.connect()) as connection:
            self.assertEqual(connection.execute("PRAGMA auto_vacuum").fetchone()[0], 2)
        with patch.object(space_reclamation, "compact", side_effect=AssertionError):
            self.assertEqual(await self.db.executor.reclaim_free_space(), ("idle", 0))
        self.assert_preserved()

    async def test_active_cache_backfill_and_low_disk_leave_file_in_place(self):
        with closing(self.db.connect()) as connection:
            connection.execute("UPDATE cache_budget_state SET scan_through=100")
            self.assertEqual(await self.db.executor.reclaim_free_space(), ("idle", 0))
            connection.execute("UPDATE cache_budget_state SET scan_through=NULL")
        with patch.object(
            space_reclamation.shutil, "disk_usage", return_value=SimpleNamespace(free=0)
        ):
            self.assertEqual(
                await self.db.executor.reclaim_free_space(), ("low_space", 0)
            )
        self.assertEqual(self.path.stat().st_size, self.original)
        self.assert_preserved()

    async def test_busy_external_reader_defers_then_retries(self):
        with closing(self.db.connect()) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT v FROM gc_sample").fetchall()
            self.assertEqual(await self.db.executor.reclaim_free_space(), ("busy", 0))
        self.assertEqual(self.path.stat().st_size, self.original)
        self.assertEqual((await self.db.executor.reclaim_free_space())[0], "compacted")
        self.assert_preserved()

    async def test_active_legacy_cleanup_and_large_live_data_defer_rebuild(self):
        async with self.db.executor.space_maintenance_lock:
            self.assertEqual(await self.db.executor.reclaim_free_space(), ("busy", 0))
        with (
            patch.object(space_reclamation, "_MAX_REBUILD_BYTES", 1024),
            patch.object(space_reclamation, "compact", side_effect=AssertionError),
        ):
            self.assertEqual(
                await self.db.executor.reclaim_free_space(), ("offline_required", 0)
            )
        self.assertEqual(self.path.stat().st_size, self.original)

    async def test_cancellation_drains_and_releases_exclusive_lock(self):
        entered, release = threading.Event(), threading.Event()
        original_usage = space_reclamation.shutil.disk_usage

        def observe_lock(path):
            entered.set()
            if not release.wait(3):
                raise TimeoutError("test worker was not released")
            return original_usage(path)

        with patch.object(
            space_reclamation.shutil, "disk_usage", side_effect=observe_lock
        ):
            task = asyncio.create_task(self.db.executor.reclaim_free_space())
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                task.cancel()
                await asyncio.sleep(0)
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(self.path.stat().st_size, self.original)
        self.assertEqual((await self.db.executor.reclaim_free_space())[0], "compacted")
        self.assert_preserved()

    async def test_installation_replaced_after_preflight_commit_prevents_vacuum(self):
        current = threading.Event()
        current.set()
        await self.bind_gate(current.is_set)
        commit = SQLiteUnitOfWork.commit_sync

        def revoke_after_commit(unit):
            commit(unit)
            if unit.begin_mode == "EXCLUSIVE":
                current.clear()

        with patch.object(SQLiteUnitOfWork, "commit_sync", revoke_after_commit):
            with self.assertRaises(EffectRejected):
                await self.db.executor.reclaim_free_space()
        self.assertFalse(current.is_set())
        self.assertEqual(self.path.stat().st_size, self.original)
        self.assert_preserved()

    async def test_gate_closed_during_vacuum_interrupts_native_statement(self):
        gate = await self.bind_gate(lambda: True)
        connect = self.db.connect

        def observed_connection():
            connection = connect()
            connection.set_trace_callback(
                lambda sql: gate.close() if sql == "VACUUM" else None
            )
            return connection

        with patch.object(self.db, "connect", observed_connection):
            with self.assertRaises(EffectRejected):
                await self.db.executor.reclaim_free_space()
        self.assertFalse(gate.accepting)
        self.assertEqual(self.path.stat().st_size, self.original)
        self.assert_preserved()


class IncrementalReclamationTests(_SpaceReclamationFixture):
    async def test_fenced_boot_cannot_write_incremental_header(self):
        @contextmanager
        def reject():
            raise EffectRejected()
            yield

        path = self.path.with_name("not-activated.sqlite3")
        database = SQLiteDatabase(path, migration_commit_guard=reject)
        with self.assertRaises(EffectRejected):
            database.initialize()
        self.assertEqual(path.stat().st_size, 0)

    async def test_large_live_database_reclaims_in_bounded_slices(self):
        # Exercise the large-live branch without bloating every test run.
        budget = 128 * 1024
        with (
            patch.object(space_reclamation, "_MAX_REBUILD_BYTES", 1024),
            patch.object(space_reclamation, "_SLICE_BYTES", budget),
        ):
            total = 0
            status = "initial"
            for _ in range(32):
                before = self.path.stat().st_size
                status, recovered = await self.db.executor.reclaim_free_space(
                    continuing=status == "partial"
                )
                self.assertIn(status, {"partial", "compacted"})
                self.assertEqual(recovered, before - self.path.stat().st_size)
                self.assertGreater(recovered, 0)
                # Returning an unused pointer-map page can shrink one extra page.
                self.assertLessEqual(recovered, budget + 4096)
                total += recovered
                if status == "compacted":
                    break
                # Application jobs run between exclusive slices.
                self.assertEqual(
                    await self.db.executor.run_read(
                        lambda u: u.execute("SELECT k FROM gc_sample").fetchone()[0]
                    ),
                    1,
                )
            self.assertEqual(status, "compacted")
            self.assertGreater(total, 2_000_000)
            self.assertEqual(await self.db.executor.reclaim_free_space(), ("idle", 0))
        self.assert_preserved()

    async def test_elapsed_time_can_end_a_slice_before_page_limit(self):
        with patch.object(space_reclamation, "_SLICE_SECONDS", 0):
            status, recovered = await self.db.executor.reclaim_free_space()
        self.assertEqual(status, "partial")
        self.assertGreater(recovered, 0)
        self.assertLess(recovered, 64 * 1024)
        self.assertEqual(recovered, self.original - self.path.stat().st_size)
        self.assert_preserved()

    async def test_gate_closed_during_incremental_move_rolls_back(self):
        gate = await self.bind_gate(lambda: True)
        connect = self.db.connect

        def observed_connection():
            connection = connect()
            connection.set_trace_callback(
                lambda sql: gate.close()
                if sql.startswith("PRAGMA incremental_vacuum(")
                else None
            )
            return connection

        with patch.object(self.db, "connect", observed_connection):
            with self.assertRaises(EffectRejected):
                await self.db.executor.reclaim_free_space()
        self.assertEqual(self.path.stat().st_size, self.original)
        self.assert_preserved()

    async def test_cancel_before_incremental_slice_commit_rolls_it_back(self):
        moved, release = threading.Event(), threading.Event()
        connect = self.db.connect

        def observed_connection():
            connection = connect()

            def trace(sql):
                if sql.startswith("PRAGMA incremental_vacuum("):
                    moved.set()
                    release.wait(3)

            connection.set_trace_callback(trace)
            return connection

        with patch.object(self.db, "connect", observed_connection):
            task = asyncio.create_task(self.db.executor.reclaim_free_space())
            try:
                self.assertTrue(await asyncio.to_thread(moved.wait, 3))
                task.cancel()
                await asyncio.sleep(0)
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(self.path.stat().st_size, self.original)
        self.assert_preserved()

    async def test_full_mode_keeps_its_native_truncation(self):
        with closing(self.db.connect()) as connection:
            connection.execute("PRAGMA auto_vacuum=FULL")
            connection.execute("UPDATE gc_sample SET v=v")
            self.assertEqual(
                connection.execute("PRAGMA freelist_count").fetchone()[0], 0
            )
        self.assertEqual(await self.db.executor.reclaim_free_space(), ("idle", 0))
        with closing(self.db.connect()) as connection:
            self.assertEqual(connection.execute("PRAGMA auto_vacuum").fetchone()[0], 1)
        self.assert_preserved()

    async def test_wal_reports_observed_main_file_reduction(self):
        with closing(self.db.connect()) as connection:
            connection.execute("PRAGMA journal_mode=WAL").fetchone()
        total = 0
        with patch.object(space_reclamation, "_SLICE_BYTES", 512 * 1024):
            while True:
                before = self.path.stat().st_size
                status, recovered = await self.db.executor.reclaim_free_space(
                    continuing=total > 0
                )
                self.assertEqual(recovered, before - self.path.stat().st_size)
                self.assertGreater(recovered, 0)
                if total == 0:
                    self.assertEqual(status, "partial")
                total += recovered
                if status == "compacted":
                    break
                self.assertEqual(status, "partial")
        self.assertGreater(total, 2_000_000)
        self.assertEqual(total, self.original - self.path.stat().st_size)
        self.assert_preserved()
