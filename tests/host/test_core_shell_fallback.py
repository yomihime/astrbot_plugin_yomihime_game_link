"""Signed Core upgrades through the native shell with an isolated SQLite store."""

import base64
import hashlib
import importlib
import json
import logging
import sqlite3
import sys
import tempfile
import types
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from ygl_test_subject.infrastructure.sqlite.migrations import discover_migrations

from tests.extensions.test_private_runtime_bundle import _release, _write
from tests.host.test_external_packages import _Font, _Transport
from tests.host.test_private_core_integration import runtime_files, runtime_module


class CoreShellRecoveryTest(unittest.IsolatedAsyncioTestCase):
    async def run_case(self, changed_migration):
        with tempfile.TemporaryDirectory(prefix="ygl-core-shell-") as temp:
            base = Path(temp).resolve()
            installation, data = base / "install", base / "data"
            installation.mkdir()
            data.mkdir()

            class Star:
                def __init__(self, context, config=None):
                    pass

                async def initialize(self):
                    pass

                async def terminate(self):
                    pass

            class Filters:
                def __getattr__(self, name):
                    return lambda *args, **kwargs: lambda callback: callback

            star_module = types.ModuleType("astrbot.api.star")
            star_module.Star = Star
            star_module.register = lambda *args, **kwargs: lambda cls: cls
            star_module.StarTools = SimpleNamespace(get_data_dir=lambda name: data)
            api_module = types.ModuleType("astrbot.api")
            api_module.logger = logging.getLogger("test.astrbot.plugin.game_link")
            event_module = types.ModuleType("astrbot.api.event")
            event_module.AstrMessageEvent = object
            event_module.filter = Filters()
            with patch.dict(
                sys.modules,
                {
                    "astrbot.api": api_module,
                    "astrbot.api.star": star_module,
                    "astrbot.api.event": event_module,
                },
            ):
                sys.modules.pop("ygl_test_subject.main", None)
                shell = importlib.import_module("ygl_test_subject.main")
            self.addCleanup(sys.modules.pop, "ygl_test_subject.main", None)
            key = Ed25519PrivateKey.generate()
            public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
            key_id = hashlib.sha256(public).hexdigest()
            files = runtime_files()
            files["main.py"] = (Path(__file__).parents[2] / "main.py").read_bytes()
            files["ygl-plugin.json"] = json.dumps(
                {
                    "schema": "ygl.plugin/1",
                    "role": "core",
                    "package_id": "ygl_core",
                    "manifest": "release.json",
                    "control_protocol": {"name": "ygl.control", "major": 1},
                }
            ).encode()
            files["release-key.json"] = json.dumps(
                {
                    "algorithm": "ed25519",
                    "key_id": key_id,
                    "public_key_base64": base64.b64encode(public).decode(),
                }
            ).encode()

            def write(version, sequence):
                _write(installation, files)
                release = _release(files, package_id="ygl_core")
                release.update(
                    release=version,
                    release_sequence=sequence,
                    plugin_id={
                        "author": "yomihime",
                        "name": "astrbot_plugin_yomihime_game_link",
                    },
                )
                raw = json.dumps(release).encode()
                (installation / "release.json").write_bytes(raw)
                (installation / "release.sig.json").write_text(
                    json.dumps(
                        {
                            "algorithm": "ed25519",
                            "key_id": key_id,
                            "signature_base64": base64.b64encode(
                                key.sign(raw)
                            ).decode(),
                        }
                    )
                )

            real_import = importlib.import_module

            class Pages:
                def __init__(self, *args):
                    pass

                def register(self):
                    pass

                def close(self):
                    pass

            def controlled_import(name, *args, **kwargs):
                if name.endswith(
                    (".adapters.astrbot.public_pages", ".adapters.astrbot.admin_pages")
                ):
                    return SimpleNamespace(PublicPages=Pages, AdminPages=Pages)
                if name.endswith(".adapters.astrbot.runtime"):
                    actual = runtime_module(
                        name.rsplit(".adapters.", 1)[0]
                    ).AstrBotRuntime

                    def runtime(*args, **kwargs):
                        return actual(
                            *args,
                            **kwargs,
                            font_manager_factory=_Font,
                            bundled_selection=None,
                            http_transport_factory=_Transport,
                            plain_factory=lambda text: text,
                            chain_factory=lambda chain: list(chain),
                        )

                    return SimpleNamespace(AstrBotRuntime=runtime)
                return real_import(name, *args, **kwargs)

            registry = []
            context = SimpleNamespace(
                get_all_stars=lambda: registry,
                get_registered_star=lambda name: next(
                    (item for item in registry if item.name == name), None
                ),
            )

            def new_star(version):
                with patch.dict(sys.modules, {"astrbot.api.star": star_module}):
                    instance = shell.YomihimeGameLink(context)
                instance._plugin_root = installation
                registry[:] = [
                    SimpleNamespace(
                        author="yomihime",
                        name="astrbot_plugin_yomihime_game_link",
                        version=version,
                        activated=True,
                        star_cls=instance,
                        root_dir_name=installation.name,
                        module=SimpleNamespace(__file__=str(installation / "main.py")),
                    )
                ]
                return instance

            imports = SimpleNamespace(import_module=controlled_import)
            write("1.0.0", 1)
            first = new_star("1.0.0")
            try:
                with patch.object(shell, "importlib", imports):
                    await first._start_generation()
                self.assertEqual(first._state, "active")
                database = Path(first._runtime._core.database.path).resolve(strict=True)
                self.assertTrue(database.is_relative_to(data))
                with closing(sqlite3.connect(database)) as connection:
                    connection.execute("CREATE TABLE user_record (value TEXT)")
                    connection.execute("INSERT INTO user_record VALUES ('original')")
                    connection.commit()
                first_epoch = first._generation.receipt["core_epoch"]
            finally:
                await first.terminate()
            source = files["services/core_runtime.py"]
            marker = b") -> CoreStartupReport:\n"
            self.assertIn(marker, source)
            files["services/core_runtime.py"] = source.replace(
                marker,
                marker
                + b'        raise RuntimeError("injected signed candidate start failure")\n',
                1,
            )
            if changed_migration:
                migration_dir = "infrastructure/sqlite/migrations"
                latest = discover_migrations(installation / migration_dir)[-1]
                probe_file = f"{latest.version + 1:04d}_fallback_probe.sql"
                files[f"{migration_dir}/{probe_file}"] = (
                    b"CREATE TABLE fallback_probe(id INTEGER);"
                )
            write("1.0.1", 2)
            successor = new_star("1.0.1")
            try:
                with (
                    patch.object(shell, "importlib", imports),
                    self.assertRaisesRegex(RuntimeError, "injected signed candidate"),
                ):
                    await successor._start_generation()
                self.assertEqual(successor._state, "failed")
                self.assertEqual(successor._installed_version, "1.0.1")
                self.assertIsNone(successor.get_ygl_endpoint_v1())
                self.assertFalse(successor._runtime.ready)
                self.assertFalse((data / "runtime-artifacts-v1").exists())
                with closing(
                    sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
                ) as connection:
                    self.assertEqual(
                        connection.execute("SELECT value FROM user_record").fetchall(),
                        [("original",)],
                    )
                    self.assertEqual(
                        bool(
                            connection.execute(
                                "SELECT name FROM sqlite_master WHERE name='fallback_probe'"
                            ).fetchone()
                        ),
                        changed_migration,
                    )
            finally:
                await successor.terminate()

            files["services/core_runtime.py"] = source
            write("1.0.2", 3)
            repaired = new_star("1.0.2")
            try:
                with patch.object(shell, "importlib", imports):
                    await repaired._start_generation()
                self.assertTrue(repaired._runtime.ready)
                self.assertEqual(repaired._state, "active")
                self.assertEqual(repaired._running_version, "1.0.2")
                self.assertEqual(repaired._running_digest, repaired._installed_digest)
                self.assertGreater(
                    repaired._generation.receipt["core_epoch"], first_epoch + 1
                )
            finally:
                await repaired.terminate()

    async def test_failed_signed_upgrade_stays_closed_until_reinstalled(self):
        await self.run_case(False)

    async def test_failed_signed_upgrade_preserves_committed_migration(self):
        await self.run_case(True)
