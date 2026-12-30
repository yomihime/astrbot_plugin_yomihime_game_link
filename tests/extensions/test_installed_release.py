import importlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from ygl_test_subject.extensions.installed_release import InstalledRelease
from ygl_test_subject.extensions.release_limits import RuntimeBundleError

from tests.extensions.test_private_runtime_bundle import DLC, SDK, _release, _write


def install(root, payload, kind):
    _write(root, payload)
    doc = _release(payload, package_id="ygl_core" if kind == "core" else "sample")
    doc.update(schema="ygl.release/2")
    del doc["channel"], doc["release_sequence"]
    (root / "release.json").write_bytes(json.dumps(doc).encode())
    return InstalledRelease(root, kind)


class InstalledReleaseTests(unittest.TestCase):
    def test_legacy_and_flat_sql_are_exclusive_and_keep_the_same_history(self):
        import sqlite3
        from contextlib import closing
        from types import SimpleNamespace

        from ygl_test_subject.infrastructure.sqlite.migrations import (
            DEFAULT_MIGRATIONS,
            MigrationDiscoveryError,
            MigrationRunner,
            installed_migrations,
        )

        sql = {p.name: p.read_bytes() for p in DEFAULT_MIGRATIONS.glob("*.sql")}
        self.assertGreaterEqual(len(sql), 32)

        def source(*prefixes):
            files = {
                prefix + "/" + name: raw
                for prefix in prefixes
                for name, raw in sql.items()
            }
            return SimpleNamespace(
                inventory=files,
                resource_root=Path("."),
                read_resource=files.__getitem__,
            )

        old = "infrastructure/sqlite/migrations"
        with self.assertRaises(MigrationDiscoveryError):
            installed_migrations(source(old, "sql"))
        with closing(sqlite3.connect(":memory:")) as db:
            MigrationRunner(db, migrations=installed_migrations(source(old))).apply()
            trace = []
            before = db.total_changes
            db.set_trace_callback(trace.append)
            MigrationRunner(db, migrations=installed_migrations(source("sql"))).apply()
            self.assertEqual(db.total_changes, before)
            self.assertFalse(any("schema_migrations WHERE version" in q for q in trace))
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone(), ("ok",))

    def test_installed_builtin_sql_and_declared_pages_use_only_the_current_release(
        self,
    ):
        from tests.host.test_private_core_integration import runtime_files

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release = install(root / "core", runtime_files(), "core")
            namespace = release.mount_core()
            self.addCleanup(release.release)
            bundled = importlib.import_module(namespace + ".adapters.astrbot.bundled")
            item = bundled.open_installed_builtin(
                release, bundled.DEFAULT_BUNDLE_SELECTION
            )
            (candidate,) = item.scanner(item.extension_root)
            self.assertEqual(candidate.package.package_id, "ff14")
            ff14 = importlib.import_module(namespace + ".modules.ff14.assembly").SUPPORT
            self.assertEqual(ff14.module_id, "ff14/ff14")
            resources = importlib.import_module(
                namespace + ".extensions.page_resources"
            )
            pages = resources.capture_page_resources(
                candidate.package._provenance, candidate.package.manifest
            )
            self.assertIn("pages/dist/entry.js", pages)
            self.assertIn("assets/ff14-meteor.png", pages)
            self.assertIn("assets/ff14-meteor.svg", pages)
            migrations = importlib.import_module(
                namespace + ".infrastructure.sqlite.migrations"
            )
            path = release.resource_root / "sql/9999_unlisted.sql"
            path.write_bytes(b"SELECT 1;")
            self.assertNotIn(
                9999, {row.version for row in migrations.installed_migrations(release)}
            )
            self.assertEqual(set(root.iterdir()), {release.resource_root})

    def test_undeclared_or_changed_source_policy_cannot_grant_authority(self):
        from ygl_test_subject.services.external_source_policies import (
            POLICY_FILE,
            ExternalSourcePolicies,
        )

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release = install(root, SDK, "core")
            (root / POLICY_FILE).write_bytes(b"not an admitted policy")
            self.assertIsNone(ExternalSourcePolicies.load(root, release).payload)
            payload = b'{"schema_version":1,"packages":[]}'
            release = install(root, {**SDK, POLICY_FILE: payload}, "core")
            self.assertEqual(
                ExternalSourcePolicies.load(root, release).payload, payload
            )
            (root / POLICY_FILE).write_bytes(payload.replace(b"1", b"2"))
            with self.assertRaisesRegex(RuntimeBundleError, "artifact_tampered"):
                ExternalSourcePolicies.load(root, release)

    def test_twenty_updates_read_current_code_without_mirroring(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app, plugin = root / "core", root / "dlc"
            before = set(sys.meta_path)
            for update in range(20):
                value = f"v{update:02d}"
                py = "packages/sample/late.py"
                core = install(app, SDK, "core")
                core.mount_core()
                package = install(
                    plugin, {**DLC, py: f"VALUE={value!r}".encode()}, "dlc"
                )
                os.utime(plugin / py, (1120000000, 1120000000))
                package.mount_package(core, "sample", "packages/sample")
                factory = package.resolve("factory:Factory")
                sdk = importlib.import_module(
                    core.namespace + ".yomihime_game_link_sdk.services"
                )
                self.assertIs(factory.config_type(), sdk.ConfigSnapshot)
                self.assertEqual(factory.lazy(), value)
                self.assertEqual(core.release(), "retained_busy")
                self.assertEqual(package.release(), "released")
                self.assertEqual(core.release(), "released")
                self.assertFalse(
                    any(name.startswith(core.namespace) for name in sys.modules)
                )
            self.assertEqual(set(sys.meta_path), before)
            self.assertEqual(set(root.iterdir()), {app, plugin})
            self.assertFalse(list(root.rglob("*.pyc")))

    def test_replaced_lazy_source_refuses_to_execute_and_reinstall_recovers(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for tamper in (True, False):
                core = install(root, {**SDK, "later.py": b"VALUE = 1"}, "core")
                namespace = core.mount_core()
                try:
                    if tamper:
                        (root / "later.py").write_bytes(b"VALUE = 2")
                        with self.assertRaisesRegex(
                            RuntimeBundleError, "artifact_tampered"
                        ):
                            importlib.import_module(namespace + ".later")
                    else:
                        self.assertEqual(
                            importlib.import_module(namespace + ".later").VALUE, 1
                        )
                finally:
                    self.assertEqual(core.release(), "released")
