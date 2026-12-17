"""Credential failure cannot choose another database or admit secret reads."""

import os
import shutil
import sqlite3
import stat
import tempfile
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ygl_test_subject.core.ports import SecretOwner
from ygl_test_subject.infrastructure.key_provider import SecretKeyUnavailable
from ygl_test_subject.infrastructure.managed_key_file import ManagedKeyFileError
from ygl_test_subject.infrastructure.managed_key_manager import (
    ManagedKeyConflict,
    ManagedKeyManager,
)
from ygl_test_subject.infrastructure.private_storage import (
    PrivateStorageError,
    resolve_private_storage,
)
from ygl_test_subject.infrastructure.secret_store import (
    SecretStoreUnavailable,
    SQLiteSecretStore,
)
from ygl_test_subject.infrastructure.sqlite.database import (
    SQLiteDatabase,
    StorageEpochChangedError,
)

from yomihime_game_link_sdk.storage import SecretRef


class CredentialReadIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_blocked_storage_never_reads_inventory_key_or_environment(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = SQLiteDatabase(root / "runtime.sqlite3")
            database.initialize()
            files, environment = Mock(), Mock()
            guard = Mock(side_effect=ManagedKeyFileError())
            manager = ManagedKeyManager(
                database,
                root,
                root / "secrets",
                files=files,
                environment=environment,
                storage_read_guard=guard,
            )
            # Even an already selected manager must recheck before key reads.
            manager._generation = manager._revision = 1
            try:
                with patch.object(manager, "_file_names") as names:
                    for operation in (manager.startup, manager.status):
                        with self.assertRaises(ManagedKeyConflict) as error:
                            await operation()
                        self.assertEqual(error.exception.code, "unsafe_storage_layout")
                    with self.assertRaises(SecretKeyUnavailable):
                        manager.get_key()
                    names.assert_not_called()
                    self.assertFalse(files.mock_calls)
                    self.assertFalse(environment.mock_calls)

                connection = database.connect()
                try:
                    connection.execute(
                        "UPDATE managed_master_key SET source='managed',generation=1,"
                        "revision=1,key_id=?,key_check=? WHERE singleton=1",
                        ("a" * 32, b"s" * 32),
                    )
                    connection.execute(
                        "INSERT INTO secret_receipts(secret_token,principal_id,module_id,"
                        "field,operation_id,expected_config_revision,ledger_revision,"
                        "state,payload_name,key_generation) "
                        "VALUES('secret_fixture','fixture','ff14/ff14','client_secret',"
                        "'op1',0,1,'active','secret_fixture.blob',1)"
                    )
                finally:
                    connection.close()
                store = SQLiteSecretStore(
                    database, root / "secrets", codec=Mock(), key_manager=manager
                )
                ref = SecretRef(
                    "secret_fixture", "fixture", "ff14/ff14", "client_secret", "op1"
                )
                owner = SecretOwner("fixture", "ff14/ff14", "client_secret", "op1")
                with (
                    patch.object(Path, "read_bytes") as read,
                    patch.object(Path, "unlink") as unlink,
                ):
                    for operation in (store.read, store.delete):
                        with self.assertRaises(SecretStoreUnavailable):
                            await operation(ref, owner=owner)
                    read.assert_not_called()
                    unlink.assert_not_called()

                # The same authoritative database still supports ordinary CAS.
                def ordinary_write(unit):
                    unit.execute(
                        "INSERT INTO config_state(principal_id,module_id,revision) "
                        "VALUES('fixture','game_link/core',1)"
                    )
                    return unit.execute(
                        "UPDATE config_state SET revision=2 WHERE principal_id="
                        "'fixture' AND module_id='game_link/core' AND revision=1"
                    ).rowcount

                self.assertEqual(
                    await database.executor.run_transaction(ordinary_write), 1
                )
                self.assertEqual(
                    await database.executor.run_read(
                        lambda unit: unit.execute(
                            "SELECT revision FROM config_state WHERE principal_id="
                            "'fixture' AND module_id='game_link/core'"
                        ).fetchone()[0]
                    ),
                    2,
                )
            finally:
                await database.executor.close()


class SelectorFailureTests(unittest.TestCase):
    def test_selector_safe_read_failure_keeps_ambiguity_code(self):
        from types import SimpleNamespace

        from ygl_test_subject.infrastructure.private_storage import _read_selector

        instance = Mock()
        instance.__truediv__ = Mock(
            return_value=Mock(
                lstat=Mock(
                    return_value=SimpleNamespace(
                        st_mode=stat.S_IFREG, st_nlink=1, st_size=40
                    )
                )
            )
        )
        with patch(
            "ygl_test_subject.infrastructure.windows.managed_key_io.read_key",
            side_effect=ManagedKeyFileError(),
        ):
            with self.assertRaises(PrivateStorageError) as error:
                _read_selector(instance, Path("C:/synthetic-only"))
        self.assertEqual(error.exception.code, "ambiguous_storage")

    def test_resolver_preserves_bounded_selector_failure(self):
        from contextlib import nullcontext
        from types import SimpleNamespace

        fixture_root = Path(__file__).resolve().parent

        with (
            patch(
                "ygl_test_subject.infrastructure.private_storage.os",
                SimpleNamespace(name="nt", path=os.path),
            ),
            patch(
                "ygl_test_subject.infrastructure.windows.private.identity_private_base",
                return_value=fixture_root / "synthetic-only",
            ),
            patch(
                "ygl_test_subject.infrastructure.windows.private.create_private_directory",
                side_effect=lambda root, child: root / child,
            ),
            patch(
                "ygl_test_subject.infrastructure.windows.managed_key_io._pin",
                return_value=nullcontext(),
            ),
            patch(
                "ygl_test_subject.infrastructure.private_storage._read_selector",
                side_effect=PrivateStorageError("ambiguous_storage"),
            ),
            patch(
                "ygl_test_subject.infrastructure.private_storage._has_legacy_inventory"
            ) as inventory,
        ):
            with self.assertRaises(PrivateStorageError) as error:
                resolve_private_storage(fixture_root / "synthetic-data")
            self.assertEqual(error.exception.code, "ambiguous_storage")
            inventory.assert_not_called()


class LegacyLayoutWithoutPrivateBaseTests(unittest.TestCase):
    def setUp(self):
        from ygl_test_subject.infrastructure import private_storage
        from ygl_test_subject.infrastructure.windows import private as windows

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.local = root / "local"
        self.local.mkdir()
        self.data = root / "data"
        self.data.mkdir()
        self.database = self.data / "runtime.sqlite3"
        self.instance = (
            self.local
            / "yomihime-game-link"
            / "instances"
            / private_storage.instance_identity(self.data)
        )
        self.enterContext(
            patch.object(
                private_storage, "os", SimpleNamespace(name="nt", path=os.path)
            )
        )
        self.enterContext(
            patch.object(
                windows, "identity_private_base", side_effect=ManagedKeyFileError
            )
        )
        self.enterContext(
            patch.object(
                windows, "current_user_local_app_data", return_value=self.local
            )
        )
        self.create_private_directory = self.enterContext(
            patch.object(windows, "create_private_directory")
        )

    def _create_database(self):
        with closing(sqlite3.connect(self.database, autocommit=True)) as connection:
            connection.execute("CREATE TABLE synthetic (value TEXT)")
            connection.execute("INSERT INTO synthetic VALUES ('legacy')")

    def test_existing_database_opens_without_creating_private_scaffolding(self):
        self._create_database()
        before = self.database.read_bytes()

        layout = resolve_private_storage(self.data)

        self.assertEqual(layout.security_status, "legacy_review_required")
        self.assertEqual(layout.database_path, self.database)
        self.assertIsNone(layout.instance_root)
        self.assertFalse(self.instance.parent.parent.exists())
        self.assertEqual(self.database.read_bytes(), before)
        self.create_private_directory.assert_not_called()

    def test_private_selector_storage_or_unknown_artifact_blocks_fallback(self):
        self._create_database()
        self.instance.mkdir(parents=True)
        self.assertEqual(
            resolve_private_storage(self.data).database_path, self.database
        )
        for name in ("active.json", "storage", "storage-" + "1" * 32, "unknown"):
            with self.subTest(name=name):
                pending = self.instance / name
                pending.touch()
                try:
                    with self.assertRaises(PrivateStorageError) as error:
                        resolve_private_storage(self.data)
                    self.assertEqual(error.exception.code, "ambiguous_storage")
                finally:
                    pending.unlink()
        self.create_private_directory.assert_not_called()

    def test_private_root_and_nonstandard_sidecar_are_rejected(self):
        self._create_database()
        sidecar = self.database.with_suffix(".sqlite3-wal")
        sidecar.mkdir()
        with self.assertRaises(PrivateStorageError):
            resolve_private_storage(self.data)
        private_root = self.instance.parent / "other" / "storage"
        private_root.mkdir(parents=True)
        (private_root / "runtime.sqlite3").touch()
        with self.assertRaises(PrivateStorageError):
            resolve_private_storage(private_root)

    def test_empty_old_storage_scaffold_can_open_existing_ordinary_database(self):
        self._create_database()
        scaffold = self.instance / "storage"
        scaffold.mkdir(parents=True)
        self.assertEqual(
            resolve_private_storage(self.data).database_path, self.database
        )
        (scaffold / "runtime.sqlite3").touch()
        with self.assertRaises(PrivateStorageError):
            resolve_private_storage(self.data)

    def test_legacy_companions_without_ordinary_database_do_not_open(self):
        (self.data / "keys").mkdir()
        with self.assertRaises(PrivateStorageError):
            resolve_private_storage(self.data)
        self.assertFalse(self.database.exists())
        self.database.mkdir()
        with self.assertRaises(PrivateStorageError):
            resolve_private_storage(self.data)
        self.create_private_directory.assert_not_called()

    def test_unknown_private_inventory_blocks_fallback(self):
        self._create_database()
        self.instance.mkdir(parents=True)
        original_lstat = Path.lstat

        def inaccessible(path):
            if path == self.instance:
                raise PermissionError
            return original_lstat(path)

        with (
            patch.object(Path, "lstat", inaccessible),
            self.assertRaises(PrivateStorageError),
        ):
            resolve_private_storage(self.data)
        self.create_private_directory.assert_not_called()

    def test_fenced_legacy_database_stays_fenced(self):
        database = SQLiteDatabase(self.database)
        database.initialize()
        with closing(sqlite3.connect(self.database, autocommit=True)) as connection:
            connection.execute(
                "UPDATE private_storage_epoch SET state='fenced',operation_id='synthetic'"
            )

        layout = resolve_private_storage(self.data)

        with self.assertRaises(StorageEpochChangedError):
            SQLiteDatabase(layout.database_path).initialize()
        self.create_private_directory.assert_not_called()


@unittest.skipUnless(os.name == "nt", "Windows native storage boundary")
class WindowsStorageFaultIsolationTests(unittest.TestCase):
    def setUp(self):
        from ygl_test_subject.infrastructure.windows.private import (
            create_private_directory,
            identity_private_base,
        )

        self.owned = create_private_directory(
            identity_private_base(), "ygl-isolation-synthetic-" + uuid.uuid4().hex
        )
        self.addCleanup(shutil.rmtree, self.owned)
        data = self.owned / "data"
        data.mkdir()
        self.layout = resolve_private_storage(data, private_base=self.owned)
        with self.layout.open_guard():
            connection = sqlite3.connect(self.layout.database_path)
            connection.execute("CREATE TABLE ordinary(value TEXT)")
            connection.execute("INSERT INTO ordinary VALUES('SYNTHETIC ONLY')")
            connection.commit()
            connection.close()

    def test_credential_hardlink_is_isolated_and_guard_remains_latched(self):
        original = self.layout.secret_root / "synthetic.blob"
        original.write_bytes(b"SYNTHETIC ONLY")
        linked = self.layout.temp_root / "synthetic-link"
        os.link(original, linked)
        before = self.layout.database_path.read_bytes()
        with self.layout.open_guard(isolate_credentials=True) as guard:
            with self.assertRaises(ManagedKeyFileError):
                guard.assert_credentials_readable()
            self.assertEqual(self.layout.database_path.read_bytes(), before)
            # A cold restart is required; deleting a link does not revive a
            # handle set that failed its lifetime validation.
            linked.unlink()
            with self.assertRaises(ManagedKeyFileError):
                guard.assert_credentials_readable()
        with self.layout.open_guard() as guard:
            guard.validate()

    def test_unrelated_locked_sibling_and_backup_do_not_block_storage(self):
        from ygl_test_subject.infrastructure.windows import fs

        backup = self.layout.storage_root / "runtime.sqlite3-backup"
        backup.mkdir()
        copy = backup / "archive"
        copy.write_bytes(b"SYNTHETIC ONLY")
        os.link(copy, backup / "second-name")
        note = self.layout.storage_root / "runtime.sqlite3-notes"
        note.write_bytes(b"SYNTHETIC ONLY")
        native = fs._Native()
        handle = fs._handle_value(
            native.CreateFileW(
                str(note), fs.FILE_READ_DATA, 0, None, fs.OPEN_EXISTING, 0, None
            )
        )
        self.assertIsNotNone(handle)
        with fs._Handle(native, handle):
            with self.layout.open_guard(isolate_credentials=True) as guard:
                guard.assert_credentials_readable()
                self.layout.assert_credential_writable()
                with closing(sqlite3.connect(self.layout.database_path)) as connection:
                    row = connection.execute("SELECT value FROM ordinary").fetchone()
                    self.assertEqual(row, ("SYNTHETIC ONLY",))
            with self.assertRaises(ManagedKeyFileError):
                with self.layout.open_guard():
                    self.fail("maintenance guard must validate the full tree")

    def test_mixed_case_credential_directory_is_recursively_checked(self):
        secrets = self.layout.storage_root / "SeCrEtS"
        self.layout.secret_root.rename(secrets)
        unknown = secrets / "unknown-entry"
        unknown.write_bytes(b"SYNTHETIC ONLY")
        os.link(unknown, secrets / "second-name")
        with self.layout.open_guard(isolate_credentials=True) as guard:
            with self.assertRaises(ManagedKeyFileError):
                guard.assert_credentials_readable()
            with self.assertRaises(PrivateStorageError):
                self.layout.assert_credential_writable()

    def test_database_and_sidecar_hardlinks_never_downgrade(self):
        for name in (
            "runtime.sqlite3",
            "runtime.sqlite3-wal",
            "runtime.sqlite3-shm",
            "runtime.sqlite3-journal",
            "RUNTIME.SQLITE3-WAL",
            "Runtime.SQLite3-Mj H45678901",
        ):
            with self.subTest(name=name):
                source = self.layout.storage_root / name
                if not source.exists():
                    source.write_bytes(b"SYNTHETIC SIDECAR")
                linked = self.layout.temp_root / (name + "-link")
                os.link(source, linked)
                try:
                    with self.assertRaises(ManagedKeyFileError):
                        with self.layout.open_guard(isolate_credentials=True):
                            self.fail("database authority cannot downgrade")
                    with self.assertRaises(PrivateStorageError):
                        self.layout.assert_credential_writable()
                finally:
                    linked.unlink()
                    if name != "runtime.sqlite3":
                        source.unlink()

    def test_commit_can_unlink_open_journal_during_credential_check(self):
        from ygl_test_subject.infrastructure.windows import private

        checked = private._file_check
        database_checks = 0
        with closing(sqlite3.connect(self.layout.database_path)) as connection:
            connection.execute("PRAGMA journal_mode=DELETE")
            connection.execute("INSERT INTO ordinary VALUES('SYNTHETIC')")

            def commit_on_open(native, handle, expected, *args):
                nonlocal database_checks
                if expected.endswith("runtime.sqlite3"):
                    database_checks += 1
                elif expected.endswith("runtime.sqlite3-journal"):
                    connection.commit()
                return checked(native, handle, expected, *args)

            with patch.object(private, "_file_check", commit_on_open):
                self.layout.assert_credential_writable()
            self.assertFalse(connection.in_transaction)
            self.assertEqual(database_checks, 2)

    def test_sidecar_churn_requires_a_stable_snapshot_of_the_same_database(self):
        from ygl_test_subject.infrastructure.windows import private

        checked = private._checked_file_id
        journal = self.layout.database_path.with_name("runtime.sqlite3-journal")
        for scenario in ("appear", "disappear", "persistent", "database_replaced"):
            with self.subTest(scenario=scenario):
                journal.unlink(missing_ok=True)
                if scenario == "disappear":
                    journal.write_bytes(b"SYNTHETIC")
                checks = 0

                def rotate_before_lookup(native, named, *args, **kwargs):
                    nonlocal checks
                    if named.endswith("\\" + journal.name):
                        checks += 1
                        if checks == 1 or scenario == "persistent":
                            if journal.exists():
                                journal.unlink()
                            else:
                                journal.write_bytes(b"SYNTHETIC")
                        if checks == 1 and scenario == "database_replaced":
                            replacement = self.layout.database_path.with_suffix(".copy")
                            shutil.copyfile(self.layout.database_path, replacement)
                            replacement.replace(self.layout.database_path)
                    return checked(native, named, *args, **kwargs)

                with patch.object(private, "_checked_file_id", rotate_before_lookup):
                    if scenario in {"appear", "disappear"}:
                        self.layout.assert_credential_writable()
                        self.assertEqual(checks, 2)
                    else:
                        with self.assertRaises(PrivateStorageError):
                            self.layout.assert_credential_writable()
                        self.assertEqual(checks, 3 if scenario == "persistent" else 2)

    def test_missing_database_cannot_downgrade_a_credential_failure(self):
        self.layout.database_path.unlink()
        original = self.layout.secret_root / "synthetic.blob"
        original.write_bytes(b"SYNTHETIC ONLY")
        os.link(original, self.layout.temp_root / "synthetic-link")
        with self.assertRaises(ManagedKeyFileError):
            with self.layout.open_guard(isolate_credentials=True):
                self.fail("must not initialize another empty database")
        self.assertFalse(self.layout.database_path.exists())

    def test_strict_guard_still_rejects_credential_hardlinks(self):
        original = self.layout.secret_root / "synthetic.blob"
        original.write_bytes(b"SYNTHETIC ONLY")
        os.link(original, self.layout.temp_root / "synthetic-link")
        with self.assertRaises(ManagedKeyFileError):
            with self.layout.open_guard():
                self.fail("migration and maintenance remain strict")
