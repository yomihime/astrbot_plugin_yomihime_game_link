"""Physical space recovery for the periodic cache maintenance worker."""

import shutil
import sqlite3
from contextlib import closing
from time import monotonic

_MIN_FREE_BYTES = 64 * 1024 * 1024
_MAX_REBUILD_BYTES = 128 * 1024 * 1024
_DISK_RESERVE = 32 * 1024 * 1024
_SLICE_BYTES = 4 * 1024 * 1024
_SLICE_SECONDS = 0.15


def reclaimable_pages(unit, *, continuing=False):
    """Inspect SQLite's page counters without scanning tables or free pages."""
    size = unit.execute("PRAGMA page_size").fetchone()[0]
    pages = unit.execute("PRAGMA page_count").fetchone()[0]
    free = unit.execute("PRAGMA freelist_count").fetchone()[0]
    if free == 0:
        return None
    mode = unit.execute("PRAGMA auto_vacuum").fetchone()[0]
    if mode == 1:  # FULL already truncates its freelist at each commit.
        return None
    if not (continuing and mode == 2) and (
        free * size < _MIN_FREE_BYTES or free * 4 < pages
    ):
        return None
    # Migration 0280 uses rowids across batches. VACUUM may renumber them.
    if (
        unit.execute(
            "SELECT scan_through FROM cache_budget_state WHERE singleton=1"
        ).fetchone()[0]
        is not None
    ):
        return None
    if mode == 0 and (pages - free) * size > _MAX_REBUILD_BYTES:
        action = "offline_required"
    else:
        action = "incremental" if mode == 2 else "rebuild"
    return action, size, pages, free


def compact(unit, path, cancelled, gate, *, continuing=False):
    # The worker entered BEGIN EXCLUSIVE in exclusive locking mode. SQLite
    # keeps that lock across COMMIT until close, so the checked epoch/owner
    # and page counters remain current even though VACUUM needs autocommit.
    stats = reclaimable_pages(unit, continuing=continuing)
    if stats is None or cancelled():
        return "idle", 0
    action, size, pages, free = stats
    if action == "offline_required":
        return "offline_required", 0
    # A rebuild needs a compact copy and its journal. An incremental pass
    # journals only its affected pages. SQLite still handles SQLITE_FULL.
    incremental = action == "incremental"
    work_bytes = (
        min(free * size, _SLICE_BYTES) if incremental else (pages - free) * size
    )
    needed = 2 * work_bytes + _DISK_RESERVE
    if shutil.disk_usage(path.parent).free < needed:
        return "low_space", 0
    connection = unit.connection
    before = path.stat().st_size
    rejected = None
    next_check = 0.0

    def interrupt():
        nonlocal next_check, rejected
        if cancelled():
            return True
        if gate is not None and (not gate.accepting or monotonic() >= next_check):
            try:
                gate.check()
            except Exception as exc:
                # sqlite3 would otherwise hide the rejection behind SQLITE_INTERRUPT.
                rejected = exc
                return True
            next_check = monotonic() + 0.1
        return False

    connection.set_progress_handler(interrupt, 1000)
    try:
        if not incremental:
            unit.commit_sync()  # VACUUM requires autocommit.
        if cancelled():
            return "idle", 0
        if gate is not None:
            gate.check()
        if not incremental:
            connection.execute("PRAGMA auto_vacuum=INCREMENTAL")
            connection.execute("VACUUM")
        else:
            limit = max(1, work_bytes // size)
            deadline = monotonic() + _SLICE_SECONDS
            # Each result is a native page move. Finalize the cursor to
            # retain completed moves when the cooperative time slice ends.
            with closing(
                connection.execute(f"PRAGMA incremental_vacuum({limit})")
            ) as cursor:
                for _ in cursor:
                    if cancelled() or monotonic() >= deadline:
                        break
            if cancelled():
                unit.rollback_sync()
                return "idle", 0
            if gate is not None:
                gate.check()
            remaining = connection.execute("PRAGMA freelist_count").fetchone()[0]
            connection.execute(
                "UPDATE nightly_gc_state SET continuing_reclaim=? WHERE singleton=1",
                (int(remaining > 0),),
            )
            unit.commit_sync()
    except sqlite3.Error:
        if rejected is not None:
            raise rejected from None
        raise
    finally:
        connection.set_progress_handler(None, 0)
    remaining = connection.execute("PRAGMA freelist_count").fetchone()[0]
    page_delta = pages - connection.execute("PRAGMA page_count").fetchone()[0]
    # The last WAL connection may checkpoint the main file only at close.
    # Bound the reported shrink by both our page changes and observed bytes.
    unit.close_sync()
    recovered = max(0, min(page_delta * size, before - path.stat().st_size))
    return ("partial" if remaining and incremental else "compacted"), recovered
