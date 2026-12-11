import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from ygl_test_subject.infrastructure.sqlite import space_reclamation
from ygl_test_subject.infrastructure.sqlite.database import SQLiteDatabase
from ygl_test_subject.services.core_runtime import CoreRuntime
from ygl_test_subject.services.nightly_gc import NightlyGC, _start_minute


class NightlyGCTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.database = SQLiteDatabase(Path(directory) / "nightly.db")
        self.executor = self.database.executor
        self.addAsyncCleanup(self.executor.close)
        await self.executor.initialize()
        self.local = datetime(2028, 8, 1, 5, 59)
        self.tick = 1000.0
        self.core = Mock()
        self.core._utc_clock.side_effect = lambda: self.local.astimezone(UTC)
        self.core._monotonic_clock.side_effect = lambda: self.tick
        self.core.database = self.database
        self.cache = self.core.repositories.cache.prune_expired = AsyncMock(
            return_value=0
        )
        self.history = self.core.b04_repositories.deliveries.prune_history = AsyncMock(
            return_value=False
        )
        self.core.b04_repositories.scheduler.prune_snapshots = AsyncMock(return_value=0)
        self.core.b04_repositories.scheduler.has_snapshot_backlog = AsyncMock(
            return_value=False
        )
        self.core.root_output_repository.prune_expired = AsyncMock(return_value=0)
        self.core.repositories.resources.managed_cache.prune_expired = AsyncMock(
            return_value=False
        )
        self.gc = NightlyGC(self.core)
        self.core.jobs.prune_expired = AsyncMock(return_value=False)

    async def step(self, pressure=False):
        return await self.gc.step(budget_pending=pressure)

    async def logical(self, pressure=False):
        for _ in range(6):
            self.assertTrue(await self.step(pressure))

    def messages(self):
        return [
            fmt % tuple(args)
            for _, (fmt, *args), _ in self.core._pump_logger.mock_calls
        ]

    async def test_logs_one_failure_until_recovery_and_completes_once(self):
        error = sqlite3.OperationalError("private-sentinel")
        error.sqlite_errorcode = sqlite3.SQLITE_IOERR_WRITE
        self.cache.side_effect = [error, error, 0]
        await self.logical()
        self.tick += 60
        self.assertTrue(await self.step())
        self.tick += 60
        self.assertTrue(await self.step())
        self.assertFalse(await self.step())
        self.assertFalse(await self.step())

        lines = self.messages()
        self.assertEqual(len(lines), 4)
        self.assertIn("夜间清理开始", lines[0])
        self.assertIn("过期查询缓存，OperationalError sqlite_code=778", lines[1])
        self.assertIn("夜间清理已恢复（过期查询缓存）", lines[2])
        self.assertIn("夜间清理完成", lines[3])
        self.assertNotIn("private-sentinel", "\n".join(lines))

    async def test_budget_logs_only_failure_and_recovery_in_daytime(self):
        self.local = self.local.replace(hour=10)
        self.core._accepting = True
        budget = self.core.repositories.cache.maintain_budget = AsyncMock(
            side_effect=[RuntimeError("private-sentinel"), OSError("hidden"), False]
        )

        async def advance(delay):
            self.tick += delay
            if budget.await_count == 3:
                self.core._accepting = False

        with patch(
            "ygl_test_subject.services.core_runtime.asyncio.sleep", side_effect=advance
        ):
            await CoreRuntime._maintain_caches(self.core)

        self.assertEqual(
            self.messages(),
            [
                "缓存容量清理失败（回收超出预算的查询缓存，RuntimeError）",
                "缓存容量清理已恢复（回收超出预算的查询缓存）",
            ],
        )

    async def test_daily_slot_survives_restarts_and_missed_window(self):
        seed = await self.executor.run_read(
            lambda unit: unit.execute("SELECT seed FROM nightly_gc_state").fetchone()[0]
        )
        slot = _start_minute(seed, self.local.date().isoformat())
        self.assertIn(slot, range(120, 360))
        midnight = self.local.replace(hour=0, minute=0)
        self.local = midnight + timedelta(minutes=slot - 1)
        self.assertFalse(await self.step())
        self.gc = NightlyGC(self.core)
        self.assertFalse(await self.step())
        self.cache.assert_not_awaited()
        self.local += timedelta(minutes=1)
        await self.logical()
        self.assertFalse(await self.step())
        self.gc = NightlyGC(self.core)
        self.assertFalse(await self.step())
        self.local = midnight + timedelta(days=1, hours=6)
        self.assertFalse(await self.step())
        self.local = midnight + timedelta(days=2, hours=5, minutes=59)
        await self.logical()
        self.assertFalse(await self.step())
        self.assertEqual(self.cache.await_count, 2)
        self.assertEqual(self.history.await_count, 2)

    async def test_rotates_failures_byte_limited_backlogs_and_stops_at_six(self):
        self.cache.side_effect = [RuntimeError("private-sentinel"), 1, 0]
        self.history.side_effect = [True, False]
        physical = AsyncMock(return_value=("idle", 0))
        with patch.object(self.executor, "reclaim_free_space", physical):
            await self.logical(pressure=True)
            self.assertTrue(await self.step(True))  # second history page
            self.assertFalse(await self.step(True))  # cache retry delayed
            self.tick += 60
            self.assertTrue(await self.step(True))  # a byte-limited cache page
            self.local = self.local.replace(hour=6, minute=0)
            self.assertFalse(await self.step())
            self.assertFalse(await self.step())
            interrupts = [line for line in self.messages() if "夜间清理中断" in line]
            self.assertEqual(len(interrupts), 1)
            self.assertIn("02:00–06:00 窗口已结束", interrupts[0])
            self.assertIn("待处理=过期查询缓存", interrupts[0])
            self.assertEqual(self.cache.await_count, 2)
            physical.assert_not_awaited()
            self.local += timedelta(hours=23, minutes=59)
            self.history.side_effect = None
            await self.logical(pressure=True)
            self.assertFalse(await self.step(True))
            physical.assert_not_awaited()
            self.assertFalse(await self.step())
            physical.assert_awaited_once_with(continuing=False)
        self.assertEqual(self.cache.await_count, 3)
        self.assertEqual(self.history.await_count, 3)

    async def test_partial_reclaim_resumes_after_restart_below_threshold_next_night(
        self,
    ):
        def seed(unit):
            unit.execute("CREATE TABLE gc_fixture(id INTEGER PRIMARY KEY,v BLOB)")
            unit.execute("INSERT INTO gc_fixture VALUES(1,zeroblob(2097152))")
            unit.execute("DELETE FROM gc_fixture")

        await self.executor.run_transaction(seed)
        await self.logical()
        with (
            patch.object(space_reclamation, "_MIN_FREE_BYTES", 512 * 1024),
            patch.object(space_reclamation, "_SLICE_BYTES", 128 * 1024),
        ):
            self.assertFalse(await self.step())
        self.assertTrue(
            await self.executor.run_read(
                lambda unit: unit.execute(
                    "SELECT continuing_reclaim FROM nightly_gc_state"
                ).fetchone()[0]
            )
        )
        self.gc = NightlyGC(self.core)
        self.local = self.local.replace(hour=12)
        self.assertFalse(await self.step())
        self.local += timedelta(days=1)
        self.local = self.local.replace(hour=5)
        await self.logical()
        reclaim = AsyncMock(wraps=self.executor.reclaim_free_space)
        with patch.object(self.executor, "reclaim_free_space", reclaim):
            async with self.executor.space_maintenance_lock:
                self.assertFalse(await self.step())
            self.assertFalse(await self.step())
            reclaim.assert_awaited_once_with(continuing=True)
            self.tick += 60
            self.assertFalse(await self.step())
            self.assertEqual(reclaim.await_count, 2)
            reclaim.assert_awaited_with(continuing=True)
        self.assertEqual(
            await self.executor.run_read(
                lambda unit: tuple(
                    unit.execute(
                        "SELECT continuing_reclaim,completed_day FROM nightly_gc_state"
                    ).fetchone()
                )
            ),
            (0, self.local.date().isoformat()),
        )

    async def test_skipped_and_repeated_local_hours(self):
        local = datetime(2028, 3, 26, 1, 59, tzinfo=timezone(timedelta(hours=1)))
        self.gc._local_now = lambda: local
        with patch(
            "ygl_test_subject.services.nightly_gc._start_minute", return_value=150
        ):
            self.assertFalse(await self.step())
            local = local.replace(hour=3, minute=0, tzinfo=timezone(timedelta(hours=2)))
            await self.logical()
            self.assertFalse(await self.step())
            local = local.replace(month=10, day=29, hour=2, minute=30)
            await self.logical()
            self.assertFalse(await self.step())
            local = local.replace(fold=1, tzinfo=timezone(timedelta(hours=1)))
            self.gc = NightlyGC(self.core)
            self.gc._local_now = lambda: local
            self.assertFalse(await self.step())
        self.assertEqual(self.cache.await_count, 2)
