"""Verify the narrow, non-overwriting FF14 bundle installation path."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile

from ygl_test_subject.adapters.astrbot.bundled import (
    BundledExtensionError,
    install_bundled_package,
)
from ygl_test_subject.core.contracts.validation_boundary import validate_contract
from ygl_test_subject.extensions.discovery import _discover_windows, discover_packages
from ygl_test_subject.extensions.factory_resolver import FilesystemFactorySource
from ygl_test_subject.extensions.installed_release import InstalledRelease
from ygl_test_subject.extensions.loader import CandidateState, ExtensionCandidate

from scripts.build_release import build_release
from scripts.release_envelope import release_manifest
from yomihime_game_link_sdk.services import (
    ConfigSnapshot,
    HealthStatus,
    ModuleFactory,
    ModuleServices,
)

ROOT = Path(__file__).resolve().parents[2]
BUNDLE_SOURCE = ROOT / "modules"


def pin_installed_fixture(root):
    files = {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in (root / "modules").rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }
    doc = release_manifest(
        files,
        {"author": "tests", "name": "fixture", "version": "1.0.0"},
        {"package_id": "ygl_core"},
    )
    (root / "release.json").write_text(json.dumps(doc), encoding="utf-8")
    return InstalledRelease(root, "core")


class BundledExtensionTests(unittest.IsolatedAsyncioTestCase):
    EXPECTED_CAPABILITIES = {
        "status",
        "ff14.news.addhere",
        "item.lookup",
        "ff14.item.select",
        "ff14.market.query",
        "ff14.market.select",
        "ff14.logs.character",
        "ff14.calendar.query",
        "ff14.calendar.subscription.create",
        "ff14.calendar.subscription.list",
        "ff14.calendar.subscription.update",
        "ff14.calendar.subscription.cancel",
    }

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(
            prefix="ygl-bundled-ff14-", dir=ROOT
        )
        self.root = Path(self.temporary.name)
        self.plugin_root = self.root / "plugin"
        self.data_root = self.root / "data"
        self.plugin_root.mkdir()
        self.data_root.mkdir()
        (self.plugin_root / "modules").mkdir()
        shutil.copytree(BUNDLE_SOURCE / "ff14", self.plugin_root / "modules" / "ff14")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    async def test_public_web_manifest_change_uses_the_current_installed_declarations(
        self,
    ):
        manifest_path = self.plugin_root / "modules" / "ff14" / "yomihime.manifest.json"
        current_bytes = manifest_path.read_bytes()
        current = json.loads(current_bytes)
        old = json.loads(current_bytes)
        # A previous-shaped declaration admitted under the current ABI.
        # Historical module ABI versions are intentionally not compatible.
        old_module = old["modules"][0]
        old_module.pop("display")
        # Legacy command-only modules predate aggregate model-tool metadata.
        old_module.pop("model_tool_name")
        old_module.pop("model_tool_description")
        old_module["tools"] = []
        old_module["capabilities"] = [
            capability
            for capability in old_module["capabilities"]
            if capability["capability_id"] != "ff14.market.select"
        ]
        for capability in old_module["capabilities"]:
            capability.pop("invocation_origins", None)
            if capability["capability_id"] == "ff14.market.query":
                # Preserve this fixture's input/command-only historical shape,
                # including removal of the later semantic dialogue fields.
                for field in (
                    "query",
                    "server",
                    "dc",
                    "region",
                    "quality",
                    "intent",
                    "action",
                    "request_language",
                    "context_language",
                ):
                    capability["input_schema"]["properties"].pop(field)
        old["contract_version"] = "2.0"
        old["modules"][0]["pages"] = []
        public_ids = {
            "item.lookup",
            "ff14.logs.character",
            "ff14.calendar.query",
            "ff14.market.query",
        }
        for capability in old["modules"][0]["capabilities"]:
            if capability["capability_id"] in public_ids:
                capability["invocation_policy"] = "command_only"
        manifest_path.write_text(
            json.dumps(old, ensure_ascii=False, indent=2), encoding="utf8"
        )
        previous = install_bundled_package(self.plugin_root, self.data_root)
        legacy = discover_packages(previous.extension_root)[0].manifest
        manifest_path.write_bytes(current_bytes)
        replacement = install_bundled_package(self.plugin_root, self.data_root)
        self.assertEqual(previous.extension_root, replacement.extension_root)
        self.assertFalse(tuple(self.data_root.iterdir()))
        self.assertEqual(current["contract_version"], "2.0")
        self.assertEqual(
            (replacement.package_dir / "yomihime.manifest.json").read_bytes(),
            current_bytes,
        )
        self.assertEqual(legacy.contract_version, "2.0")
        self.assertEqual(legacy.modules[0].tools, ())
        self.assertIsNone(legacy.modules[0].model_tool_name)
        self.assertIsNone(legacy.modules[0].model_tool_description)
        self.assertEqual(
            {capability.capability_id for capability in legacy.modules[0].capabilities},
            self.EXPECTED_CAPABILITIES - {"ff14.market.select"},
        )
        self.assertEqual(
            {
                capability["capability_id"]
                for capability in current["modules"][0]["capabilities"]
                if capability["invocation_policy"] == "command_and_public_web"
            },
            public_ids,
        )
        for capability in old["modules"][0]["capabilities"]:
            if capability["capability_id"] in public_ids:
                capability["invocation_policy"] = "command_and_public_web"
        old["contract_version"] = "2.0"
        old["modules"][0]["pages"] = current["modules"][0]["pages"]
        # The next install is resolved at the original Host path.
        manifest_path.write_text(
            json.dumps(old, ensure_ascii=False, indent=2), encoding="utf8"
        )
        legacy15 = install_bundled_package(self.plugin_root, self.data_root)
        self.assertEqual(legacy15.extension_root, previous.extension_root)
        package15 = discover_packages(legacy15.extension_root)[0].manifest
        self.assertEqual(package15.contract_version, "2.0")
        self.assertEqual(package15.modules[0].tools, ())
        self.assertIsNone(package15.modules[0].model_tool_name)
        self.assertIsNone(package15.modules[0].model_tool_description)
        market15 = next(
            capability
            for capability in package15.modules[0].capabilities
            if capability.capability_id == "ff14.market.query"
        )
        self.assertEqual(set(market15.input_schema["properties"]), {"input", "command"})
        self.assertEqual(market15.invocation_policy.value, "command_and_public_web")
        self.assertTrue(
            all(
                capability.invocation_origins is None
                for capability in package15.modules[0].capabilities
            )
        )
        self.assertEqual(replacement.inventory.manifest, current_bytes)
        self.assertFalse(tuple(self.data_root.iterdir()))

    def assert_ff14_factory_contract(self, instance, health) -> None:
        handlers = instance.handlers()
        self.assertEqual(set(handlers.capabilities), self.EXPECTED_CAPABILITIES)
        self.assertEqual(
            set(handlers.collectors),
            {"ff14.calendar.collect", "ff14.calendar.sync", "ff14.news.collect"},
        )
        self.assertEqual(
            set(handlers.evaluators),
            {"ff14.calendar.daily_summary", "ff14.news.official"},
        )
        self.assertEqual(set(handlers.event_composers), {"ff14.news.card"})
        self.assertEqual(set(health.capabilities), self.EXPECTED_CAPABILITIES)
        self.assertNotIn("ff14.logs.output_percentile", health.capabilities)

    @staticmethod
    def _services(values=None):
        services = object.__new__(ModuleServices)
        object.__setattr__(
            services,
            "config",
            AsyncMock(
                current=AsyncMock(
                    return_value=validate_contract(
                        ConfigSnapshot(
                            1,
                            values
                            if values is not None
                            else {
                                "ff14_default_region": "cn",
                                "ff14_calendar_default_days": 7,
                                "ff14_calendar_default_timezone": "Asia/Shanghai",
                                "ff14_calendar_default_delivery_time": "08:00",
                            },
                        )
                    )
                )
            ),
        )
        return services

    async def test_factory_rejects_missing_and_invalid_config(self) -> None:
        result = install_bundled_package(self.plugin_root, self.data_root)
        package = discover_packages(result.extension_root)[0]
        lease = await FilesystemFactorySource().capture(
            ExtensionCandidate(package, CandidateState.DISABLED, "test")
        )
        try:
            factory = lease.resolve(package.manifest.modules[0].factory_entry)
            with self.assertRaises(AttributeError):
                await factory.create(object.__new__(ModuleServices))
            with self.assertRaisesRegex(ValueError, "ff14_calendar_default_days"):
                await factory.create(self._services({"ff14_calendar_default_days": 0}))
        finally:
            lease.release()

    async def test_install_discovers_manifest_and_resolves_factory(self) -> None:
        result = install_bundled_package(self.plugin_root, self.data_root)

        self.assertFalse(result.installed)
        self.assertTrue(result.trusted)
        self.assertEqual(result.package_dir, result.extension_root / "ff14")
        self.assertEqual(result.extension_root, self.plugin_root / "modules")
        self.assertFalse(tuple(self.data_root.iterdir()))
        discovered = discover_packages(result.extension_root)
        self.assertEqual(len(discovered), 1)
        package = discovered[0]
        self.assertTrue(package.valid)
        self.assertEqual(package.package_id, "ff14")
        self.assertEqual(package.manifest.modules[0].factory_entry, "module:Factory")

        owner = FilesystemFactorySource()
        candidate = ExtensionCandidate(package, CandidateState.DISABLED, "test")
        lease = await owner.capture(candidate)
        try:
            factory = lease.resolve(package.manifest.modules[0].factory_entry)
            self.assertIsInstance(factory, ModuleFactory)
            services = self._services()
            instance = await factory.create(services)
            await instance.start()
            health = await instance.check_health()
            self.assertIs(health.capabilities["status"].status, HealthStatus.AVAILABLE)
            self.assert_ff14_factory_contract(instance, health)
            await instance.stop()
        finally:
            lease.release()

    async def test_real_release_zip_installs_and_resolves_ff14_factory(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ygl-release-ff14-", dir=ROOT) as work:
            work_root = Path(work)
            artifact_dir = work_root / "artifacts"
            plugin_root = work_root / "installed-plugin"
            data_root = work_root / "astrbot-data"
            plugin_root.mkdir()
            data_root.mkdir()
            from cryptography.hazmat.primitives.asymmetric.ed25519 import (
                Ed25519PrivateKey,
            )

            # A complete Core release is signed and captures its own private SDK;
            # the optional developer wheel is not an installation prerequisite.
            archive_path, _ = build_release(
                output_dir=artifact_dir,
                repository_root=ROOT,
                signing_key=Ed25519PrivateKey.generate(),
            )
            with ZipFile(archive_path) as archive:
                archive.extractall(plugin_root)

            result = install_bundled_package(plugin_root, data_root)

            self.assertFalse(result.installed)
            self.assertTrue(result.trusted)
            package = discover_packages(result.extension_root)[0]
            owner = FilesystemFactorySource()
            lease = await owner.capture(
                ExtensionCandidate(package, CandidateState.DISABLED, "test")
            )
            try:
                factory = lease.resolve(package.manifest.modules[0].factory_entry)
                instance = await factory.create(self._services())
                await instance.start()
                health = await instance.check_health()
                self.assert_ff14_factory_contract(instance, health)
                await instance.stop()
            finally:
                lease.release()

    async def test_exact_existing_package_is_trusted_without_rewrite(self) -> None:
        first = install_bundled_package(self.plugin_root, self.data_root)
        before = {
            path.relative_to(first.package_dir).as_posix(): path.read_bytes()
            for path in first.package_dir.rglob("*")
            if path.is_file()
        }

        second = install_bundled_package(self.plugin_root, self.data_root)

        self.assertFalse(second.installed)
        self.assertTrue(second.trusted)
        after = {
            path.relative_to(second.package_dir).as_posix(): path.read_bytes()
            for path in second.package_dir.rglob("*")
            if path.is_file()
        }
        self.assertEqual(after, before)

    async def test_installed_source_is_independent_of_old_edited_slot(self):
        old = self.data_root / "bundled_extensions" / ("1" * 64) / "ff14"
        old.mkdir(parents=True)
        marker = old / "module.py"
        marker.write_bytes(b"raise AssertionError('old code executed')")
        before = marker.read_bytes()
        result = install_bundled_package(self.plugin_root, self.data_root)
        self.assertEqual(result.package_dir, self.plugin_root / "modules" / "ff14")
        self.assertEqual(marker.read_bytes(), before)
        self.assertTrue(result.trusted)

    async def test_legacy_user_extension_and_runtime_database_are_untouched(
        self,
    ) -> None:
        legacy_dir = self.data_root / "extensions" / "ff14"
        legacy_dir.mkdir(parents=True)
        legacy_file = legacy_dir / "user-data.txt"
        legacy_file.write_text("keep this", encoding="utf-8")
        database = self.data_root / "runtime.sqlite3"
        database.write_bytes(b"existing runtime state")

        result = install_bundled_package(self.plugin_root, self.data_root)

        self.assertTrue(result.trusted)
        self.assertEqual(legacy_file.read_text(encoding="utf-8"), "keep this")
        self.assertEqual(database.read_bytes(), b"existing runtime state")

    async def test_historical_long_staging_and_source_paths_are_trusted(self) -> None:
        parent = self.root / "long-data"
        parent.mkdir()
        suffix = "/bundled_extensions"
        component_length = 179 - len(str(parent)) - len(suffix) - 1
        self.assertGreater(component_length, 0)
        data_dir = parent / ("d" * component_length)
        data_dir.mkdir()
        first = install_bundled_package(self.plugin_root, data_dir)
        self.assertTrue(first.trusted, first.reason)
        self.assertEqual(len(str(data_dir / "bundled_extensions")), 179)
        self.assertFalse(tuple(data_dir.iterdir()))
        self.assertEqual(first.package_dir, self.plugin_root / "modules" / "ff14")
        self.assertEqual(len(discover_packages(first.extension_root)), 1)
        second = install_bundled_package(self.plugin_root, data_dir)
        self.assertTrue(second.trusted, second.reason)
        self.assertFalse(second.installed)
        self.assertEqual(second.extension_root, first.extension_root)

    async def test_read_only_install_does_not_create_or_rename_files(self):
        with (
            patch.object(
                Path, "mkdir", side_effect=AssertionError("write during load")
            ),
            patch.object(
                os, "rename", side_effect=AssertionError("publish during load")
            ),
        ):
            self.assertTrue(
                install_bundled_package(self.plugin_root, self.data_root).trusted
            )

    async def test_unsupported_native_environment_keeps_the_safe_reason(self) -> None:
        from ygl_test_subject.infrastructure.windows.fs import WindowsScanError

        with (
            patch(
                "ygl_test_subject.adapters.astrbot.bundled.discover_packages",
                _discover_windows,
            ),
            patch(
                "ygl_test_subject.infrastructure.windows.fs._check_runtime",
                side_effect=WindowsScanError("unsupported_environment"),
            ),
        ):
            with self.assertRaises(BundledExtensionError) as raised:
                install_bundled_package(self.plugin_root, self.data_root)
        self.assertEqual(raised.exception.code, "unsupported_environment")
        self.assertFalse((self.data_root / "bundled_extensions").exists())

    @unittest.skipUnless(os.name == "nt", "uses native Windows discovery")
    def test_native_source_scan_reports_missing_api_and_volume_failures(self):
        from ygl_test_subject.infrastructure.windows import fs

        with (
            patch.object(fs.ctypes, "WinDLL", return_value=object()),
            self.assertRaises(BundledExtensionError) as raised,
        ):
            install_bundled_package(self.plugin_root, self.data_root)
        self.assertEqual(raised.exception.code, "unsupported_environment")

        for succeeded, expected in (
            (False, "volume_query_failed"),
            (True, "unsupported_environment"),
        ):
            native = fs._Native()

            def query(
                _handle, _name, _size, serial, _maximum, _flags, fs_name, _length
            ):
                if succeeded:
                    serial._obj.value = 1
                    fs_name.value = "ReFS"
                return succeeded

            with (
                self.subTest(succeeded=succeeded),
                patch.object(native, "GetVolumeInformationByHandleW", query),
                patch.object(fs, "_Native", return_value=native),
                self.assertRaises(BundledExtensionError) as raised,
            ):
                install_bundled_package(self.plugin_root, self.data_root)
            self.assertEqual(raised.exception.code, expected)
        with (
            patch.object(
                fs, "_volume_name", side_effect=fs.WindowsScanError(str(self.root))
            ),
            self.assertRaises(BundledExtensionError) as raised,
        ):
            install_bundled_package(self.plugin_root, self.data_root)
        self.assertEqual(str(raised.exception), "bundle_unavailable")
        self.assertFalse((self.data_root / "bundled_extensions").exists())

    async def test_bundle_source_link_is_rejected_without_installing(self) -> None:
        external = self.root / "outside.py"
        external.write_text("EXTERNAL = True\n", encoding="utf-8")
        linked = self.plugin_root / "modules" / "ff14" / "external.py"
        try:
            linked.symlink_to(external)
        except (NotImplementedError, OSError) as exc:
            self.skipTest(f"symlink creation is unavailable: {exc}")

        with self.assertRaisesRegex(BundledExtensionError, "bundled_source_invalid"):
            install_bundled_package(self.plugin_root, self.data_root)
        self.assertFalse((self.data_root / "bundled_extensions").exists())
        self.assertEqual(external.read_text(encoding="utf-8"), "EXTERNAL = True\n")

    async def test_existing_extension_root_link_is_ignored(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        try:
            (self.data_root / "bundled_extensions").symlink_to(
                outside, target_is_directory=True
            )
        except (NotImplementedError, OSError) as exc:
            self.skipTest(f"symlink creation is unavailable: {exc}")

        result = install_bundled_package(self.plugin_root, self.data_root)
        self.assertTrue(result.trusted)
        self.assertEqual(tuple(outside.iterdir()), ())
