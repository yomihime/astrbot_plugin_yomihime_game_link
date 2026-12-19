"""Native private-key file safety; all material is synthetic and temporary."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ygl_test_subject.infrastructure.managed_key_file import (
    ManagedKeyFileError,
    ManagedKeyFiles,
)
from ygl_test_subject.infrastructure.windows.maintenance import _Ace
from ygl_test_subject.infrastructure.windows.managed_key_io import _edge_acl


class _DescriptorNative:
    def __init__(self, owner: bytes, aces: tuple[_Ace, ...]):
        self.owner = owner
        self.aces = aces

    def descriptor(self, _handle):
        return self.owner, self.aces

    def _fixed_sid(self, value):
        if value == "S-1-3-4":
            return bytes.fromhex("010100000000000304000000")
        return value.encode("ascii")


class ManagedKeyAclTests(unittest.TestCase):
    def test_owner_rights_is_resolved_only_for_trusted_owner(self):
        operator = b"operator"
        trusted = (b"system", b"administrators", b"trusted-installer")
        owner_ace = _Ace(0, 0, 0x001F01FF, bytes.fromhex("010100000000000304000000"))
        _edge_acl(
            _DescriptorNative(operator, (owner_ace,)),
            object(),
            operator,
            trusted,
            parent=True,
        )
        with self.assertRaises(ManagedKeyFileError):
            _edge_acl(
                _DescriptorNative(b"outsider", (owner_ace,)),
                object(),
                operator,
                trusted,
                parent=True,
            )

    def test_effective_outsider_replace_rights_are_rejected(self):
        operator = b"operator"
        trusted = (b"system", b"administrators", b"trusted-installer")
        outsider = b"authenticated-users"
        with self.assertRaises(ManagedKeyFileError):
            _edge_acl(
                _DescriptorNative(operator, (_Ace(0, 0, 0x40, outsider),)),
                object(),
                operator,
                trusted,
                parent=True,
            )
        with self.assertRaises(ManagedKeyFileError):
            _edge_acl(
                _DescriptorNative(operator, (_Ace(0, 0, 0x10000, outsider),)),
                object(),
                operator,
                trusted,
                parent=False,
            )
        # Inherit-only rights do not apply to the ancestor itself. Private
        # data-root validation separately checks inherited child exposure.
        _edge_acl(
            _DescriptorNative(operator, (_Ace(0, 0x08, 0x40, outsider),)),
            object(),
            operator,
            trusted,
            parent=True,
        )


class ManagedKeyFilesTests(unittest.TestCase):
    def setUp(self):
        secure_parent = os.environ.get("YGL_MANAGED_KEY_TEST_ROOT")
        if os.name == "nt":
            from uuid import uuid4

            from ygl_test_subject.infrastructure.windows.managed_key_io import _pin
            from ygl_test_subject.infrastructure.windows.private import (
                create_private_directory,
                identity_private_base,
            )

            if secure_parent is None:
                self.owned_parent = create_private_directory(
                    identity_private_base(), "ygl-key-file-tests-" + uuid4().hex
                )
                # Only this new empty parent is removed after the owned temp
                # child. Nonempty/failed cleanup is reported and retained.
                self.addCleanup(self.owned_parent.rmdir)
                secure_parent = self.owned_parent
            parent = Path(secure_parent)
            if not parent.is_absolute():
                raise ManagedKeyFileError()
            # Explicit caller-supplied parents must already qualify. Never
            # change an existing ACL, silently choose another root or skip.
            with _pin(parent, parent):
                pass
            secure_parent = parent
        self.temp = tempfile.TemporaryDirectory(
            prefix="ygl-key-file-", dir=secure_parent
        )
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name)
        self.store = ManagedKeyFiles(self.data)
        self.first = "a" * 32
        self.second = "b" * 32

    def test_exclusive_create_durable_read_and_no_overwrite(self):
        self.assertEqual(self.store.entries(), ())
        self.store.create(self.first, bytes(range(32)))
        self.assertEqual(self.store.read(self.first), bytes(range(32)))
        self.assertEqual(self.store.confirm_durable(self.first), bytes(range(32)))
        self.assertEqual(self.store.entries(), (f"master-{self.first}.key",))
        with self.assertRaises(ManagedKeyFileError) as caught:
            self.store.create(self.first, b"z" * 32)
        self.assertEqual(caught.exception.code, "key_file_exists")
        self.assertEqual(self.store.read(self.first), bytes(range(32)))
        self.assertEqual(self.store.confirm_durable(self.first), bytes(range(32)))
        self.store.create(self.second, b"z" * 32)
        self.assertEqual(self.store.read(self.second), b"z" * 32)

    def test_inventory_preserves_unknown_and_linked_desktop_files(self):
        self.store.create(self.first, bytes(range(32)))
        key_name = f"master-{self.first}.key"
        root = self.store.root
        if os.name == "nt":
            root.rename(self.data / "KeYs")
        for name in ("DESKTOP.INI", "Thumbs.Db", ".DS_Store"):
            (root / name).write_bytes(b"synthetic desktop metadata")
        self.assertEqual(self.store.entries(), (key_name,))
        os.link(root / "Thumbs.Db", self.data / "second-link")
        (root / "DESKTOP.INI").unlink()
        (root / "DESKTOP.INI").mkdir()
        (root / "other.ini").touch()
        self.assertEqual(
            set(self.store.entries()),
            {key_name, "Thumbs.Db", "DESKTOP.INI", "other.ini"},
        )

    @unittest.skipIf(os.name == "nt", "POSIX directory link counts")
    def test_linked_directory_may_report_one_on_overlay_filesystems(self):
        self.store.create(self.first, bytes(range(32)))
        directory = self.store.root.stat()
        real_fstat = os.fstat

        def fstat(fd):
            info = real_fstat(fd)
            if os.path.samestat(directory, info):
                fields = list(info)
                fields[3] = links  # st_nlink in the portable stat_result tuple
                return os.stat_result(fields)
            return info

        with patch("os.fstat", side_effect=fstat):
            links = 1
            self.assertEqual(self.store.read(self.first), bytes(range(32)))
            links = 0
            with self.assertRaises(ManagedKeyFileError):
                self.store.read(self.first)

    def test_invalid_names_and_lengths_never_create(self):
        for identifier in ("../escape", "A" * 32, "", "a" * 31):
            with (
                self.subTest(identifier=identifier),
                self.assertRaises(ManagedKeyFileError),
            ):
                self.store.create(identifier, b"x" * 32)
        with self.assertRaises(ManagedKeyFileError):
            self.store.create(self.first, b"short")
        self.assertEqual(self.store.entries(), ())

    def test_truncated_file_and_hardlink_are_rejected_without_replacement(self):
        self.store.create(self.first, b"s" * 32)
        original = self.store.root / f"master-{self.first}.key"
        link = self.store.root / "other.key"
        os.link(original, link)
        with self.assertRaises(ManagedKeyFileError):
            self.store.read(self.first)
        with self.assertRaises(ManagedKeyFileError):
            self.store.confirm_durable(self.first)
        link.unlink()
        self.assertEqual(self.store.read(self.first), b"s" * 32)
        # A candidate interrupted before a complete write must not be adopted.
        (self.store.root / f"master-{self.second}.key").write_bytes(b"YGLK\x01")
        with self.assertRaises(ManagedKeyFileError):
            self.store.read(self.second)
        with self.assertRaises(ManagedKeyFileError):
            self.store.confirm_durable(self.second)

    @unittest.skipIf(os.name == "nt", "POSIX directory fsync injection")
    def test_existing_keys_directory_rechecks_parent_fsync(self):
        original_fsync = os.fsync
        parent_identity = (self.data.stat().st_dev, self.data.stat().st_ino)

        def fail_parent(handle):
            info = os.fstat(handle)
            if (info.st_dev, info.st_ino) == parent_identity:
                raise OSError("synthetic parent sync failure")
            return original_fsync(handle)

        with patch("os.fsync", side_effect=fail_parent):
            with self.assertRaises(ManagedKeyFileError):
                self.store.create(self.first, b"x" * 32)
        self.assertTrue(self.store.root.is_dir())
        with patch("os.fsync", side_effect=fail_parent):
            with self.assertRaises(ManagedKeyFileError):
                self.store.create(self.first, b"x" * 32)
        self.store.create(self.first, b"x" * 32)
        with patch("os.fsync", side_effect=fail_parent):
            with self.assertRaises(ManagedKeyFileError):
                self.store.confirm_durable(self.first)
        self.assertEqual(self.store.confirm_durable(self.first), b"x" * 32)

    def test_private_directory_and_existing_link_rejected(self):
        external = self.data / "external"
        external.mkdir()
        try:
            (self.data / "keys").symlink_to(external, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("native symlink creation unavailable")
        with self.assertRaises(ManagedKeyFileError):
            self.store.create(self.first, b"s" * 32)
        self.assertFalse((external / f"master-{self.first}.key").exists())


if __name__ == "__main__":
    unittest.main()
