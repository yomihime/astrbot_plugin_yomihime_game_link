import asyncio
import hashlib
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from ygl_test_subject.adapters.astrbot.bundled import _bundle_fingerprint
from ygl_test_subject.extensions.hot_update_protocol import payload_digest
from ygl_test_subject.infrastructure import legacy_artifacts as gc
from ygl_test_subject.infrastructure.runtime_owner_lock import (
    RuntimeOwnerLock,
    RuntimeOwnerLockError,
)


def artifact(root, n=1):
    payload = {f"d/f{i}": f"value {i}".encode() for i in range(n)}
    files = [
        {"path": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        for name, data in payload.items()
    ]
    digest = payload_digest(files)
    release = json.dumps(
        {
            "schema": "ygl.release/2",
            "plugin_id": {"author": "A", "name": "N"},
            "package_id": "ygl_core",
            "release": "0.2.12",
            "payload_digest": digest,
            "files": files,
        }
    ).encode()
    target = root / hashlib.sha256(release).hexdigest()
    (target / "d").mkdir(parents=True)
    for name, value in payload.items():
        (target / name).write_bytes(value)
    (target / "release.json").write_bytes(release)
    head = {
        "ygl_core:" + "b" * 64 + ":stable": {"digest": "a" * 64, "release_sequence": 9}
    }
    (root / "pins.json").write_text(
        json.dumps(
            {
                "current": {"ygl_core": target.name},
                "last_good": {},
                "release_heads": head,
            }
        )
    )
    return target, payload, digest, head


class LegacyArtifactCleanupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)
        self.archive = self.data / gc._ART

    async def test_closed_artifact_lease_and_mirror_retire_only_owned_files(self):
        target, payload, digest, head = artifact(self.archive)
        lease = self.data / gc._LEASE / ("ygl-" + digest[:12] + "-a1_b3d4e")
        (lease / "d").mkdir(parents=True)
        for path, value in payload.items():
            item = lease / path
            item.write_bytes(value)
            item.chmod(0o444)
        (lease / "d").chmod(0o555)
        manifest = b'{"package_id":"ff14"}'
        readme = b"builtin"
        fingerprint = _bundle_fingerprint({"module.py": b"code"}, manifest, readme)
        directory = self.data / gc._BUNDLE / fingerprint / "ff14"
        directory.mkdir(parents=True)
        (directory / "yomihime.manifest.json").write_bytes(manifest)
        (directory / "README.md").write_bytes(readme)
        (directory / "module.py").write_bytes(b"code")
        unrelated = self.archive / "operator.txt"
        unrelated.write_text("keep")
        stats = await gc.prune_legacy_artifacts(self.data, lambda: None)
        self.assertEqual(stats["files"], 7)
        self.assertEqual(stats["retained"], {"unrecognized_entry": 1})
        self.assertFalse(target.exists())
        self.assertFalse(lease.exists())
        self.assertFalse(directory.parent.exists())
        self.assertEqual(unrelated.read_text(), "keep")
        self.assertEqual(
            json.loads((self.data / "release-heads.json").read_text()), head
        )
        self.assertTrue((self.archive / gc._LOCK).exists())
        self.assertEqual(
            (await gc.prune_legacy_artifacts(self.data, lambda: None))["files"], 0
        )

    async def test_busy_owner_and_unknown_content_survive(self):
        path, _, _, _ = artifact(self.archive)
        lock = RuntimeOwnerLock(self.archive)
        try:
            with self.assertRaises(RuntimeOwnerLockError):
                await gc.prune_legacy_artifacts(self.data, lambda: None)
        finally:
            lock.close()
        unrelated = path / "private.txt"
        unrelated.write_text("keep")
        summary = await gc.prune_legacy_artifacts(self.data, lambda: None)
        self.assertEqual(summary["retained"], {"artifact_inventory_mismatch": 1})
        self.assertEqual(unrelated.read_text(), "keep")
        self.assertTrue((self.archive / "pins.json").exists())

    async def test_resume_after_partial_removal(self):
        target, _, _, _ = artifact(self.archive, n=24)
        had_stage = False

        def interrupt():
            nonlocal had_stage
            stage = self.archive / gc._STAGE
            if stage.exists() and not (stage / "d" / "f0").exists():
                had_stage = True
                raise asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            await gc.prune_legacy_artifacts(self.data, interrupt)
        self.assertTrue(had_stage)
        self.assertTrue((self.archive / gc._RECEIPT).is_file())
        result = await gc.prune_legacy_artifacts(self.data, lambda: None)
        self.assertGreater(result["files"], 0)
        self.assertFalse(target.exists())
        self.assertFalse((self.archive / gc._STAGE).exists())
        self.assertFalse((self.archive / gc._RECEIPT).exists())

    async def test_cancel_waits_for_worker_exit(self):
        artifact(self.archive)
        started, release = threading.Event(), threading.Event()
        original = gc._inventory

        def block(*args):
            started.set()
            if not release.wait(4):
                raise AssertionError("worker was not released")
            return (yield from original(*args))

        with patch.object(gc, "_inventory", block):
            work = asyncio.create_task(
                gc.prune_legacy_artifacts(self.data, lambda: None)
            )
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 3))
                work.cancel()
                await asyncio.sleep(0)
                self.assertFalse(work.done())
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await work
        lock = RuntimeOwnerLock(self.archive)
        lock.close()

    async def test_hardlinked_file_is_preserved(self):
        target, _, _, _ = artifact(self.archive)
        outside = self.data / "operator"
        os.link(target / "d" / "f0", outside)
        summary = await gc.prune_legacy_artifacts(self.data, lambda: None)
        self.assertEqual(summary["retained"], {"cache_path_rejected": 1})
        self.assertTrue((target / "d" / "f0").exists())
        self.assertEqual(outside.read_text(), "value 0")

    async def test_fresh_cleanup_reads_payload_once_and_changed_resume_tree_is_preserved(
        self,
    ):
        _, payload, _, _ = artifact(self.archive, n=24)
        opened = []
        original = gc._read

        def watch(path, limit):
            if path.parent.name == "d":
                opened.append(path.name)
            return original(path, limit)

        def interrupt():
            stage = self.archive / gc._STAGE
            if stage.exists() and not (stage / "d" / "f0").exists():
                raise asyncio.CancelledError

        with (
            patch.object(gc, "_read", watch),
            self.assertRaises(asyncio.CancelledError),
        ):
            await gc.prune_legacy_artifacts(self.data, interrupt)
        self.assertEqual(len(opened), len(payload))
        self.assertEqual(len(set(opened)), len(opened))
        self.assertLess((self.archive / gc._RECEIPT).stat().st_size, 2048)
        added = self.archive / gc._STAGE / "operator.txt"
        added.write_text("keep")
        with self.assertRaisesRegex(gc.RuntimeBundleError, "cleanup_inventory_changed"):
            await gc.prune_legacy_artifacts(self.data, lambda: None)
        self.assertEqual(added.read_text(), "keep")
