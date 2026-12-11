"""Relocate exact, indexed legacy files without scanning unknown contents."""

import asyncio
import os
from contextlib import nullcontext
from functools import partial

from ..services.managed_resources import drain_on_cancel, resource_source
from .files import _OccupiedReservation
from .sqlite.repositories_cache_resources import (
    SQLiteResourceRepository,
    _scope_from_row,
)


class _UnverifiedLegacyFile(ValueError):
    pass


def _sources(store, asset_id, scope):
    return tuple(
        path
        for path in (
            store._short_legacy(asset_id, scope),
            store._old_final(asset_id, scope),
        )
        if path is not None and store._plain(path)
    )


def _move(store, asset_id, scope, old, target, published):
    if not store._plain(old):
        return 0
    if not store._matches_id(old, asset_id, scope):
        raise _UnverifiedLegacyFile("indexed legacy resource content does not match")
    store._prepare(target)
    if store._plain(target):
        if not store._same_bytes(old, target):
            raise _OccupiedReservation("resource destination is occupied")
        old.unlink()
    elif os.name == "nt":
        old.rename(target)
    else:
        os.link(old, target)
        old.unlink()
    return 1


def _move_markers(store, asset_id, scope):
    for suffix in (".pending", ".orphan"):
        dest, *older = store._markers(asset_id, scope, suffix)
        for marker in older:
            if store._plain(marker):
                store._prepare(dest)
                if not store._plain(dest):
                    marker.replace(dest)
                else:
                    marker.unlink()


async def migrate_legacy_resources(
    store, executor, check_current, *, maintenance=None, report=None
):
    def legacy_present():
        return any(
            store._plain(store._legacy_root / kind, directory=True)
            for kind in ("f", "p", "public", "user", "authorized")
        )

    if not await asyncio.to_thread(legacy_present):
        return 0

    def batch(unit):
        result = []
        for row in unit.execute(
            "SELECT rowid,asset_id,media_type,scope_kind,user_id,grant_id,grant_revision "
            "FROM assets WHERE rowid>? ORDER BY rowid LIMIT 16",
            (after,),
        ):
            scope = _scope_from_row(row)
            owner = unit.execute(
                "SELECT module_id,cache_class FROM managed_resource_entries "
                "WHERE scope_key=? AND asset_id=?",
                (SQLiteResourceRepository.managed_scope_key(scope), row["asset_id"]),
            ).fetchone()
            source, cls = (
                ("legacy", "durable")
                if owner is None
                else (resource_source(owner["module_id"]), owner["cache_class"])
            )
            result.append(
                (row["rowid"], row["asset_id"], scope, row["media_type"], source, cls)
            )
        return result

    after = total = unverified = unavailable = 0
    deferred = False
    while True:
        check_current()
        rows = await executor.run_read(batch)
        if not rows:
            if report is not None and unverified:
                report.update(
                    unverified_legacy_files=unverified,
                    unavailable_legacy_assets=unavailable,
                )
            if deferred:
                raise BlockingIOError("legacy resources still have active readers")
            return total
        for after, asset_id, scope, media, source, cls in rows:
            check_current()
            if store._shared_legacy_scope(scope):
                # Several exact authorizations can still reference these bytes.
                continue
            guard = (
                nullcontext(True)
                if maintenance is None
                else maintenance(asset_id, scope)
            )
            async with guard as idle:
                check_current()
                if not idle:
                    deferred = True
                    continue
                candidates = await asyncio.to_thread(_sources, store, asset_id, scope)
                purpose = {
                    "durable": "registered",
                    "raw": "originals",
                    "output": "render",
                    "derived": "derived",
                }.get(cls, "resources")
                bad = moved = 0
                for old in candidates:
                    check_current()
                    write = partial(_move, store, asset_id, scope, old)
                    try:
                        moved += await drain_on_cancel(
                            store._place(
                                asset_id,
                                scope,
                                (source, purpose, None),
                                media,
                                cls,
                                write,
                            )
                        )
                    except _UnverifiedLegacyFile:
                        bad += 1
                total += moved
                unverified += bad
                if bad and not moved:
                    mapping = await store._mapped(asset_id, scope)
                    if mapping is None or not await asyncio.to_thread(
                        store._plain, mapping[0]
                    ):
                        unavailable += 1
                await drain_on_cancel(
                    asyncio.to_thread(_move_markers, store, asset_id, scope)
                )
        await asyncio.sleep(0.025)
