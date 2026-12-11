"""Persist physical resource names independently of their SDK registration."""

from __future__ import annotations

import asyncio
import hashlib
import stat
from pathlib import Path, PurePosixPath

from ..resource_layout import checked_relative


class SQLiteResourcePathIndex:
    def __init__(self, database, root: Path, scope_key):
        self.database = database
        self.root = root
        self._scope_key = scope_key

    def _key(self, asset_id, scope):
        if (
            not isinstance(asset_id, str)
            or not asset_id.startswith("asset_")
            or any(part in asset_id for part in ("/", "\\", "..", "\x00", "\r", "\n"))
        ):
            raise ValueError("invalid resource identity")
        return asset_id, self._scope_key(scope)

    @staticmethod
    def _status(unit, key):
        row = unit.execute(
            "SELECT relative_path,published FROM resource_paths WHERE asset_id=? AND scope_key=?",
            key,
        ).fetchone()
        return (
            (checked_relative(row[0]).as_posix(), bool(row[1]))
            if row is not None
            else None
        )

    async def status(self, asset_id, scope) -> tuple[str, bool] | None:
        key = self._key(asset_id, scope)
        return await self.database.executor.run_read(
            lambda unit: self._status(unit, key)
        )

    async def lookup(self, asset_id, scope) -> str | None:
        row = await self.status(asset_id, scope)
        return row[0] if row is not None else None

    async def has_registration(self, asset_id, scope) -> bool:
        # Legacy authorized scope strings could alias at colons inside fields.
        grant = scope.grant
        return await self.database.executor.run_read(
            lambda unit: unit.execute(
                "SELECT 1 FROM assets WHERE asset_id=? AND scope_kind=? AND user_id IS ? "
                "AND grant_id IS ? AND grant_revision IS ?",
                (
                    asset_id,
                    scope.kind.value,
                    scope.user_id,
                    grant.grant_id,
                    grant.revision,
                ),
            ).fetchone()
            is not None
        )

    def _occupied(self, candidate):
        # Never descend through a linked directory to probe another tree.
        directory = self.root
        for part in ("", *candidate.parent.parts):
            directory = directory / part
            try:
                info = directory.lstat()
            except FileNotFoundError:
                return False
            if (
                not stat.S_ISDIR(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400
            ):
                raise OSError("resource directory is not an ordinary directory")
        try:
            (self.root / candidate).lstat()
        except FileNotFoundError:
            return False
        return True

    @staticmethod
    def _candidates(preferred: PurePosixPath, key):
        yield preferred
        # Vary suffixes by identity, so many versions of one readable key
        # normally find their own name in one retry. Bound both probes and length.
        identity = repr(key).encode()
        budget = max(48, len(preferred.as_posix()))
        room = budget - len(preferred.parent.as_posix()) - len(preferred.suffix) - 1
        for attempt in range(32):
            suffix = hashlib.blake2s(
                identity + bytes([attempt]), digest_size=3
            ).hexdigest()[:room]
            prefix = preferred.stem[: max(0, room - len(suffix) - 1)]
            stem = f"{prefix}-{suffix}" if prefix else suffix
            yield preferred.with_name(stem + preferred.suffix)

    async def reserve(self, asset_id, scope, relative: str) -> str:
        key = self._key(asset_id, scope)
        preferred = checked_relative(relative)
        existing = await self.lookup(asset_id, scope)
        if existing is not None:
            return existing

        for candidate in self._candidates(preferred, key):
            if await asyncio.to_thread(self._occupied, candidate):
                continue
            name = candidate.as_posix()

            def assign(unit):
                inserted = unit.execute(
                    "INSERT INTO resource_paths(asset_id,scope_key,relative_path) VALUES (?,?,?) "
                    "ON CONFLICT DO NOTHING",
                    (*key, name),
                )
                # Another writer can win either the scoped ID or the name.
                # Only a name collision leaves this scoped identity unassigned.
                if inserted.rowcount:
                    return name
                row = self._status(unit, key)
                return row[0] if row is not None else None

            selected = await self.database.executor.run_transaction(
                assign, begin_mode="IMMEDIATE"
            )
            if selected is not None:
                return selected
        existing = await self.lookup(asset_id, scope)
        if existing is None:
            raise FileExistsError("no available resource path")
        return existing

    async def mark_published(self, asset_id, scope, relative: str) -> None:
        key = self._key(asset_id, scope)
        name = checked_relative(relative).as_posix()

        def publish(unit):
            changed = unit.execute(
                "UPDATE resource_paths SET published=1 WHERE asset_id=? AND scope_key=? AND relative_path=?",
                (*key, name),
            )
            if not changed.rowcount:
                raise FileNotFoundError("resource path reservation changed")

        await self.database.executor.run_transaction(publish, begin_mode="IMMEDIATE")

    async def release_unpublished(self, asset_id, scope, relative: str) -> None:
        key = self._key(asset_id, scope)
        name = checked_relative(relative).as_posix()
        await self.database.executor.run_transaction(
            lambda unit: unit.execute(
                "DELETE FROM resource_paths WHERE asset_id=? AND scope_key=? "
                "AND relative_path=? AND published=0",
                (*key, name),
            ).rowcount,
            begin_mode="IMMEDIATE",
        )

    async def release(self, asset_id, scope) -> None:
        key = self._key(asset_id, scope)

        def remove(unit):
            unit.execute(
                "DELETE FROM resource_paths WHERE asset_id=? AND scope_key=?", key
            )

        await self.database.executor.run_transaction(remove, begin_mode="IMMEDIATE")
