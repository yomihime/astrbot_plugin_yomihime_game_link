"""Legacy Windows credential round trips with real inherited Launcher permissions."""

import ctypes
import hashlib
import os
import shutil
import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch

from ygl_test_subject.core.contracts.storage import SecretTarget
from ygl_test_subject.core.ports import SecretOwner
from ygl_test_subject.infrastructure.managed_key_file import ManagedKeyFileError
from ygl_test_subject.infrastructure.managed_key_manager import ManagedKeyManager
from ygl_test_subject.infrastructure.private_storage import (
    PrivateStorageError,
    resolve_private_storage,
)
from ygl_test_subject.infrastructure.secret_codec import AESGCMSecretCodec
from ygl_test_subject.infrastructure.secret_store import (
    SecretStoreUnavailable,
    SQLiteSecretStore,
)
from ygl_test_subject.infrastructure.sqlite.database import SQLiteDatabase
from ygl_test_subject.infrastructure.windows import fs
from ygl_test_subject.infrastructure.windows.maintenance import (
    READ_CONTROL,
    _SecurityNative,
)

from tests.storage import test_private_storage as native_fixture


@unittest.skipUnless(os.name == "nt", "Windows native legacy storage")
class LegacyWindowsCredentialTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fixture = native_fixture.WindowsPrivateStorageTests
        fixture.setUp(self)
        self.enterContext(patch.dict(os.environ, {"YGL_SECRET_KEY": ""}))
        parent = fixture.descriptor_directory(
            self, "parent", "(A;OICIIO;0x1301bf;;;AU)(A;OICIIO;0x1200a9;;;BU)"
        )
        self.data = parent / "launcher" / "instances" / "synthetic" / "core" / "data"
        self.data.mkdir(parents=True)
        self.assert_inherited_launcher_permissions(self.data)
        # Seed a pre-existing selected managed key and encrypted receipt with
        # normal private storage, then place just the synthetic data in the old layout.
        seed = resolve_private_storage(self.original, private_base=self.owned)
        async with self.services(seed) as (manager, store):
            self.assertTrue((await manager.startup())["ready"])
            self.old_ref = await self.save(store, b"SYNTHETIC LEGACY VALUE", "previous")
        shutil.copyfile(seed.database_path, self.data / "runtime.sqlite3")
        shutil.copytree(
            seed.secret_root, self.data / "secrets", copy_function=shutil.copyfile
        )
        # A Launcher restore may recreate the directory with inherited ACLs.
        keys = self.data / "keys"
        keys.mkdir()
        self.assert_inherited_launcher_permissions(keys)
        (key,) = (seed.key_data_root / "keys").glob("master-*.key")
        shutil.copyfile(key, keys / key.name)
        self.assert_inherited_launcher_permissions(keys / key.name)
        (self.key_file,) = (self.data / "keys").glob("master-*.key")

    def inherited_permissions(self, path):
        native = _SecurityNative()
        value = fs._handle_value(
            native.CreateFileW(
                str(path),
                READ_CONTROL,
                7,
                None,
                fs.OPEN_EXISTING,
                fs.FILE_FLAG_BACKUP_SEMANTICS | fs.FILE_FLAG_OPEN_REPARSE_POINT,
                None,
            )
        )
        self.assertIsNotNone(value)
        with fs._Handle(native, value) as handle:
            _, aces = native.descriptor(handle)
        return {
            (ace.sid, ace.mask)
            for ace in aces
            if ace.kind == 0 and ace.flags & 0x10 and not ace.flags & 0x08
        }

    def assert_inherited_launcher_permissions(self, path):
        native = _SecurityNative()
        effective_inherited = self.inherited_permissions(path)
        self.assertIn((native._fixed_sid("S-1-5-11"), 0x1301BF), effective_inherited)
        self.assertIn(
            (native._fixed_sid("S-1-5-32-545"), 0x1200A9), effective_inherited
        )

    @asynccontextmanager
    async def services(self, layout):
        with layout.open_guard(isolate_credentials=True) as guard:
            database = SQLiteDatabase(layout.database_path)
            try:
                database.initialize()
                manager = ManagedKeyManager(
                    database,
                    layout.key_data_root,
                    layout.secret_root,
                    storage_security=layout.security_status,
                    storage_layout=layout,
                    storage_write_guard=layout.assert_credential_writable,
                    storage_read_guard=getattr(
                        guard, "assert_credentials_readable", None
                    ),
                )
                yield (
                    manager,
                    SQLiteSecretStore(
                        database,
                        layout.secret_root,
                        codec=AESGCMSecretCodec(manager),
                        key_manager=manager,
                    ),
                )
            finally:
                await database.executor.close()

    async def save(self, store, value, operation):
        target = SecretTarget("owner", "game_link/ff14", "client_secret")
        receipt = await store.stage(
            value, target=target, operation_id=operation, expected_config_revision=0
        )
        claimed = await store.claim_for_config(
            receipt,
            target=target,
            operation_id=operation,
            expected_config_revision=0,
            expected_ledger_revision=receipt.ledger_revision,
        )
        await store.finalize_active(claimed, metadata_revision=1)
        return receipt.secret_ref

    def legacy_layout(self):
        layout = resolve_private_storage(self.data, private_base=self.owned)
        self.assertEqual(layout.security_status, "legacy_review_required")
        self.assertEqual(layout.database_path, self.data / "runtime.sqlite3")
        return layout

    async def test_existing_managed_key_reads_writes_and_reopens(self):
        new_value = b"SYNTHETIC UPDATED VALUE"
        old_owner = SecretOwner("owner", "game_link/ff14", "client_secret", "previous")
        new_owner = SecretOwner("owner", "game_link/ff14", "client_secret", "updated")
        key_identity = self.key_file.stat().st_ino
        key_digest = hashlib.sha256(self.key_file.read_bytes()).digest()
        layout = self.legacy_layout()
        with self.assertRaises(PrivateStorageError):
            layout.assert_credential_writable(for_migration=True)
        async with self.services(layout) as (manager, store):
            self.assertTrue((await manager.startup())["ready"])
            self.assertEqual(
                await store.read(self.old_ref, owner=old_owner),
                b"SYNTHETIC LEGACY VALUE",
            )
            ref = await self.save(store, new_value, "updated")
            blob = self.data / "secrets" / (ref.token + ".blob")
            self.assertNotIn(new_value, blob.read_bytes())
        async with self.services(self.legacy_layout()) as (manager, store):
            self.assertTrue((await manager.startup())["ready"])
            self.assertEqual(await store.read(ref, owner=new_owner), new_value)
            self.assertEqual(
                await store.read(self.old_ref, owner=old_owner),
                b"SYNTHETIC LEGACY VALUE",
            )
        self.assertEqual(list(self.key_file.parent.iterdir()), [self.key_file])
        self.assertEqual(self.key_file.stat().st_ino, key_identity)
        self.assertEqual(
            hashlib.sha256(self.key_file.read_bytes()).digest(), key_digest
        )
        self.assert_inherited_launcher_permissions(self.data)

    async def test_extra_inherited_reader_on_old_ciphertext_allows_reopen_and_save(
        self,
    ):
        fixture = native_fixture.WindowsPrivateStorageTests
        secrets = self.data / "secrets"
        original = secrets.rename(self.owned / "original")
        fixture.descriptor_directory(
            self, secrets.relative_to(self.owned), "(A;OICIID;0x1200a9;;;WD)"
        )
        shutil.copytree(
            original, secrets, copy_function=shutil.copyfile, dirs_exist_ok=True
        )
        layout = self.legacy_layout()
        blob = layout.secret_root / (self.old_ref.token + ".blob")
        for path in (layout.secret_root, blob):
            self.assertIn(
                (_SecurityNative()._fixed_sid("S-1-1-0"), 0x1200A9),
                self.inherited_permissions(path),
            )
        owner = SecretOwner("owner", "game_link/ff14", "client_secret", "previous")
        async with self.services(layout) as (manager, store):
            self.assertTrue((await manager.startup())["ready"])
            self.assertEqual(
                await store.read(self.old_ref, owner=owner), b"SYNTHETIC LEGACY VALUE"
            )
            ref = await self.save(store, b"UPDATED CIPHERTEXT", "updated")
        async with self.services(self.legacy_layout()) as (manager, store):
            self.assertTrue((await manager.startup())["ready"])
            updated = SecretOwner("owner", "game_link/ff14", "client_secret", "updated")
            self.assertEqual(
                await store.read(ref, owner=updated), b"UPDATED CIPHERTEXT"
            )

    async def test_existing_database_initializes_its_first_private_key(self):
        data = self.data.with_name("another-data")
        data.mkdir()
        database = SQLiteDatabase(data / "runtime.sqlite3")
        try:
            database.initialize()
        finally:
            await database.executor.close()
        layout = resolve_private_storage(data, private_base=self.owned)
        self.assertEqual(layout.security_status, "legacy_review_required")
        self.assertFalse((data / "keys").exists())
        async with self.services(layout) as (manager, store):
            status = await manager.startup()
            self.assertEqual(status["source"], "managed")
            self.assertTrue(status["ready"])
            await self.save(store, b"SYNTHETIC FIRST VALUE", "first")
        (created,) = (data / "keys").glob("master-*.key")
        from ygl_test_subject.infrastructure.windows.managed_key_io import (
            confirm_key_durable,
        )

        # Publication always requires a private file even in this inherited tree.
        key = confirm_key_durable(data, created.parent, created.name, 38, legacy=True)
        self.assertEqual(len(key), 37)

    def create_readable_file(self, path, payload):
        from ygl_test_subject.infrastructure.windows.managed_key_io import (
            _bindings,
            _SecurityAttributes,
        )

        native = _SecurityNative()
        _bindings(native)
        descriptor = ctypes.c_void_p()
        self.assertTrue(
            native.security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                "D:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;OW)(A;;FR;;;BU)",
                1,
                ctypes.byref(descriptor),
                None,
            )
        )
        try:
            attributes = _SecurityAttributes(
                ctypes.sizeof(_SecurityAttributes), descriptor, False
            )
            value = fs._handle_value(
                native.CreateFileW(
                    str(path), READ_CONTROL, 7, ctypes.byref(attributes), 1, 0, None
                )
            )
            self.assertIsNotNone(value)
            with fs._Handle(native, value) as handle:
                _, aces = native.descriptor(handle)
                self.assertTrue(
                    any(
                        ace.kind == 0
                        and ace.sid == native._fixed_sid("S-1-5-32-545")
                        and ace.mask & fs.FILE_READ_DATA
                        for ace in aces
                    )
                )
        finally:
            native.LocalFree(descriptor)
        path.write_bytes(payload)

    async def test_explicitly_readable_key_file_still_blocks_native_read(self):
        key_id = "b" * 32
        decoy = self.key_file.with_name("master-" + key_id + ".key")
        self.create_readable_file(decoy, b"YGLK\x01" + bytes(32))
        async with self.services(self.legacy_layout()) as (manager, _store):
            with self.assertRaises(ManagedKeyFileError):
                manager.files.read(key_id)

    async def test_live_secret_read_rejects_a_second_link_until_removed(self):
        layout = self.legacy_layout()
        blob = layout.secret_root / (self.old_ref.token + ".blob")
        alias = self.owned / "second-link"
        owner = SecretOwner("owner", "game_link/ff14", "client_secret", "previous")
        async with self.services(layout) as (manager, store):
            self.assertTrue((await manager.startup())["ready"])
            os.link(blob, alias)
            try:
                self.assertEqual(blob.stat().st_nlink, 2)
                with self.assertRaises(SecretStoreUnavailable):
                    await store.read(self.old_ref, owner=owner)
            finally:
                alias.unlink()
            self.assertEqual(
                await store.read(self.old_ref, owner=owner), b"SYNTHETIC LEGACY VALUE"
            )

    async def test_readable_ciphertext_blocks_readiness_without_changing_key(self):
        layout = self.legacy_layout()
        blob = layout.secret_root / (self.old_ref.token + ".blob")
        original = blob.rename(self.owned / "original-ciphertext")
        self.create_readable_file(blob, original.read_bytes())
        self.assertFalse(blob.samefile(original))
        self.assertEqual(blob.read_bytes(), original.read_bytes())
        key_identity = self.key_file.stat().st_ino
        key_digest = hashlib.sha256(self.key_file.read_bytes()).digest()
        async with self.services(layout) as (manager, _store):
            for operation in (manager.startup, manager.status):
                with self.subTest(operation=operation.__name__):
                    self.assertFalse((await operation())["ready"])
        self.assertEqual(list(self.key_file.parent.iterdir()), [self.key_file])
        self.assertEqual(self.key_file.stat().st_ino, key_identity)
        self.assertEqual(
            hashlib.sha256(self.key_file.read_bytes()).digest(), key_digest
        )
