"""Signed real-cache/Core-owner admission; offline native filesystem evidence."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib
import json
import logging
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from ygl_test_subject.bootstrap.loader import (
    load_installed_core,
    validate_core_release,
)
from ygl_test_subject.bootstrap.release_heads import migrate_release_heads
from ygl_test_subject.extensions.hot_update_protocol import (
    parse_release,
    payload_digest,
)
from ygl_test_subject.extensions.installed_release import InstalledRelease
from ygl_test_subject.extensions.release_limits import RuntimeBundleError

from tests.fixtures.legacy_artifact_cache import ArtifactCache
from tests.fixtures.legacy_artifact_cache import LegacyCoreGeneration as CoreGeneration


def sha(data):
    return hashlib.sha256(data).hexdigest()


async def validate(raw, signature, bundle):
    return validate_core_release(raw, signature, bundle)


class CoreReleaseSequenceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ygl-core-sequence-")
        self.root = Path(self.temp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.key = Ed25519PrivateKey.generate()  # Private key stays in memory.
        self.context = object()
        self.caches, self.bundles, self.generations = [], [], []
        self.serial = 0
        self.cache = self.new_cache()

    async def asyncTearDown(self):
        for generation in reversed(self.generations):
            await generation.terminate()
        for bundle in self.bundles:
            bundle.release()
        for cache in self.caches:
            cache.close()
        self.temp.cleanup()

    def new_cache(self, **kwargs):
        cache = ArtifactCache(self.data, **kwargs)
        self.caches.append(cache)
        return cache

    def install(
        self,
        sequence,
        tag="first",
        *,
        key=None,
        channel="preview",
        migration=b"",
        ordinary=False,
        requirements=b"",
    ):
        self.serial += 1
        root = self.root / f"install-{self.serial}"
        root.mkdir()
        private = key or self.key
        public = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        key_id = sha(public)
        files = {
            "main.py": f"# {tag}\n".encode(),
            "metadata.yaml": b"name: astrbot_plugin_yomihime_game_link\nauthor: yomihime\nversion: 0.2.0\n",
            "requirements.txt": requirements,
            "yomihime_game_link_sdk/__init__.py": b"",
            "ygl-plugin.json": json.dumps(
                {
                    "schema": "ygl.plugin/1",
                    "role": "core",
                    "package_id": "ygl_core",
                    "manifest": "release.json",
                    "control_protocol": {"name": "ygl.control", "major": 1},
                }
            ).encode(),
            "release-key.json": json.dumps(
                {
                    "algorithm": "ed25519",
                    "key_id": key_id,
                    "public_key_base64": base64.b64encode(public).decode(),
                }
            ).encode(),
        }
        if migration:
            files["infrastructure/sqlite/migrations/0010_example.sql"] = migration
        if ordinary:
            files.pop("release-key.json")
        inventory = [
            {"path": p, "size": len(b), "sha256": sha(b)} for p, b in files.items()
        ]
        doc = {
            "schema": "ygl.release/1",
            "plugin_id": {
                "author": "yomihime",
                "name": "astrbot_plugin_yomihime_game_link",
            },
            "package_id": "ygl_core",
            "release": f"0.2.{sequence}",
            "channel": channel,
            "release_sequence": sequence,
            "files": inventory,
            "payload_digest": payload_digest(inventory),
        }
        if ordinary:
            doc["schema"] = "ygl.release/2"
            del doc["channel"], doc["release_sequence"]
        raw = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
        signature = json.dumps(
            {
                "algorithm": "ed25519",
                "key_id": key_id,
                "signature_base64": base64.b64encode(private.sign(raw)).decode(),
            }
        ).encode()
        files["release.json"] = raw
        if not ordinary:
            files["release.sig.json"] = signature
        for name, content in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        return root

    async def capture(self, installation, cache=None, callback=validate):
        bundle, _, key = await (cache or self.cache).capture(
            installation, kind="core", validate=callback
        )
        self.bundles.append(bundle)
        return bundle, key

    async def owner(self, bundle, cache=None, publish=True):
        cache = cache or self.cache
        generation = CoreGeneration(object(), self.context, self.data, bundle)
        generation.cache = cache
        self.generations.append(generation)
        self.assertEqual(
            (await generation.acquire_admitted(cache))["state"], "acquired"
        )
        if publish:
            cache.publish("ygl_core", cache.check_core_admission(bundle))
        return generation

    def test_installed_startup_parses_each_manifest_once(self):
        for ordinary in (True, False):
            root = self.install(1, ordinary=ordinary)
            with (
                self.subTest(ordinary=ordinary),
                patch(
                    "ygl_test_subject.extensions.installed_release.parse_release",
                    wraps=parse_release,
                ) as first,
                patch(
                    "ygl_test_subject.bootstrap.loader.parse_release",
                    wraps=parse_release,
                ) as crosscheck,
            ):
                bundle = load_installed_core(root)
                self.bundles.append(bundle)
                first.assert_called_once_with(bundle.raw)
                crosscheck.assert_not_called()

    async def test_ordinary_refreshes_same_version_preserving_legacy_pin_history(self):
        _, legacy_key = await self.capture(self.install(2))
        self.cache.publish("ygl_core", legacy_key)
        legacy_heads = self.cache.release_heads
        fresh, fresh_key = await self.capture(self.install(2, ordinary=True))
        plan = self.cache.core_recovery_plan(fresh)
        with self.assertRaisesRegex(RuntimeBundleError, "core_admission_missing"):
            await self.cache.load(fresh_key, kind="core", validate=validate)
        old, _, old_key = await self.cache.load_core_fallback(
            legacy_key, recovery=plan, validate=validate
        )
        self.bundles.append(old)
        self.assertEqual(old_key, legacy_key)
        self.cache.publish("ygl_core", fresh_key)
        _, replacement_key = await self.capture(
            self.install(2, "new content", ordinary=True)
        )
        self.assertNotEqual(fresh_key, replacement_key)
        self.cache.publish("ygl_core", replacement_key)
        reopened = self.new_cache()
        self.assertEqual(reopened.current["ygl_core"], replacement_key)
        self.assertEqual(reopened.last_good["ygl_core"], fresh_key)
        self.assertEqual(reopened.release_heads, legacy_heads)

    async def test_ordinary_shell_rejects_version_mismatch_before_generation(self):
        instance = self.shell()
        instance._plugin_root = self.install(2, ordinary=True)
        metadata = SimpleNamespace(
            activated=True,
            author="yomihime",
            name="astrbot_plugin_yomihime_game_link",
            module=SimpleNamespace(__file__=str(instance._plugin_root / "main.py")),
            version="0.2.3",
            star_cls=instance,
            root_dir_name=instance._plugin_root.name,
        )
        instance._host_context = SimpleNamespace(get_all_stars=lambda: [metadata])
        with patch("ygl_test_subject.main.CoreGeneration") as generation:
            with self.assertRaisesRegex(
                RuntimeBundleError, "core_installation_changed"
            ):
                await instance._start_generation()
            generation.assert_not_called()
        self.assertEqual(instance._state, "failed")

    def test_host_registration_accepts_a_parent_alias_and_keeps_exact_metadata(self):
        instance = self.shell()
        root = instance._plugin_root = self.install(2, ordinary=True)
        identity = {"author": "yomihime", "name": "astrbot_plugin_yomihime_game_link"}
        alias = root / ".."
        registered = SimpleNamespace(
            activated=True,
            **identity,
            version="v0.2.2",
            star_cls=instance,
            root_dir_name=root.name,
            module=SimpleNamespace(__file__=str(alias / root.name / "main.py")),
        )
        instance._host_context = SimpleNamespace(get_all_stars=lambda: [registered])
        guard = instance._host_installation_guard(identity, "0.2.2")
        with patch.object(
            Path, "resolve", side_effect=AssertionError("hot-path disk access")
        ):
            self.assertTrue(guard())
            registered.module.__file__ = str(root / "replacement.py")
            self.assertFalse(guard())

    def test_control_endpoint_waits_for_host_page_publication(self):
        shell = self.shell()
        endpoint = object()
        shell._runtime = SimpleNamespace(ready=True, _control_endpoint=endpoint)
        shell._state = "initializing"
        self.assertIsNone(shell.get_ygl_endpoint_v1())
        shell._state = "active"
        self.assertIs(shell.get_ygl_endpoint_v1(), endpoint)
        shell._stopping = True
        self.assertIsNone(shell.get_ygl_endpoint_v1())

    async def ordinary_runtime(
        self, *, lose_during_migration=False, with_builtin=False
    ):
        from tests.extensions.test_private_runtime_bundle import _release, _write
        from tests.host.test_external_packages import _Font, _Transport
        from tests.host.test_private_core_integration import runtime_files

        shell = self.shell()
        installation = self.install(
            2,
            ordinary=True,
            requirements=(Path(__file__).parents[2] / "requirements.txt").read_bytes(),
        )
        shell._plugin_root = installation
        files = runtime_files()
        for name in ("main.py", "metadata.yaml", "requirements.txt", "ygl-plugin.json"):
            files[name] = (installation / name).read_bytes()
        _write(installation, files)
        release = _release(files, package_id="ygl_core")
        release.update(
            schema="ygl.release/2",
            release="0.2.2",
            plugin_id={
                "author": "yomihime",
                "name": "astrbot_plugin_yomihime_game_link",
            },
        )
        del release["channel"], release["release_sequence"]
        (installation / "release.json").write_bytes(json.dumps(release).encode())
        metadata = SimpleNamespace(
            activated=True,
            **release["plugin_id"],
            module=SimpleNamespace(__file__=str(installation / "main.py")),
            version=release["release"],
            star_cls=shell,
            root_dir_name=installation.name,
        )
        registry = [metadata]
        shell._host_context = SimpleNamespace(
            get_all_stars=lambda: registry,
            get_registered_star=lambda name: next(
                (item for item in registry if item.name == name), None
            ),
        )
        original_import = importlib.import_module

        class Pages:
            def __init__(self, *_):
                pass

            def register(self):
                pass

            def close(self):
                pass

        def import_test_runtime(name, package=None):
            if name.startswith("_ygl_runtime_"):
                if name.endswith(".adapters.astrbot.runtime"):
                    runtime_module = original_import(name)
                    actual = runtime_module.AstrBotRuntime
                    storage = original_import(
                        name.split(".")[0] + ".infrastructure.private_storage"
                    )
                    runtime_module.resolve_private_storage = lambda path: (
                        storage.PrivateStorageLayout(
                            path, path, None, "legacy_review_required"
                        )
                    )
                    if lose_during_migration:
                        db_module = original_import(
                            name.split(".")[0] + ".infrastructure.sqlite.database"
                        )
                        real_apply = db_module.MigrationRunner.apply

                        def apply(runner, *, commit_guard=None):
                            def drop_registration():
                                metadata.activated = False
                                registry.clear()
                                return commit_guard()

                            return real_apply(runner, commit_guard=drop_registration)

                        db_module.MigrationRunner.apply = apply

                    def runtime(*args, **kwargs):
                        if not with_builtin:
                            kwargs["bundled_selection"] = None
                        return actual(
                            *args,
                            **kwargs,
                            font_manager_factory=_Font,
                            plain_factory=lambda text: text,
                            chain_factory=list,
                            http_transport_factory=_Transport,
                        )

                    return SimpleNamespace(AstrBotRuntime=runtime)
                if name.endswith(
                    (".adapters.astrbot.public_pages", ".adapters.astrbot.admin_pages")
                ):
                    return SimpleNamespace(PublicPages=Pages, AdminPages=Pages)
            return original_import(name, package)

        with patch(
            "ygl_test_subject.main.importlib.import_module",
            side_effect=import_test_runtime,
        ):
            try:
                await shell._start_generation()
            finally:
                if shell._generation is not None:
                    self.generations.append(shell._generation)
        return shell, metadata, registry

    async def test_missing_calendar_and_svg_do_not_prevent_core_or_ff14_start(self):
        from tests.host.test_astrbot_runtime import _Context, _Event
        from tests.host.test_private_core_integration import PrivateCoreIntegrationTest

        installer = AsyncMock(side_effect=RuntimeError("private index URL"))
        self.enterContext(
            patch.dict(
                sys.modules,
                {
                    "icalendar": None,
                    "resvg_py": None,
                    "astrbot.core": SimpleNamespace(
                        pip_installer=SimpleNamespace(install=installer)
                    ),
                },
            )
        )
        with self.assertLogs("test.astrbot.plugin.game_link", "WARNING") as logs:
            shell, _, registry = await self.ordinary_runtime(with_builtin=True)
            self.assertTrue(shell._runtime.ready)
            self.assertIsNotNone(shell.get_ygl_endpoint_v1())
            core = shell._runtime._core
            state = core.lifecycle.state("ff14/ff14")
            self.assertEqual(state.lifecycle.value, "active")
            health = state.health_report.capabilities
            self.assertEqual(
                {
                    k: v.reason
                    for k, v in health.items()
                    if v.status.value != "available"
                },
                {
                    "ff14.calendar.query": "dependency_missing",
                    "ff14.calendar.subscription.create": "dependency_missing",
                    "ff14.calendar.subscription.update": "dependency_missing",
                },
            )
            status = core.lifecycle.handlers("ff14/ff14").capabilities["status"]
            self.assertEqual((await status.invoke(None, {})).status.value, "success")
            self.assertEqual(
                core.admin_operations._module_health(health.values())[1],
                "dependency_missing",
            )
            sink = _Context()
            calendar = _Event(context=sink, message="/ygl ff14 calendar cn")
            feedback = await shell._runtime.handle_event(calendar)
            self.assertIn("缺少运行依赖", feedback)
            self.assertFalse(sink.calls)
            fixture = PrivateCoreIntegrationTest()
            fixture.root = self.root
            fixture.registry = registry
            fixture.manager = shell._runtime._independent_packages
            dlc, _ = await fixture.make_dlc("unrelated", ordinary=True)
            self.assertEqual((await fixture.manager.replace(dlc))["state"], "active")
            handler = core.lifecycle.handlers("unrelated/demo").capabilities["status"]
            self.assertEqual((await handler.invoke(None, {})).status.value, "success")
            event = _Event(context=sink, message="/ygl unrelated status")
            self.assertIsNone(await shell._runtime.handle_event(event))
            self.assertEqual(len(sink.calls), 1)
            self.assertEqual((await shell._generation.terminate())["state"], "quiet")
        self.assertEqual(
            installer.await_args_list,
            [
                call(package_name="icalendar>=7", allow_target_upgrade=False),
                call(package_name="resvg_py>=0.1.6", allow_target_upgrade=False),
            ],
        )
        lines = "\n".join(logs.output)
        self.assertIn("icalendar>=7", lines)
        self.assertIn("resvg_py>=0.1.6", lines)
        self.assertNotIn("private index", lines)

    async def test_installed_but_unusable_calendar_api_reports_failed_health(self):
        async def install(**kwargs):
            sys.modules["icalendar"] = SimpleNamespace(Calendar=object)

        with (
            patch.dict(
                sys.modules,
                {
                    "icalendar": None,
                    "astrbot.core": SimpleNamespace(
                        pip_installer=SimpleNamespace(install=install)
                    ),
                },
            ),
            self.assertLogs("test.astrbot.plugin.game_link", "WARNING") as logs,
        ):
            shell, _, _ = await self.ordinary_runtime(with_builtin=True)
            try:
                self.assertTrue(shell._runtime.ready)
                core = shell._runtime.core_runtime
                self.assertEqual(
                    await core.refresh_dependency_health(lambda: True), (0, 3)
                )
                self.assertTrue(
                    any(
                        "3 项功能未通过依赖检查" in line and "icalendar>=7" in line
                        for line in logs.output
                    )
                )
            finally:
                await shell._generation.terminate()

    async def test_late_calendar_install_recovers_without_waiting_for_svg_or_reload(
        self,
    ):
        from tests.host.test_astrbot_runtime import _Context, _Event

        calendar, svg = asyncio.Event(), asyncio.Event()
        svg_started = asyncio.Event()

        async def install(*, package_name, **kwargs):
            if package_name == "icalendar>=7":
                await calendar.wait()
                del sys.modules["icalendar"]
                importlib.import_module("icalendar")
            else:
                svg_started.set()
                await svg.wait()

        with (
            patch.dict(
                sys.modules,
                {
                    "icalendar": None,
                    "resvg_py": None,
                    "astrbot.core": SimpleNamespace(
                        pip_installer=SimpleNamespace(install=install)
                    ),
                },
            ),
            patch("ygl_test_subject.bootstrap.dependencies._FEATURE_WAIT_SECONDS", 0),
        ):
            try:
                shell, _, _ = await self.ordinary_runtime(with_builtin=True)
                core = shell._runtime.core_runtime
                lifecycle = core.lifecycle
                module = "ff14/ff14"
                before = lifecycle.state(module)
                target = "ff14.calendar.query"
                self.assertEqual(
                    lifecycle.capability_health(module, target)[0].reason,
                    "dependency_missing",
                )
                event = _Event(context=_Context(), message="/ygl ff14 calendar cn")
                self.assertIn("正在安装", await shell._runtime.handle_event(event))
                calendar.set()
                await asyncio.wait_for(svg_started.wait(), 10)
                after = lifecycle.state(module)
                self.assertIs(after.identity, before.identity)
                self.assertTrue(shell._runtime.ready)
                self.assertFalse(shell._generation.install_task.done())
                self.assertEqual(
                    {
                        k
                        for k in after.health_revisions
                        if after.health_revisions[k] != before.health_revisions[k]
                    },
                    {
                        target,
                        "ff14.calendar.subscription.create",
                        "ff14.calendar.subscription.update",
                    },
                )
                for key in after.health_report.capabilities:
                    self.assertEqual(
                        after.health_report.capabilities[key].status.value, "available"
                    )
                self.assertNotEqual(
                    lifecycle.capability_health(module, target)[0].reason,
                    "dependency_missing",
                )
                self.assertEqual(
                    await core.refresh_dependency_health(lambda: True), (0, 0)
                )
                self.assertIs(lifecycle.state(module), after)
            finally:
                calendar.set()
                svg.set()
            await shell._generation.install_task
            self.assertIs(lifecycle.state(module), after)
            await shell._generation.terminate()

    async def test_ordinary_registry_loss_at_migration_commit_rolls_back(self):
        with self.assertRaisesRegex(RuntimeBundleError, "core_installation_changed"):
            await self.ordinary_runtime(lose_during_migration=True)
        databases = list(self.root.rglob("runtime.sqlite3"))
        self.assertEqual(len(databases), 1)
        with closing(sqlite3.connect(databases[0])) as conn:
            self.assertIsNone(
                conn.execute(
                    "SELECT name FROM sqlite_master WHERE name='schema_migrations'"
                ).fetchone()
            )

    async def test_ordinary_registry_loss_fences_ready_endpoint_and_open_sql_commit(
        self,
    ):
        shell, metadata, registry = await self.ordinary_runtime()
        runtime = shell._runtime
        endpoint = shell.get_ygl_endpoint_v1()
        self.assertTrue(runtime.ready)
        self.assertIsNotNone(endpoint)
        executor = runtime._core.database.executor
        db_path = runtime._core.database.path

        def lose_before_commit(unit):
            unit.execute(
                "INSERT INTO config_state VALUES ('lost-test', 'ordinary/test', 1)"
            )
            metadata.activated = False
            registry.clear()

        with self.assertRaisesRegex(RuntimeError, "stale_lease"):
            await executor.run_transaction(lose_before_commit)
        self.assertFalse(runtime.ready)
        self.assertIsNone(shell.get_ygl_endpoint_v1())
        self.assertEqual(
            (
                await endpoint.request(
                    None, {"protocol": "ygl.control/1", "op": "describe"}
                )
            )["error"]["code"],
            "core_unavailable",
        )
        metadata.activated = True
        registry.append(metadata)
        self.assertFalse(runtime.ready)
        self.assertEqual((await shell._generation.terminate())["state"], "quiet")
        with closing(sqlite3.connect(db_path)) as conn:
            self.assertIsNone(
                conn.execute(
                    "SELECT * FROM config_state WHERE principal_id='lost-test'"
                ).fetchone()
            )

    async def test_same_stream_collision_downgrade_idempotence_and_forward(self):
        installation = self.install(2)
        bundle, key = await self.capture(installation)
        generation = await self.owner(bundle)
        self.assertEqual((await generation.terminate())["state"], "quiet")
        self.cache = self.new_cache()
        same, same_key = await self.capture(installation)
        self.assertEqual(same_key, key)
        for install in (self.install(2, "conflict"), self.install(1, "downgrade")):
            with self.assertRaisesRegex(
                RuntimeBundleError, "core_release_sequence_rejected"
            ):
                await self.capture(install)
        same.release()
        forward, forward_key = await self.capture(self.install(3, "forward"))
        next_owner = await self.owner(forward)
        self.assertEqual(self.cache.current["ygl_core"], forward_key)
        self.assertEqual(
            next(iter(self.cache.release_heads.values())),
            {"release_sequence": 3, "digest": forward_key},
        )
        self.assertEqual((await next_owner.terminate())["state"], "quiet")

    async def test_concurrent_validation_rechecks_latest_head(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed(raw, signature, bundle):
            entered.set()
            await release.wait()
            return await validate(raw, signature, bundle)

        lower = asyncio.create_task(self.capture(self.install(2), callback=delayed))
        await entered.wait()
        higher, key = await self.capture(self.install(3))
        release.set()
        with self.assertRaisesRegex(
            RuntimeBundleError, "core_release_sequence_rejected"
        ):
            await lower
        self.assertEqual(next(iter(self.cache.release_heads.values()))["digest"], key)
        await self.owner(higher)

    async def test_shared_cache_stale_candidate_cannot_acquire_or_publish(self):
        lower, lower_key = await self.capture(self.install(2))
        other = self.new_cache()
        await self.capture(self.install(3), other)
        generation = CoreGeneration(object(), self.context, self.data, lower)
        with self.assertRaisesRegex(
            RuntimeBundleError, "core_release_sequence_rejected"
        ):
            await generation.acquire_admitted(self.cache)
        self.assertIsNone(generation.receipt)
        with self.assertRaisesRegex(
            RuntimeBundleError, "core_release_sequence_rejected"
        ):
            self.cache.publish("ygl_core", lower_key)

    async def test_internal_exact_last_good_only_and_head_stays_high(self):
        old_install = self.install(1)
        old, old_key = await self.capture(old_install)
        self.cache.publish("ygl_core", old_key)
        current, _ = await self.capture(self.install(2))
        recovery = self.cache.core_recovery_plan(current)
        high = self.cache.release_heads
        with self.assertRaisesRegex(
            RuntimeBundleError, "core_release_sequence_rejected"
        ):
            await self.capture(old_install)
        with self.assertRaisesRegex(
            RuntimeBundleError, "core_release_sequence_rejected"
        ):
            await self.cache.load(old_key, kind="core", validate=validate)
        fallback, _, _ = await self.cache.load_core_fallback(
            old_key, recovery=recovery, validate=validate
        )
        self.bundles.append(fallback)
        self.cache.check_core_admission(fallback, fallback=True)
        generation = await self.owner(fallback, publish=False)
        with self.assertRaisesRegex(RuntimeBundleError, "core_admission_missing"):
            self.new_cache().publish("ygl_core", old_key)
        self.assertEqual(self.cache.release_heads, high)
        self.assertEqual((await generation.terminate())["state"], "quiet")

    async def test_fallback_current_key_channel_and_migrations_must_match(self):
        old, old_key = await self.capture(self.install(1))
        self.cache.publish("ygl_core", old_key)
        candidates = (
            self.install(2, key=Ed25519PrivateKey.generate()),
            self.install(2, channel="stable"),
            self.install(2, migration=b"CREATE TABLE added(id INTEGER);"),
        )
        for candidate in candidates:
            current, _ = await self.capture(candidate)
            recovery = self.cache.core_recovery_plan(current)
            with self.assertRaisesRegex(RuntimeBundleError, "core_fallback_rejected"):
                await self.cache.load_core_fallback(
                    old_key, recovery=recovery, validate=validate
                )

    async def test_head_budget_never_evicts_an_existing_stream(self):
        self.cache.close()
        self.cache = self.new_cache(max_pin_entries=1)
        await self.capture(self.install(2))
        original = self.cache.release_heads
        with self.assertRaisesRegex(ValueError, "release head limit"):
            await self.capture(self.install(1, channel="stable"))
        self.assertEqual(self.cache.release_heads, original)

        self.cache.check_core_admission(self.bundles[0])

    async def test_corrupt_missing_and_legacy_history_fail_closed(self):
        bundle, key = await self.capture(self.install(2))
        self.cache.publish("ygl_core", key)
        path = self.cache.root / "pins.json"
        original = path.read_bytes()
        for heads in ([], {"bad-stream": {"release_sequence": 1, "digest": key}}, {}):
            doc = json.loads(original)
            doc["release_heads"] = heads
            path.write_text(json.dumps(doc))
            with self.assertRaises(RuntimeBundleError):
                self.new_cache()
            with self.assertRaises(RuntimeBundleError):
                self.cache.check_core_admission(bundle)
        doc = json.loads(original)
        del doc["release_heads"]
        path.write_text(json.dumps(doc))
        with self.assertRaisesRegex(
            RuntimeBundleError, "cache_core_head_migration_required"
        ):
            self.new_cache()
        path.unlink()
        with self.assertRaisesRegex(RuntimeBundleError, "cache_pins_missing"):
            self.new_cache()
        path.write_bytes(original)

    async def test_unrelated_corrupt_dlc_orphan_isolated_but_its_load_rejected(self):
        await self.capture(self.install(2))
        root = self.root / "dlc-orphan"
        root.mkdir()
        content = b"VALUE = 1\n"
        inventory = [{"path": "main.py", "size": len(content), "sha256": sha(content)}]
        doc = {
            "schema": "ygl.release/1",
            "plugin_id": {"author": "A", "name": "N"},
            "package_id": "other_dlc",
            "release": "1.0.0",
            "channel": "preview",
            "release_sequence": 1,
            "files": inventory,
            "payload_digest": payload_digest(inventory),
        }
        (root / "main.py").write_bytes(content)
        (root / "release.json").write_text(json.dumps(doc))

        async def fixture_authority(*args):
            return True

        orphan, _, key = await self.cache.capture(
            root, kind="dlc", validate=fixture_authority
        )
        self.bundles.append(orphan)
        (self.cache.root / key / "release.json").write_bytes(b"broken")
        forward, _ = await self.capture(self.install(3))
        self.cache.check_core_admission(forward)
        self.assertEqual(
            next(iter(self.cache.release_heads.values()))["release_sequence"], 3
        )
        with self.assertRaises(ValueError):
            await self.cache.load(key, kind="dlc", validate=fixture_authority)

    async def test_candidate_bytes_gc_does_not_erase_persisted_watermark(self):
        bundle, key = await self.capture(self.install(2))
        history = self.cache.release_heads
        bundle.release()
        self.cache.discard(key)
        self.assertEqual(self.cache.gc(), (key,))
        self.cache.close()
        self.cache = self.new_cache()
        self.assertEqual(self.cache.release_heads, history)
        with self.assertRaisesRegex(
            RuntimeBundleError, "core_release_sequence_rejected"
        ):
            await self.capture(self.install(1))

    async def test_atomic_head_write_failure_preserves_published_owner_and_recovery(
        self,
    ):
        old, old_key = await self.capture(self.install(2))
        self.cache.publish("ygl_core", old_key)
        recovery = self.cache.core_recovery_plan(old)
        original = self.cache.release_heads
        pin_bytes = (self.cache.root / "pins.json").read_bytes()
        candidate = self.install(3)
        real_replace = __import__("os").replace

        def fail_pins(source, target):
            if Path(target).name == "pins.json":
                raise OSError("injected metadata replace failure")
            return real_replace(source, target)

        with patch(
            "tests.fixtures.legacy_artifact_cache.os.replace",
            side_effect=fail_pins,
        ):
            with self.assertRaisesRegex(OSError, "metadata replace failure"):
                await self.capture(candidate)
        self.assertEqual(self.cache.release_heads, original)
        self.assertEqual((self.cache.root / "pins.json").read_bytes(), pin_bytes)
        self.assertEqual(self.cache.current, {"ygl_core": old_key})
        self.assertEqual(self.cache.check_core_admission(old), old_key)
        fallback, _, _ = await self.cache.load_core_fallback(
            old_key, recovery=recovery, validate=validate
        )
        self.bundles.append(fallback)
        self.cache.check_core_admission(fallback, fallback=True)

        # The orphan is preserved, but its bytes supply no execution admission.
        raw = (candidate / "release.json").read_bytes()
        orphan_key = sha(raw)
        self.assertTrue((self.cache.root / orphan_key).is_dir())
        unadmitted = self.cache.store.capture(candidate, json.loads(raw), kind="core")
        self.bundles.append(unadmitted)
        with self.assertRaisesRegex(RuntimeBundleError, "core_admission_missing"):
            self.cache.check_core_admission(unadmitted)
        unadmitted.release()
        fallback.release()
        old.release()
        self.cache.close()

        script = """import asyncio,sys,tests
from tests.fixtures.legacy_artifact_cache import ArtifactCache
from ygl_test_subject.bootstrap.loader import validate_core_release
async def run():
    cache=ArtifactCache(sys.argv[1])
    async def validate(raw,sig,bundle): return validate_core_release(raw,sig,bundle)
    old,_,_=await cache.load(sys.argv[2],kind='core',validate=validate)
    cache.check_core_admission(old,fallback=False)
    plan=cache.core_recovery_plan(old)
    fallback,_,_=await cache.load_core_fallback(sys.argv[2],recovery=plan,validate=validate)
    cache.check_core_admission(fallback,fallback=True)
    fallback.release()
    old.release()
    cache.close()
    print('old_admission_and_fallback_passed')
asyncio.run(run())
"""
        restarted_process = subprocess.run(
            [sys.executable, "-c", script, str(self.data), old_key],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(restarted_process.returncode, 0, restarted_process.stderr)
        self.assertEqual(
            restarted_process.stdout.strip(), "old_admission_and_fallback_passed"
        )

        # Genuine process-state reconstruction uses the same durable old ledger.
        self.cache = self.new_cache()
        self.assertEqual(self.cache.release_heads, original)
        restored, _, _ = await self.cache.load(old_key, kind="core", validate=validate)
        self.bundles.append(restored)
        self.cache.check_core_admission(restored, fallback=False)
        restored_fallback, _, _ = await self.cache.load_core_fallback(
            old_key, recovery=recovery, validate=validate
        )
        self.bundles.append(restored_fallback)
        self.cache.check_core_admission(restored_fallback, fallback=True)
        self.assertTrue((self.cache.root / orphan_key).is_dir())
        self.assertEqual((self.cache.root / "pins.json").read_bytes(), pin_bytes)

        # Retrying through ordinary verification can now commit the candidate.
        retried, _ = await self.capture(candidate)
        self.cache.check_core_admission(retried, fallback=False)
        self.assertEqual(
            next(iter(self.cache.release_heads.values()))["release_sequence"], 3
        )

    async def test_first_ledger_write_failure_leaves_no_core_artifact(self):
        installation = self.install(2)
        key = sha((installation / "release.json").read_bytes())
        with patch(
            "tests.fixtures.legacy_artifact_cache.os.replace",
            side_effect=OSError("injected initial ledger failure"),
        ):
            with self.assertRaisesRegex(OSError, "initial ledger failure"):
                await self.capture(installation)
        self.assertFalse((self.cache.root / key).exists())
        self.assertFalse((self.cache.root / "pins.json").exists())
        self.cache.close()
        self.cache = self.new_cache()
        admitted, _ = await self.capture(installation)
        self.cache.check_core_admission(admitted)

    async def test_first_core_head_write_failure_retries_without_cleanup(self):
        installation = self.install(2)
        key = sha((installation / "release.json").read_bytes())
        real_replace = __import__("os").replace

        def fail_nonempty_head(source, target):
            if Path(target).name == "pins.json":
                doc = json.loads(Path(source).read_bytes())
                if doc["release_heads"]:
                    raise OSError("injected first head failure")
            return real_replace(source, target)

        with patch(
            "tests.fixtures.legacy_artifact_cache.os.replace",
            side_effect=fail_nonempty_head,
        ):
            with self.assertRaisesRegex(OSError, "first head failure"):
                await self.capture(installation)
        self.assertTrue((self.cache.root / key).is_dir())
        metadata = json.loads((self.cache.root / "pins.json").read_bytes())
        self.assertEqual(
            metadata, {"current": {}, "last_good": {}, "release_heads": {}}
        )
        self.cache.close()
        self.cache = self.new_cache()
        admitted, _ = await self.capture(installation)
        self.cache.check_core_admission(admitted)
        self.assertTrue((self.cache.root / key).is_dir())

    async def test_cross_process_persisted_head_and_exclusive_writer(self):
        bundle, key = await self.capture(self.install(2))
        self.cache.publish("ygl_core", key)
        lower = self.install(1)
        script = """import asyncio,sys,tests
from tests.fixtures.legacy_artifact_cache import ArtifactCache
from ygl_test_subject.bootstrap.loader import validate_core_release
async def run():
    cache=None
    try:
        cache=ArtifactCache(sys.argv[1])
        async def validate(raw,sig,bundle): return validate_core_release(raw,sig,bundle)
        await cache.capture(sys.argv[2],kind='core',validate=validate)
        print('UNEXPECTED_ADMISSION')
    except Exception as exc: print(getattr(exc,'code',type(exc).__name__))
    finally:
        if cache is not None: cache.close()
asyncio.run(run())
"""
        locked = subprocess.run(
            [sys.executable, "-c", script, str(self.data), str(lower)],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(locked.returncode, 0, locked.stderr)
        self.assertEqual(locked.stdout.strip(), "data_dir_busy")
        bundle.release()
        self.cache.close()
        restarted = subprocess.run(
            [sys.executable, "-c", script, str(self.data), str(lower)],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(restarted.returncode, 0, restarted.stderr)
        self.assertIn("core_release_sequence_rejected", restarted.stdout)
        self.assertNotIn("UNEXPECTED_ADMISSION", restarted.stdout)

    def shell(self):
        class Filters:
            def __getattr__(self, name):
                return lambda *args, **kwargs: lambda callback: callback

        star = types.ModuleType("astrbot.api.star")
        star.Star = type("Star", (), {"terminate": AsyncMock()})
        star.register = lambda *args, **kwargs: lambda cls: cls
        api = types.ModuleType("astrbot.api")
        api.logger = logging.getLogger("test.astrbot.plugin.game_link")
        event = types.ModuleType("astrbot.api.event")
        event.AstrMessageEvent, event.filter = object, Filters()
        with patch.dict(
            sys.modules,
            {"astrbot.api": api, "astrbot.api.star": star, "astrbot.api.event": event},
        ):
            sys.modules.pop("ygl_test_subject.main", None)
            module = importlib.import_module("ygl_test_subject.main")
        self.addCleanup(sys.modules.pop, "ygl_test_subject.main", None)
        self.shell_module = module
        instance = module.YomihimeGameLink.__new__(module.YomihimeGameLink)
        instance._host_context, instance._data_root = self.context, self.data
        instance._stopping, instance._host_config = False, None
        instance._state = "initializing"
        instance._generation = instance._runtime = None
        instance._pages = instance._admin_pages = None
        return instance

    async def test_start_failure_logged_before_failed_cleanup_keeps_owner(self):
        from ygl_test_subject.bootstrap.coordinator import CoordinatorKernelV1
        from ygl_test_subject.bootstrap.loader import CoreGeneration as RealGeneration

        shell = self.registered(self.install(1, ordinary=True))
        kernel = CoordinatorKernelV1()
        cause = sqlite3.OperationalError("private raw SQL")
        cause.sqlite_errorname = "SQLITE_FULL"
        failure = RuntimeError("private raw path")
        failure.__cause__ = cause
        failure.code = "private_arbitrary_code"
        cleanup_entered = asyncio.Event()
        settle = asyncio.Event()
        observe_quiet = kernel.await_quiet

        async def observe_once(*args):
            if waits.await_count != 1:
                self.fail("startup retried the terminal cleanup task")
            return await observe_quiet(*args)

        async def fail_cleanup(generation):
            cleanup_entered.set()
            await settle.wait()
            raise OSError("private cleanup detail")

        with (
            patch(
                "ygl_test_subject.bootstrap.loader.get_coordinator", return_value=kernel
            ),
            patch("ygl_test_subject.bootstrap.coordinator.RuntimeOwnerLock") as lock,
            patch.object(
                InstalledRelease, "require_current_metadata", side_effect=failure
            ),
            patch.object(RealGeneration, "_cleanup", fail_cleanup),
            patch.object(kernel, "await_quiet", side_effect=observe_once) as waits,
            self.assertLogs("test.astrbot.plugin.game_link", "INFO") as logs,
        ):
            startup = asyncio.create_task(shell._start_generation())
            try:
                await asyncio.wait_for(cleanup_entered.wait(), 3)
                self.assertEqual(shell._state, "failed")
                error_logs = [line for line in logs.output if line.startswith("ERROR")]
                self.assertEqual(len(error_logs), 1)
                self.assertIn("核对安装清单", error_logs[0])
                self.assertIn(
                    "type=RuntimeError cause=OperationalError sqlite_errorname=SQLITE_FULL",
                    error_logs[0],
                )
            finally:
                settle.set()
                with self.assertRaises(RuntimeError) as raised:
                    await asyncio.wait_for(startup, 3)
            self.assertIs(raised.exception, failure)
            waits.assert_awaited_once()
            self.assertEqual(waits.await_args.args[-1], 0.25)
            generation = shell._generation
            record = kernel._record(generation.scope)
            self.assertTrue(record.fenced)
            self.assertIs(record.cleanup, generation.cleanup_task)
            self.assertIsInstance(record.cleanup.exception(), OSError)
            blocked = await kernel.acquire_core(
                generation.scope, object(), record.epoch, "a" * 64
            )
            self.assertEqual(blocked["state"], "parked")
            lock.return_value.close.assert_not_called()
        self.assertNotIn("private", " ".join(logs.output))

    async def test_parked_logs_once_and_owner_rejection_exposes_only_safe_reason(self):
        for reason in ("data_dir_busy", "private_raw_path"):
            with self.subTest(reason=reason):
                shell = self.registered(self.install(1, ordinary=True))
                with (
                    patch("ygl_test_subject.main.CoreGeneration") as factory,
                    patch(
                        "ygl_test_subject.main.asyncio.sleep", new_callable=AsyncMock
                    ),
                    self.assertLogs("test.astrbot.plugin.game_link", "INFO") as logs,
                ):
                    generation = factory.return_value
                    generation.receipt = None
                    generation.acquire = AsyncMock(
                        side_effect=[
                            {"state": "parked"},
                            {"state": "parked"},
                            {
                                "state": "rejected",
                                "error": reason,
                                "owner_token": "private_token",
                            },
                        ]
                    )
                    with self.assertRaisesRegex(RuntimeError, "core_owner_rejected"):
                        await shell._start_generation()
                lines = "\n".join(logs.output)
                self.assertEqual(lines.count("等待上一代"), 1)
                self.assertEqual(
                    lines.count("data_dir_busy"), int(reason == "data_dir_busy")
                )
                self.assertNotIn("private", lines)

    def test_startup_diagnostics_filters_winerror_sqlite_and_suppressed_context(self):
        self.shell()
        details = self.shell_module._startup_error_details
        win_failure = OSError("sensitive path")
        win_failure.winerror = 5
        self.assertEqual(details(win_failure), "type=OSError winerror=5")
        sqlite_failure = sqlite3.OperationalError("sensitive SQL")
        sqlite_failure.sqlite_errorname = "SQLITE_PRIVATE_SECRET"
        sqlite_failure.__context__ = win_failure
        self.assertEqual(
            details(sqlite_failure), "type=OperationalError cause=OSError winerror=5"
        )
        sqlite_failure.__suppress_context__ = True
        self.assertEqual(details(sqlite_failure), "type=OperationalError")

    def test_startup_diagnostics_only_name_declared_dependencies(self):
        self.shell()
        details = self.shell_module._startup_error_details
        cause = ModuleNotFoundError("private path", name="dateutil")
        self.assertEqual(
            details(cause), "type=ModuleNotFoundError missing=python-dateutil>=2.7"
        )
        cause.name = "private_module"
        self.assertEqual(details(cause), "type=ModuleNotFoundError")
        cause.name = "icalendar.private"
        self.assertEqual(details(cause), "type=ModuleNotFoundError")

    async def test_failed_startup_feedback_distinguishes_declared_dependencies(self):
        event = SimpleNamespace(plain_result=str)
        for name, expected in (("aiohttp", "补齐后重载"), ("private", "查看启动日志")):
            with self.subTest(name=name):
                shell = self.shell()
                shell._plugin_root = self.root
                failure = RuntimeError("private path")
                failure.__cause__ = ModuleNotFoundError("private package", name=name)
                with (
                    patch.object(
                        self.shell_module, "load_installed_core", side_effect=failure
                    ),
                    self.assertLogs("test.astrbot.plugin.game_link", "ERROR") as logs,
                    self.assertRaises(RuntimeError),
                ):
                    await shell._start_generation()
                replies = [text async for text in shell.game_link(event)]
                self.assertEqual(len(replies), 1)
                self.assertIn(expected, replies[0])
                self.assertNotIn("private", replies[0] + "".join(logs.output))
                self.assertNotIn("重装", replies[0])

    def test_startup_failure_origin_picks_last_plugin_cause_frame(self):
        self.shell()
        namespace = "_ygl_runtime_test"
        external = {"__name__": namespace + ".packages.p_other.external"}
        exec(
            compile(
                "def run():\n    raise OSError('private text')", "private/path", "exec"
            ),
            external,
        )
        core = {
            "__name__": namespace + ".features.storage",
            "external": external["run"],
        }
        exec(compile("def start():\n    external()", "private/path", "exec"), core)
        try:
            core["start"]()
        except OSError as cause:
            failure = RuntimeError("private SQL")
            failure.__cause__ = cause
            self.assertEqual(
                self.shell_module._startup_error_details(failure, namespace),
                "type=RuntimeError cause=OSError cause_at=storage.start:2",
            )

    def test_readonly_startup_facts_limit_types_names_and_ranges(self):
        self.shell()
        details = self.shell_module._startup_error_details
        failure = sqlite3.OperationalError("UPDATE private_data")
        failure.sqlite_errorcode = sqlite3.SQLITE_READONLY_DIRECTORY
        failure.sqlite_errorname = "SQLITE_READONLY_DIRECTORY"
        failure.ygl_readonly_facts = {
            "db_file": "runtime.sqlite3",
            "storage_layout": "legacy_review_required",
            "db_bytes": 2**63 - 1,
            "win_readonly": False,
            "query_only": 0,
            "win_db_write": 5,
            "win_dir_add_file": None,
            "journal_readonly": None,
            "win_journal_write": -1,
            "wal_readonly": True,
            "win_wal_write": 5,
            "shm_readonly": False,
            "win_shm_write": 0,
            "absolute_path": "secret",
        }
        wrapper = RuntimeError("secret")
        wrapper.__cause__ = failure
        self.assertEqual(
            details(wrapper),
            "type=RuntimeError cause=OperationalError sqlite_errorname=SQLITE_READONLY_DIRECTORY "
            "db_file=runtime.sqlite3 storage_layout=legacy_review_required db_bytes=9223372036854775807 "
            "win_readonly=False query_only=0 win_db_write=5 win_dir_add_file=unknown "
            "win_journal_write=-1 wal_readonly=True win_wal_write=5 shm_readonly=False win_shm_write=0",
        )
        failure.sqlite_errorcode = sqlite3.SQLITE_BUSY
        self.assertNotIn("db_file", details(wrapper))
        failure.sqlite_errorcode = sqlite3.SQLITE_READONLY
        failure.ygl_readonly_facts.update(
            db_file="/secret/runtime.sqlite3",
            storage_layout="secret",
            db_bytes=-1,
            win_readonly=1,
            query_only=True,
            win_db_write="secret",
            win_dir_add_file=2**32,
            journal_readonly="secret",
            win_journal_write=-2,
            wal_readonly=1,
            win_wal_write=2**32,
            shm_readonly=0,
            win_shm_write=False,
        )
        self.assertEqual(
            details(wrapper),
            "type=RuntimeError cause=OperationalError sqlite_errorname=SQLITE_READONLY_DIRECTORY",
        )

    async def test_page_close_gate_blocks_successor_and_closes_both_pages_once(self):
        from ygl_test_subject.bootstrap.coordinator import CoordinatorKernelV1

        for path in ("startup", "unload", "installation_lost", "clean_unload"):
            with self.subTest(path=path):
                shell = self.registered(self.install(1, ordinary=True))
                kernel = CoordinatorKernelV1()
                runtime = Mock(
                    ready=True,
                    initialize=AsyncMock(),
                    cleanup_until_quiet=AsyncMock(),
                    fence_durable_owner=AsyncMock(),
                )
                public, admin = Mock(), Mock()
                if path == "startup":
                    admin.register.side_effect = RuntimeError("failed to register")
                if path != "clean_unload":
                    broken = admin if path == "unload" else public
                    broken.close.side_effect = RuntimeError("failed to close")
                module = SimpleNamespace(
                    AstrBotRuntime=Mock(return_value=runtime),
                    PublicPages=Mock(return_value=public),
                    AdminPages=Mock(return_value=admin),
                )
                with (
                    patch(
                        "ygl_test_subject.bootstrap.loader.get_coordinator",
                        return_value=kernel,
                    ),
                    patch(
                        "ygl_test_subject.bootstrap.coordinator.RuntimeOwnerLock"
                    ) as lock,
                    patch.object(
                        self.shell_module.importlib,
                        "import_module",
                        return_value=module,
                    ),
                ):
                    if path == "startup":
                        with self.assertRaisesRegex(RuntimeError, "failed to register"):
                            await shell._start_generation()
                    else:
                        await shell._start_generation()
                        self.assertEqual(shell._state, "active")
                    generation = shell._generation
                    if path == "installation_lost":
                        shell._host_context.get_all_stars = lambda: []
                        self.assertFalse(generation.installation_current())
                        await asyncio.sleep(0)
                        await generation.cleanup_task
                    if path != "startup":
                        await shell.terminate()
                    public.close.assert_called_once_with()
                    admin.close.assert_called_once_with()
                    runtime.sync_fence.assert_called_once_with()
                    if path == "clean_unload":
                        self.assertTrue(generation._released)
                        lock.return_value.close.assert_called_once_with()
                    else:
                        record = kernel._record(generation.scope)
                        self.assertTrue(record.close_failed)
                        self.assertFalse(generation._released)
                        self.assertIsNone(record.cleanup.exception())
                        result = await kernel.acquire_core(
                            generation.scope, object(), record.epoch, "a" * 64
                        )
                        self.assertEqual(result["state"], "parked")
                        lock.return_value.close.assert_not_called()

    def registered(self, installation):
        instance = self.shell()
        instance._plugin_root = installation
        doc = json.loads((installation / "release.json").read_bytes())
        registration = SimpleNamespace(
            activated=True,
            **doc["plugin_id"],
            star_cls=instance,
            module=SimpleNamespace(__file__=str(installation / "main.py")),
            version=doc["release"],
            root_dir_name=installation.name,
        )
        instance._host_context = SimpleNamespace(get_all_stars=lambda: [registration])
        return instance

    async def test_signed_entry_rejects_changed_bytes_before_import(self):
        installation = self.install(2)
        shell = self.registered(installation)
        (installation / "requirements.txt").write_bytes(b"extra")
        with patch.object(InstalledRelease, "mount_core") as mount:
            with self.assertRaises(RuntimeBundleError):
                await shell._start_generation()
            mount.assert_not_called()
        self.assertEqual(shell._state, "failed")
        self.assertIsNone(shell._runtime)

    async def test_stopping_during_host_install_drains_before_releasing_owner(self):
        installation = self.install(
            2, ordinary=True, requirements=b"icalendar>=7\nresvg_py>=0.1.6\n"
        )
        shell = self.registered(installation)
        entered, release = asyncio.Event(), asyncio.Event()

        async def hold(**kwargs):
            entered.set()
            await release.wait()

        installer = AsyncMock(side_effect=hold)
        with (
            patch.dict(
                sys.modules,
                {
                    "icalendar": None,
                    "resvg_py": None,
                    "astrbot.core": SimpleNamespace(
                        pip_installer=SimpleNamespace(install=installer)
                    ),
                },
            ),
            patch.object(InstalledRelease, "mount_core") as mount,
        ):
            startup = asyncio.create_task(shell._start_generation())
            try:
                await asyncio.wait_for(entered.wait(), 5)
                generation = shell._generation
                self.generations.append(generation)
                stop = asyncio.create_task(shell.terminate())
                await asyncio.sleep(0)
                self.assertTrue(shell._stopping)
                self.assertFalse(stop.done())
                self.assertFalse(generation._released)
            finally:
                release.set()
                await startup
            await stop
            self.assertTrue(generation._released)
            mount.assert_not_called()
        installer.assert_awaited_once_with(
            package_name="icalendar>=7", allow_target_upgrade=False
        )

    async def test_slow_feature_install_allows_start_but_keeps_owner_until_drained(
        self,
    ):
        release = asyncio.Event()

        async def hold(**kwargs):
            await release.wait()

        installer = AsyncMock(side_effect=hold)
        self.enterContext(
            patch.dict(
                sys.modules,
                {
                    "icalendar": None,
                    "astrbot.core": SimpleNamespace(
                        pip_installer=SimpleNamespace(install=installer)
                    ),
                },
            )
        )
        with (
            patch("ygl_test_subject.bootstrap.dependencies._FEATURE_WAIT_SECONDS", 0),
            self.assertLogs("test.astrbot.plugin.game_link", "WARNING") as logs,
        ):
            try:
                shell, _, _ = await self.ordinary_runtime(with_builtin=True)
                self.assertTrue(shell._runtime.ready)
                generation = shell._generation
                self.assertFalse(generation.install_task.done())
                stop = asyncio.create_task(shell.terminate())
                await asyncio.sleep(0)
                self.assertFalse(generation._released)
                self.assertFalse(generation.install_task.cancelled())
            finally:
                release.set()
            await stop
            self.assertTrue(generation._released)
            self.assertTrue(generation.install_task.done())
        installer.assert_awaited_once()
        self.assertIn("安装仍在进行", "".join(logs.output))

    async def test_changed_requirements_not_used_to_install_or_mount(self):
        installation = self.install(2, ordinary=True, requirements=b"icalendar>=7\n")
        shell = self.registered(installation)
        (installation / "requirements.txt").write_bytes(b"other_pkg>=1\n")
        with (
            patch.dict(sys.modules, {"icalendar": None}),
            patch.object(self.shell_module, "restore_requirements") as restore,
            patch.object(InstalledRelease, "mount_core") as mount,
        ):
            with self.assertRaises(RuntimeBundleError):
                await shell._start_generation()
            restore.assert_not_called()
            mount.assert_not_called()

    async def test_actual_native_entry_rejects_external_downgrade_and_collision(self):
        old, digest = await self.capture(self.install(2))
        self.cache.publish("ygl_core", digest)
        old.release()
        self.cache.close()
        for installation in (self.install(1), self.install(2, "collision")):
            instance = self.registered(installation)
            with patch.object(InstalledRelease, "mount_core") as mount:
                with self.assertRaisesRegex(RuntimeBundleError, "core_release_replay"):
                    await instance._start_generation()
                mount.assert_not_called()
            self.assertEqual(instance._state, "failed")
        self.assertEqual(
            next(iter(migrate_release_heads(self.data).values()))["release_sequence"], 2
        )

    async def test_actual_shell_compatible_forward_sequence_runs_without_restart(self):
        class Runtime:
            def __init__(self, *args, **kwargs):
                self.ready = False

            async def initialize(self):
                self.ready = True

            def sync_fence(self):
                self.ready = False

            async def fence_durable_owner(self):
                pass

            async def cleanup_until_quiet(self):
                pass

        class Pages:
            def __init__(self, *args):
                pass

            def register(self):
                pass

            def close(self):
                pass

        self.cache.close()
        for sequence in (2, 3):
            instance = self.registered(self.install(sequence))
            with patch(
                "ygl_test_subject.main.importlib.import_module",
                return_value=SimpleNamespace(
                    AstrBotRuntime=Runtime, PublicPages=Pages, AdminPages=Pages
                ),
            ):
                await instance._start_generation()
            self.generations.append(instance._generation)
            self.assertEqual(instance._state, "active")
            self.assertEqual(instance._running_version, f"0.2.{sequence}")
            self.assertTrue(instance._runtime.ready)
            self.assertEqual((await instance._generation.terminate())["state"], "quiet")
        self.assertEqual(
            next(iter(migrate_release_heads(self.data).values()))["release_sequence"], 3
        )


if __name__ == "__main__":
    unittest.main()
