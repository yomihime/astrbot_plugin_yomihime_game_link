import asyncio
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from ygl_test_subject.adapters.astrbot import legacy_cleanup as cleanup
from ygl_test_subject.infrastructure import legacy_artifacts


class Config(dict):
    async def save_config_async(self, patch):
        self.update(patch)
        self.saved = dict(self)
        return True


class LegacyCleanupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patcher = patch.object(
            cleanup, "migrate_legacy_resources", new=AsyncMock(return_value=0)
        )
        self.assets = patcher.start()
        self.addCleanup(patcher.stop)

    async def test_reset_disable_and_repeat(self):
        config = Config(web_public_origin="https://bot.example")
        runtime = SimpleNamespace(
            ready=True,
            _core=SimpleNamespace(
                file_store=None,
                repositories=Mock(),
                database=SimpleNamespace(executor=object()),
            ),
        )
        with (
            patch.object(
                cleanup, "prune_legacy_observations", new=AsyncMock(return_value=4)
            ) as db,
            patch.object(
                legacy_artifacts,
                "prune_legacy_artifacts",
                new=AsyncMock(return_value={"files": 1}),
            ) as files,
        ):
            for _ in range(2):
                config[cleanup.OPTION] = True
                await cleanup.cleanup_after_ready(config, None, runtime, Mock())
                self.assertEqual(
                    config.saved,
                    {cleanup.OPTION: False, "web_public_origin": "https://bot.example"},
                )
                await cleanup.cleanup_after_ready(
                    config, None, runtime, Mock(side_effect=AssertionError)
                )
            self.assertEqual((db.await_count, files.await_count), (2, 2))

    async def test_user_disables_during_cleanup(self):
        config = Config(cleanup_legacy_cache=True)
        runtime = SimpleNamespace(
            ready=True,
            _core=SimpleNamespace(
                file_store=None,
                repositories=Mock(),
                database=SimpleNamespace(executor=None),
            ),
        )

        def disable(_, check):
            config[cleanup.OPTION] = False
            check()

        with (
            patch.object(
                cleanup, "prune_legacy_observations", new=AsyncMock(side_effect=disable)
            ),
            patch.object(
                legacy_artifacts, "prune_legacy_artifacts", new=AsyncMock()
            ) as files,
            self.assertLogs(cleanup.log, "INFO") as logs,
            self.assertRaises(asyncio.CancelledError),
        ):
            await cleanup.cleanup_after_ready(config, None, runtime, Mock())
        files.assert_not_called()
        self.assertFalse(hasattr(config, "saved"))
        self.assertIn("旧缓存整理中断（删除无引用旧观测）", logs.output[-1])

    async def test_dashboard_logger_reports_sqlite_failure_and_partial_result(self):
        config = Config(cleanup_legacy_cache=True)
        runtime = SimpleNamespace(
            ready=True,
            _diagnostic_logger=Mock(),
            _core=SimpleNamespace(
                file_store=None,
                repositories=Mock(),
                database=SimpleNamespace(executor=None),
            ),
        )
        error = sqlite3.OperationalError("private-sentinel")
        error.sqlite_errorcode = sqlite3.SQLITE_IOERR
        with (
            patch.object(cleanup, "prune_legacy_observations", side_effect=error),
            patch.object(
                legacy_artifacts,
                "prune_legacy_artifacts",
                new=AsyncMock(return_value={"files": 3, "bytes": 120, "retained": {}}),
            ),
        ):
            await cleanup.cleanup_after_ready(config, None, runtime, Mock())

        lines = [
            fmt % tuple(args)
            for _, (fmt, *args), _ in runtime._diagnostic_logger.mock_calls
        ]
        self.assertEqual(lines[0], "旧缓存整理开始")
        self.assertIn("删除无引用旧观测，OperationalError sqlite_code=10", lines[1])
        self.assertIn("旧缓存整理部分完成", lines[2])
        self.assertIn("删除旧文件 3（120 字节）", lines[2])
        self.assertNotIn("private-sentinel", "\n".join(lines))
        self.assertTrue(config[cleanup.OPTION])

    async def test_newer_admin_save_preserves_cleanup_request(self):
        config = Config(cleanup_legacy_cache=True)
        config._save_revision = 1
        runtime = SimpleNamespace(
            ready=True,
            _core=SimpleNamespace(
                file_store=None,
                repositories=Mock(),
                database=SimpleNamespace(executor=None),
            ),
        )

        async def admin_save(*args):
            config._save_revision += 1
            config["web_public_origin"] = "https://new.example"
            return 0

        with (
            patch.object(cleanup, "prune_legacy_observations", side_effect=admin_save),
            patch.object(
                legacy_artifacts,
                "prune_legacy_artifacts",
                new=AsyncMock(return_value={}),
            ),
            self.assertLogs(cleanup.log, "WARNING"),
        ):
            await cleanup.cleanup_after_ready(config, None, runtime, Mock())
        self.assertEqual(
            config, {cleanup.OPTION: True, "web_public_origin": "https://new.example"}
        )
        self.assertFalse(hasattr(config, "saved"))

    async def test_save_failure_keeps_request_pending(self):
        class Unwritable(Config):
            async def save_config_async(self, patch):
                self.update(patch)
                raise OSError

        config = Unwritable(cleanup_legacy_cache=True)
        runtime = SimpleNamespace(
            ready=True,
            _core=SimpleNamespace(
                file_store=None,
                repositories=Mock(),
                database=SimpleNamespace(executor=None),
            ),
        )
        with (
            patch.object(
                cleanup, "prune_legacy_observations", new=AsyncMock(return_value=0)
            ),
            patch.object(
                legacy_artifacts,
                "prune_legacy_artifacts",
                new=AsyncMock(return_value={}),
            ),
            self.assertLogs(cleanup.log, "WARNING"),
        ):
            await cleanup.cleanup_after_ready(config, None, runtime, Mock())
        self.assertIs(config[cleanup.OPTION], True)
