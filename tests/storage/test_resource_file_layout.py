from __future__ import annotations

import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from ygl_test_subject.infrastructure.files import LocalSafeFileStore
from ygl_test_subject.infrastructure.legacy_resources import migrate_legacy_resources
from ygl_test_subject.infrastructure.resource_layout import (
    checked_relative,
    relative_name,
)
from ygl_test_subject.infrastructure.sqlite.database import SQLiteDatabase
from ygl_test_subject.infrastructure.sqlite.repositories_cache_resources import (
    SQLiteResourceRepository,
)

from yomihime_game_link_sdk.storage import GrantReference, OwnerScope, ResourceMetadata


class ResourceLayoutTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.database = SQLiteDatabase(self.root / "runtime.sqlite3")
        self.addAsyncCleanup(self.database.executor.close)
        self.scope = OwnerScope.public()
        self.files = self.reopen()

    def reopen(self):
        self.repo = SQLiteResourceRepository(
            self.database,
            LocalSafeFileStore(self.root, legacy_root=self.root / "files"),
        )
        return self.repo.file_store

    async def publish(
        self, content, *, scope=None, purpose="covers", key="730", cls="raw"
    ):
        scope = scope or self.scope
        stage = await self.files.stage("publish", content, scope)
        await self.files.replace_managed(
            stage,
            media_type="image/jpeg",
            cache_class=cls,
            placement=("steam_dlc-steam", purpose, key),
        )
        meta = ResourceMetadata(stage.asset_id, "image/jpeg", scope, len(content))
        await self.repo.register(
            meta,
            expected_revision=await self.repo.current_revision(stage.asset_id, scope),
        )
        return stage.asset_id, await self.files.path_for(stage.asset_id, scope)

    async def test_public_names_collisions_and_reuse_after_reopen(self):
        first, path = await self.publish(b"first")
        directory = self.root / "cache" / "steam_dlc-steam" / "covers"
        self.assertEqual(path, directory / "730.jpg")
        _, changed = await self.publish(b"second")
        self.assertRegex(changed.name, r"^730-[a-f0-9]+\.jpg$")
        unknown = directory / "731.jpg"
        unknown.write_bytes(b"hand placed")
        _, third = await self.publish(b"third", key="731")
        self.assertNotEqual(third, unknown)
        self.files = self.reopen()
        with (
            patch.object(Path, "glob", side_effect=AssertionError("scan")),
            patch.object(Path, "iterdir", side_effect=AssertionError("scan")),
        ):
            self.assertEqual(await self.files.read(first, self.scope), b"first")
            self.assertIsNotNone(await self.files.identity(first, self.scope))
            same, reused = await self.publish(b"first", purpose="avatars", key="555")
            self.assertEqual((same, reused), (first, path))
            await self.files.remove_managed(first, self.scope)
        self.assertFalse(path.exists())
        self.assertFalse((directory.parent / "avatars").exists())
        self.assertEqual(changed.read_bytes(), b"second")
        self.assertEqual(unknown.read_bytes(), b"hand placed")
        self.assertEqual(list((self.root / "tmp").iterdir()), [])

    async def test_scope_and_durable_placement(self):
        same, public = await self.publish(b"same")
        user = OwnerScope.user("alice")
        own, private = await self.publish(
            b"same", scope=user, cls="output", purpose="jobs", key="730"
        )
        self.assertNotEqual(same, own)
        self.assertEqual(
            private.parent.relative_to(self.root).parts,
            ("outputs", "steam_dlc-steam", "jobs"),
        )
        self.assertNotIn("alice", private.name)
        self.assertNotEqual(private.name, public.name)
        with self.assertRaises(FileNotFoundError):
            await self.files.read(own, OwnerScope.user("bob"))
        stage = await self.files.stage("register", b"durable", user)
        self.assertEqual(
            self.files._temp("register", stage.asset_id, stage.scope).parent,
            self.root / "tmp",
        )
        await self.files.commit(
            stage,
            ResourceMetadata(stage.asset_id, "text/plain", user, 7),
            placement=("ff14", "registered", None),
        )
        durable = await self.files.path_for(stage.asset_id, user)
        self.assertEqual(
            durable.parent.relative_to(self.root).parts,
            ("resources", "ff14", "registered"),
        )
        self.assertEqual(durable.suffix, ".txt")

    async def test_migrate_short_files_and_markers_only_for_indexed_rows(self):
        payload = b"content from previous candidate"
        asset = self.files.content_id(payload, self.scope)
        legacy = self.files._short_legacy(asset, self.scope)
        legacy.parent.mkdir(parents=True)
        legacy.write_bytes(payload)
        unknown = legacy.parent / "unindexed"
        unknown.write_text("keep")
        meta = ResourceMetadata(asset, "text/plain", self.scope, len(payload))
        await self.repo.register(meta)
        _, marker, _ = self.files._markers(asset, self.scope, ".orphan")
        marker.parent.mkdir(parents=True)
        marker.write_text("orphan")
        self.assertEqual(await self.files.read(asset, self.scope), payload)
        manager = self.repo.managed_cache
        async with manager.lease(asset, self.scope):
            with self.assertRaises(BlockingIOError):
                await migrate_legacy_resources(
                    self.files,
                    self.database.executor,
                    lambda: None,
                    maintenance=manager.maintenance,
                )
        self.assertTrue(legacy.is_file())
        self.assertEqual(
            await migrate_legacy_resources(
                self.files, self.database.executor, lambda: None
            ),
            1,
        )
        moved = await self.files.path_for(asset, self.scope)
        self.assertEqual(
            moved.parent, self.root / "resources" / "legacy" / "registered"
        )
        self.assertEqual(moved.read_bytes(), payload)
        self.assertFalse(legacy.exists())
        self.assertFalse(marker.exists())
        self.assertTrue(self.files._orphan(asset, self.scope).exists())
        self.assertEqual(unknown.read_text(), "keep")
        self.assertEqual(
            await migrate_legacy_resources(
                self.files, self.database.executor, lambda: None
            ),
            0,
        )

    async def test_interrupted_reservation_requires_matching_bytes(self):
        asset = self.files.content_id(b"expected", self.scope)
        target, published = await self.files._destination(
            asset, self.scope, ("ff14", "covers", "22"), "image/png", "raw"
        )
        self.assertFalse(published)
        target.parent.mkdir(parents=True)
        target.write_bytes(b"hand placed after interrupted reservation")
        with self.assertRaises(FileNotFoundError):
            await self.files.read(asset, self.scope)
        stage = await self.files.stage("retry", b"expected", self.scope)
        await self.files.replace_managed(
            stage,
            placement=("ff14", "covers", "22"),
            media_type="image/png",
            cache_class="raw",
        )
        self.assertEqual(
            target.read_bytes(), b"hand placed after interrupted reservation"
        )
        resumed = await self.files.path_for(asset, self.scope)
        self.assertNotEqual(resumed, target)
        self.assertEqual(resumed.read_bytes(), b"expected")
        await self.files.remove_managed(asset, self.scope)
        self.assertTrue(target.exists())
        self.assertFalse(resumed.exists())

        asset = self.files.content_id(b"interrupted after rename", self.scope)
        resumed, published = await self.files._destination(
            asset, self.scope, ("ff14", "covers", "22"), "image/png", "raw"
        )
        self.assertFalse(published)
        resumed.write_bytes(b"interrupted after rename")
        self.assertEqual(
            await self.reopen().read(asset, self.scope), b"interrupted after rename"
        )
        self.assertTrue((await self.files._mapped(asset, self.scope))[1])

    async def test_legacy_authorized_aliases_keep_both_exact_registrations(self):
        first = OwnerScope.authorized("a:b", GrantReference("c", 1))
        second = OwnerScope.authorized("a", GrantReference("b:c", 1))
        data = b"shared legacy content address"
        asset = self.files.content_id(data, first)
        self.assertEqual(asset, self.files.content_id(data, second))
        legacy = self.files._old_final(asset, first)
        self.assertEqual(legacy, self.files._old_final(asset, second))
        legacy.parent.mkdir(parents=True)
        legacy.write_bytes(data)
        for scope in (first, second):
            await self.repo.register(
                ResourceMetadata(asset, "text/plain", scope, len(data))
            )
        self.assertEqual(
            await migrate_legacy_resources(
                self.files, self.database.executor, lambda: None
            ),
            0,
        )
        self.files = self.reopen()
        for scope in (first, second):
            self.assertEqual(await self.files.read(asset, scope), data)
        first_stage = await self.files.stage("same-op", data, first)
        second_stage = await self.files.stage("same-op", data, second)
        self.assertNotEqual(
            self.files._temp("same-op", asset, first),
            self.files._temp("same-op", asset, second),
        )
        self.assertNotEqual(
            self.files._pending(asset, first), self.files._pending(asset, second)
        )
        await self.files.replace_managed(first_stage, repair_existing=True)
        await self.files.discard(second_stage)
        self.assertTrue(legacy.exists())
        await self.files.remove_managed(asset, first)
        await self.repo.delete(asset, first)
        self.assertEqual(await self.reopen().read(asset, second), data)
        with self.assertRaises(FileNotFoundError):
            await self.files.read(asset, first)

    async def test_migration_reselects_an_occupied_interrupted_reservation(self):
        data = b"legacy"
        asset = self.files.content_id(data, self.scope)
        old = self.files._short_legacy(asset, self.scope)
        old.parent.mkdir(parents=True)
        old.write_bytes(data)
        await self.repo.register(
            ResourceMetadata(asset, "text/plain", self.scope, len(data))
        )
        occupied, _ = await self.files._destination(
            asset, self.scope, ("legacy", "registered", None), "text/plain", "durable"
        )
        occupied.parent.mkdir(parents=True)
        occupied.write_bytes(b"keep")
        self.assertEqual(
            await migrate_legacy_resources(
                self.files, self.database.executor, lambda: None
            ),
            1,
        )
        self.assertEqual(occupied.read_bytes(), b"keep")
        self.assertEqual(await self.files.read(asset, self.scope), data)
        self.assertFalse(old.exists())

    async def test_migration_skips_unverified_files_and_continues(self):
        for data in (b"unavailable", b"reachable via old path", b"following page item"):
            asset = self.files.content_id(data, self.scope)
            await self.repo.register(
                ResourceMetadata(asset, "text/plain", self.scope, len(data))
            )
            short = self.files._short_legacy(asset, self.scope)
            short.parent.mkdir(parents=True, exist_ok=True)
            short.write_bytes(data if data.startswith(b"following") else b"manual file")
            if data.startswith(b"reachable"):
                old = self.files._old_final(asset, self.scope)
                old.parent.mkdir(parents=True)
                old.write_bytes(data)
        report = {}
        self.assertEqual(
            await migrate_legacy_resources(
                self.files, self.database.executor, lambda: None, report=report
            ),
            2,
        )
        self.assertEqual(
            report, {"unverified_legacy_files": 2, "unavailable_legacy_assets": 1}
        )
        for data in (b"reachable via old path", b"following page item"):
            self.assertEqual(
                await self.files.read(
                    self.files.content_id(data, self.scope), self.scope
                ),
                data,
            )
        bad = self.files._short_legacy(
            self.files.content_id(b"unavailable", self.scope), self.scope
        )
        self.assertEqual(bad.read_bytes(), b"manual file")
        with self.assertRaises(FileNotFoundError):
            await self.files.read(
                self.files.content_id(b"unavailable", self.scope), self.scope
            )

    async def test_failed_publication_does_not_reserve_an_absent_file(self):
        stage = await self.files.stage("no-write", b"blocked", self.scope)
        with patch.object(
            self.files, "_prepare", side_effect=PermissionError("read only")
        ):
            with self.assertRaises(PermissionError):
                await self.files.replace_managed(stage, media_type="image/jpeg")
        self.assertIsNone(await self.files._mapped(stage.asset_id, self.scope))
        await self.files.discard(stage)

    async def test_unowned_legacy_fallback_is_preserved_on_repair_and_removal(self):
        data = b"indexed new bytes"
        asset = self.files.content_id(data, self.scope)
        short = self.files._short_legacy(asset, self.scope)
        short.parent.mkdir(parents=True)
        short.write_bytes(b"manual file")
        stage = await self.files.stage("repair", data, self.scope)
        await self.files.replace_managed(stage, repair_existing=True)
        self.assertEqual(short.read_bytes(), b"manual file")
        await self.files.remove_managed(asset, self.scope)
        self.assertEqual(short.read_bytes(), b"manual file")

    async def test_concurrent_durable_publications_share_one_reservation(self):
        other = self.reopen()
        data = b"concurrent"
        first = await self.files.stage("first", data, self.scope)
        second = await other.stage("second", data, self.scope)
        meta = ResourceMetadata(first.asset_id, "text/plain", self.scope, len(data))
        entered, finish = threading.Event(), threading.Event()
        publish = self.files._publish_sync

        def hold(*args, **kwargs):
            entered.set()
            finish.wait(timeout=3)
            return publish(*args, **kwargs)

        with (
            patch.object(self.files, "_publish_sync", side_effect=hold),
            patch.object(
                other, "_publish_sync", wraps=other._publish_sync
            ) as second_write,
        ):
            first_task = asyncio.create_task(self.files.commit(first, meta))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 1))
                second_task = asyncio.create_task(other.commit(second, meta))
                await asyncio.sleep(0.03)
                self.assertFalse(second_write.called)
            finally:
                finish.set()
            self.assertEqual(
                await asyncio.gather(first_task, second_task), [meta, meta]
            )
        await self.repo.register(meta)
        self.assertEqual(await other.read(first.asset_id, self.scope), data)
        self.assertIsNotNone(await self.files._mapped(first.asset_id, self.scope))
        self.assertEqual(len(list((self.root / "resources").rglob("*.txt"))), 1)

    def test_unsafe_components_and_bounded_long_source_labels(self):
        asset = self.files.content_id(b"large", self.scope)
        for source, purpose, key in (
            ("x" * 200, "registered", "99"),
            ("con", "../other", "NUL"),
            ("s" * 20, "t" * 14, "z" * 20),
        ):
            name = relative_name(
                asset, self.scope, (source, purpose, key), "image/jpeg", "durable"
            )
            self.assertEqual(checked_relative(name).as_posix(), name)
            self.assertLessEqual(len(name), 48)
        for name in (
            "resources/../x/0.bin",
            "cache/a/COM1/x.png",
            "cache/a/aux/x.bin",
            "cache/x/y/c:evil.png",
        ):
            with self.assertRaises(ValueError):
                checked_relative(name)
