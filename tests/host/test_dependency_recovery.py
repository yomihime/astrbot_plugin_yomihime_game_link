"""AstrBot installer requests are restricted to missing, declared packages."""

import asyncio
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from ygl_test_subject.bootstrap.dependencies import (
    refresh_installed_health,
    restore_requirements,
)
from ygl_test_subject.bootstrap.loader import CoreGeneration


class DependencyRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.install = AsyncMock()
        self.enterContext(
            patch.dict(
                sys.modules,
                {
                    "astrbot.core": SimpleNamespace(
                        pip_installer=SimpleNamespace(install=self.install)
                    ),
                    "icalendar": None,
                    "resvg_py": None,
                },
            )
        )
        self.generation = CoreGeneration(object(), object(), ".", None)
        self.logger = Mock()

    async def test_only_declared_specs_and_no_repeat_after_success(self):
        async def finish(**kwargs):
            sys.modules["icalendar"] = SimpleNamespace()

        self.install.side_effect = finish
        requirements = b"icalendar>=7\nunrelated\nresvg_py>=0.1.6 --extra-argument\n"
        for _ in range(2):
            await restore_requirements(self.generation, requirements, self.logger)
        self.install.assert_awaited_once_with(
            package_name="icalendar>=7", allow_target_upgrade=False
        )
        self.logger.warning.assert_not_called()

    async def test_recheck_imports_even_after_installer_returns_success(self):
        await restore_requirements(self.generation, b"resvg_py>=0.1.6\n", self.logger)
        self.logger.warning.assert_called_once()
        self.assertIn("resvg_py>=0.1.6", self.logger.warning.call_args.args)

    async def test_calendar_install_during_boot_is_consumed_once_on_activation(self):
        generation = self.generation
        generation.state = "booting"
        refresh = AsyncMock(return_value=(3, 0))
        generation.runtime = SimpleNamespace(
            ready=True, core_runtime=SimpleNamespace(refresh_dependency_health=refresh)
        )

        async def finish(**kwargs):
            sys.modules["icalendar"] = SimpleNamespace()

        self.install.side_effect = finish
        await restore_requirements(generation, b"icalendar>=7", self.logger)
        refresh.assert_not_awaited()
        self.assertFalse(generation.feature_install_pending)
        self.assertTrue(generation.dependency_health_pending)
        generation.state = "active"
        for _ in range(2):
            await refresh_installed_health(generation, self.logger)
        refresh.assert_awaited_once()
        self.assertTrue(refresh.await_args.args[0]())
        generation.state = "cleanup_pending"
        self.assertFalse(refresh.await_args.args[0]())

    async def test_svg_wheel_failure_does_not_prevent_calendar_recovery(self):
        async def install(*, package_name, allow_target_upgrade):
            if "resvg_py" in package_name:
                raise RuntimeError("private index")
            sys.modules["icalendar"] = SimpleNamespace()

        self.install.side_effect = install
        await restore_requirements(
            self.generation, b"icalendar>=7\nresvg_py>=0.1.6\n", self.logger
        )
        self.assertEqual(self.install.await_count, 2)
        self.logger.warning.assert_called_once()
        self.assertEqual(self.logger.warning.call_args.args[1], "resvg_py>=0.1.6")
        self.assertNotIn("private", str(self.logger.mock_calls))

    async def test_cancellation_is_not_a_recoverable_install_failure(self):
        self.install.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await restore_requirements(self.generation, b"icalendar>=7", self.logger)
        self.logger.warning.assert_not_called()
