import asyncio
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from ygl_test_subject.infrastructure.files import LocalSafeFileStore
from ygl_test_subject.infrastructure.sqlite.database import SQLiteDatabase
from ygl_test_subject.infrastructure.sqlite.repositories_cache_resources import (
    SQLiteResourceRepository,
)
from ygl_test_subject.infrastructure.sqlite.resource_paths import (
    SQLiteResourcePathIndex,
)

from yomihime_game_link_sdk.storage import GrantReference, OwnerScope


class ResourcePathIndexTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.root = Path(sandbox.name)
        self.path = self.root / "runtime.sqlite3"
        self.database = SQLiteDatabase(self.path)
        self.addAsyncCleanup(self.database.executor.close)
        self.index = self._index(self.database)

    def _index(self, database):
        return SQLiteResourcePathIndex(
            database, self.root, SQLiteResourceRepository.managed_scope_key
        )

    async def test_exact_private_scope_survives_restart_and_release(self):
        grant = OwnerScope.authorized("a:b", GrantReference("c", 1))
        others = (
            OwnerScope.authorized("a", GrantReference("b:c", 1)),
            OwnerScope.authorized("a:b", GrantReference("c", 2)),
            OwnerScope.user("a:b"),
            OwnerScope.public(),
        )
        name = "resources/core/assets/50ce7a.bin"
        self.assertEqual(await self.index.reserve("asset_a", grant, name), name)
        self.assertEqual(await self.index.status("asset_a", grant), (name, False))
        with self.assertRaises(FileNotFoundError):
            await self.index.mark_published(
                "asset_a", grant, "resources/core/assets/other.bin"
            )
        await self.index.mark_published("asset_a", grant, name)
        restarted = SQLiteDatabase(self.path)
        self.addAsyncCleanup(restarted.executor.close)
        index = self._index(restarted)
        for other in others:
            self.assertIsNone(await index.lookup("asset_a", other))
            await index.release("asset_a", other)
        self.assertEqual(await index.lookup("asset_a", grant), name)
        self.assertEqual(await index.status("asset_a", grant), (name, True))
        await index.release("asset_a", grant)
        self.assertIsNone(await self.index.lookup("asset_a", grant))

    async def test_concurrent_first_placement_and_disk_collision(self):
        other_db = SQLiteDatabase(self.path)
        self.addAsyncCleanup(other_db.executor.close)
        await self.database.executor.initialize()
        await other_db.executor.initialize()
        other = self._index(other_db)
        public = OwnerScope.public()
        first = "cache/core/raw/logo.png"
        second = "outputs/core/news/example.png"
        wins = await asyncio.gather(
            self.index.reserve("asset_a", public, first),
            other.reserve("asset_a", public, second),
        )
        self.assertEqual(wins[0], wins[1])
        self.assertIn(wins[0], (first, second))
        collided = await self.index.reserve("asset_b", public, wins[0])
        self.assertNotEqual(collided, wins[0])
        self.assertLessEqual(len(collided), 48)
        preferred = "resources/core/assets/local.bin"
        local = self.root / preferred
        local.parent.mkdir(parents=True)
        local.write_bytes(b"existing file")
        assigned = await other.reserve("asset_c", public, preferred)
        self.assertNotEqual(assigned, preferred)
        self.assertEqual(local.read_bytes(), b"existing file")
        self.assertEqual(await self.index.lookup("asset_c", public), assigned)

    async def test_windows_uniqueness_and_normalized_paths_on_every_platform(self):
        public = OwnerScope.public()
        name = "cache/core/raw/preview.png"
        await self.index.reserve("asset_a", public, name)
        with closing(sqlite3.connect(self.path)) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(
                    "INSERT INTO resource_paths VALUES ('asset_b','other',?,0)",
                    (name.upper(),),
                )
        for invalid in (
            "../other",
            "/cache/core/raw/a.png",
            "cache/core/../a.png",
            "cache/core/raw/aux.png",
            "cache/core/raw/a.png:stream",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                await self.index.reserve("asset_b", public, invalid)
        self.assertIsNone(await self.index.lookup("asset_b", public))

    async def test_disk_checks_run_outside_sqlite_and_skip_existing_assignments(self):
        worker = await self.database.executor.run_read(
            lambda unit: threading.get_ident()
        )
        threads = []

        def probe(_):
            threads.append(threading.get_ident())
            return False

        public = OwnerScope.public()
        first = "outputs/core/news/a.png"
        with patch.object(self.index, "_occupied", probe):
            self.assertEqual(await self.index.reserve("asset_a", public, first), first)
            self.assertEqual(
                await self.index.reserve("asset_a", public, "cache/core/news/b.png"),
                first,
            )
        self.assertEqual(len(threads), 1)
        self.assertNotIn(threads[0], (worker, threading.get_ident()))

    async def test_passed_and_lazy_local_store_share_persistent_mapping(self):
        root = self.root / "assets"
        public = OwnerScope.public()
        asset_id = LocalSafeFileStore.content_id(b"one", public)
        passed = LocalSafeFileStore(root)
        repo = SQLiteResourceRepository(self.database, passed)
        lazy = SQLiteResourceRepository(self.database, root=root)
        relative = "resources/core/assets/example.bin"
        index = SQLiteResourcePathIndex(self.database, root, repo.managed_scope_key)
        await index.reserve(asset_id, public, relative)
        path = root / relative
        path.parent.mkdir(parents=True)
        path.write_bytes(b"one")
        await index.mark_published(asset_id, public, relative)
        self.assertEqual(
            await repo.file_store.path_for(asset_id, public), root / relative
        )
        self.assertEqual(
            await lazy.file_store.path_for(asset_id, public), root / relative
        )
