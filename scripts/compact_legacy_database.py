"""Prepare a compact, same-schema database for a stopped instance.

Use the same OS account as the stopped AstrBot instance. The default is a
read-only plan. Supply --output to build a separate candidate from an ordinary
rollback-journal database at schema 0250 (v0.2.12), 0270, 0280, 0290, 0300, or 0310.
Keep its destination outside the launcher's
backup tree. For example:

    python scripts/compact_legacy_database.py --host-stopped --data-root DATA
    python scripts/compact_legacy_database.py --host-stopped --data-root DATA --output PRIVATE/reduced.db

Use absolute paths. PRIVATE must be an owner-private directory, or a new
directory under an existing trusted parent. Source keys and resource files
stay in place. Before manually switching, retain a recoverable copy outside
the launcher's backup tree, keep every writer stopped, and preserve the
original database name and access controls. Verify the matching Core opens the
candidate and the launcher can back it up and restore it. After the first
new write a stale backup must not replace newer state.

For a large, already upgraded database, --enable-incremental DATABASE converts
the selected database in place while the host is stopped. Back it up first.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import stat
import sys
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if not __package__:  # Also support an unpacked release without installing it.
    sys.path.insert(0, str(ROOT.parent))
    __package__ = ROOT.name + ".scripts"

from ..infrastructure.private_storage import instance_identity  # noqa: E402
from ..infrastructure.sqlite.legacy_observations import (  # noqa: E402
    LegacyReferenceError,
    retained_observations,
)
from ..infrastructure.sqlite.migrations import Migration, MigrationRunner  # noqa: E402

OBSERVATIONS = "b04_observations"
MIGRATIONS = ROOT / "infrastructure" / "sqlite" / "migrations"
V012_VERSIONS = tuple(range(0, 251, 10))
SHARED_RECORD_VERSIONS = V012_VERSIONS + (260, 270)
SUPPORTED_HISTORIES = (
    V012_VERSIONS,
    SHARED_RECORD_VERSIONS,
    SHARED_RECORD_VERSIONS + (280,),
    SHARED_RECORD_VERSIONS + (280, 290),
    SHARED_RECORD_VERSIONS + (280, 290, 300),
    SHARED_RECORD_VERSIONS + (280, 290, 300, 310),
    SHARED_RECORD_VERSIONS + (280, 290, 300, 310, 320, 330),
    SHARED_RECORD_VERSIONS + (280, 290, 300, 310, 320, 330, 340),
)


class Refused(ValueError):
    """Safe diagnostic code suitable for CLI output."""


def _present(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _ordinary_path(path):
    if not path.is_absolute() or ".." in path.parts:
        raise Refused("absolute_normalized_path_required")
    for item in (path, *path.parents):
        if _present(item):
            info = item.lstat()
            if (
                stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400
            ):
                raise Refused("linked_path_unsupported")


def _source_file(data_root):
    _ordinary_path(data_root)
    path = data_root / "runtime.sqlite3"
    _ordinary_path(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise Refused("ordinary_database_required")
    if os.name == "nt":
        from ..infrastructure.windows.private_storage import current_user_local_app_data

        # Locate (and exclude) private storage. A read-only plan for a legacy
        # database does not open private keys or need to authorize a key write.
        instances = current_user_local_app_data() / "yomihime-game-link" / "instances"
        if data_root.is_relative_to(instances):
            raise Refused("private_layout_unsupported")
        instance = instances / instance_identity(data_root)
        _ordinary_path(instance)
        if _present(instance):
            children = list(instance.iterdir())
            # Older Hosts may leave an empty default storage directory.
            # A selector, operation or populated alternate store requires its owner.
            if children == [instance / "storage"]:
                _ordinary_path(children[0])
                children = list(children[0].iterdir())
            if children:
                raise Refused("private_or_ambiguous_layout")
    _check_offline_file(path)
    return path


def _check_offline_file(path):
    if any(
        _present(Path(str(path) + suffix)) for suffix in ("-wal", "-shm", "-journal")
    ):
        raise Refused("journal_or_wal_present")
    with path.open("rb") as stream:
        header = stream.read(20)
    if header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
        raise Refused("offline_rollback_database_required")


def _schema(connection):
    return tuple(
        connection.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_schema "
            "WHERE name NOT LIKE 'sqlite!_%' ESCAPE '!' ORDER BY type,name"
        )
    )


def _known_schema(source):
    recorded = tuple(
        source.execute(
            "SELECT version,name,checksum FROM schema_migrations ORDER BY version"
        )
    )
    versions = tuple(row[0] for row in recorded)
    if versions not in SUPPORTED_HISTORIES:
        raise Refused("unsupported_migration_history")
    migrations = []
    for version in versions:
        matches = list(MIGRATIONS.glob(f"{version:04d}_*.sql"))
        if len(matches) != 1:
            raise Refused("legacy_migration_files_unavailable")
        migrations.append(Migration.from_path(matches[0], root=MIGRATIONS))
    if recorded != tuple((m.version, m.name, m.checksum) for m in migrations):
        raise Refused("unsupported_migration_history")
    with closing(sqlite3.connect(":memory:")) as reference:
        MigrationRunner(reference, migrations=migrations).apply()
        expected = _schema(reference)
    if _schema(source) != expected:
        raise Refused("unknown_schema_object")
    if (
        source.execute("PRAGMA application_id").fetchone()[0]
        or source.execute("PRAGMA user_version").fetchone()[0]
    ):
        raise Refused("unknown_database_version")
    epoch = source.execute(
        "SELECT epoch,state,operation_id,source_identity,target_identity,inventory_digest FROM private_storage_epoch WHERE singleton=1"
    ).fetchone()
    if (
        epoch != (1, "active", None, None, None, None)
        or source.execute(
            "SELECT 1 FROM managed_master_key_operations WHERE purpose='storage_migration' AND state!='abandoned' LIMIT 1"
        ).fetchone()
    ):
        raise Refused("private_storage_transition")
    return expected


def _retained(source, *, upgraded=False):
    try:
        return retained_observations(source, upgraded=upgraded)
    except LegacyReferenceError as exc:
        raise Refused(str(exc)) from None


@contextmanager
def _destination(directory):
    _ordinary_path(directory)
    if os.name == "nt":
        from ..infrastructure.windows.managed_key_io import _pin
        from ..infrastructure.windows.private_storage import create_private_directory

        if not _present(directory):
            create_private_directory(directory.parent, directory.name)
        with _pin(directory, directory):
            yield
    else:
        if not _present(directory):
            directory.mkdir(mode=0o700)
        info = directory.stat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
        ):
            raise Refused("private_output_directory_required")
        yield


def _quoted(name):
    return '"' + name.replace('"', '""') + '"'


def _copy(source, path, target, schema, keep):
    with closing(sqlite3.connect(target.as_uri() + "?mode=rw", uri=True)) as dest:
        # Configure the empty candidate before creating its first table, so
        # future GC can release pages without another full rebuild.
        dest.execute("PRAGMA main.auto_vacuum=INCREMENTAL")
        dest.execute("PRAGMA temp_store=MEMORY")
        dest.execute("PRAGMA trusted_schema=OFF")
        dest.execute("ATTACH DATABASE ? AS original", (path.as_uri() + "?mode=ro",))
        dest.execute("BEGIN")
        tables = {name: sql for kind, name, _, sql in schema if kind == "table"}
        for kind, _, _, sql in schema:
            if kind == "table":
                dest.execute(sql)
        # Build indexes while streaming rows. Creating large indexes at the end
        # would need sort buffers proportional to entire business tables.
        for kind, _, _, sql in schema:
            if kind == "index":
                dest.execute(sql)
        dest.execute("CREATE TEMP TABLE retained(id TEXT PRIMARY KEY)")
        dest.executemany("INSERT INTO retained VALUES (?)", ((key,) for key in keep))
        for name, definition in tables.items():
            table = _quoted(name)
            info = list(source.execute(f"PRAGMA table_info({table})"))
            columns = [_quoted(row[1]) for row in info]
            if definition.rstrip().upper().endswith("WITHOUT ROWID"):
                keys = [_quoted(row[1]) for row in info if row[5]]
            else:
                keys = ["rowid"]
                columns.insert(0, "rowid")
            if name == OBSERVATIONS:
                rows = f"retained CROSS JOIN original.{table} s ON s.observation_id=retained.id"
            else:
                rows = f"original.{table} s"
            values = ",".join("s." + column for column in columns)
            dest.execute(
                f"INSERT INTO main.{table}({','.join(columns)}) SELECT {values} FROM {rows}"
            )
            equal = " AND ".join(
                f"s.{c} IS t.{c} COLLATE BINARY AND typeof(s.{c})=typeof(t.{c})"
                for c in columns
            )
            key_match = " AND ".join(f"t.{key}=s.{key}" for key in keys)
            if dest.execute(
                f"SELECT 1 FROM {rows} LEFT JOIN main.{table} t ON {key_match} "
                f"WHERE t.{keys[0]} IS NULL OR NOT ({equal}) LIMIT 1"
            ).fetchone():
                raise Refused("copied_data_mismatch")
        for kind, _, _, sql in schema:
            if kind not in {"table", "index"}:
                dest.execute(sql)
        if dest.execute("PRAGMA main.foreign_key_check").fetchone() is not None:
            raise Refused("candidate_foreign_key_failure")
        if dest.execute("PRAGMA main.integrity_check").fetchall() != [("ok",)]:
            raise Refused("candidate_integrity_failure")
        dest.commit()


def run(data_root, output=None):
    path = _source_file(Path(data_root))
    before = path.stat()
    with closing(
        sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
    ) as source:
        source.execute("PRAGMA trusted_schema=OFF")
        source.execute("PRAGMA query_only=ON")
        source.execute("BEGIN")
        schema = _known_schema(source)
        version = source.execute(
            "SELECT max(version) FROM schema_migrations"
        ).fetchone()[0]
        keep = _retained(source, upgraded=version >= 260)
        count = source.execute("SELECT count(*) FROM b04_observations").fetchone()[0]
        summary = {
            "schema_version": version,
            "source_bytes": path.stat().st_size,
            "observations": count,
            "retained": len(keep),
        }
        if output is None:
            return summary
        output = Path(output)
        _ordinary_path(output)
        if output.is_relative_to(path.parent) or _present(output):
            raise Refused("new_candidate_outside_data_root_required")
        # The plan reads metadata and live IDs. A candidate additionally
        # checks the complete source in place, including pages being retired.
        if source.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise Refused("source_integrity_failure")
        if source.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise Refused("source_foreign_key_failure")
        with _destination(output.parent):
            fd, raw = tempfile.mkstemp(dir=output.parent, prefix="c-", suffix=".db")
            os.close(fd)
            temporary = Path(raw)
            try:
                _copy(source, path, temporary, schema, keep)
                _check_offline_file(path)
                after = path.stat()
                if not os.path.samestat(before, after) or (
                    before.st_mtime_ns,
                    before.st_size,
                    before.st_ctime_ns,
                ) != (after.st_mtime_ns, after.st_size, after.st_ctime_ns):
                    raise Refused("source_changed_during_copy")
                if os.name == "nt":
                    os.rename(temporary, output)  # Windows fails if output exists.
                else:
                    os.link(temporary, output)  # Publish without overwriting.
                summary["candidate_bytes"] = output.stat().st_size
            finally:
                temporary.unlink(missing_ok=True)
    return summary


def enable_incremental(path):
    """One offline rebuild for old files without SQLite's pointer map."""
    path = Path(path)
    _ordinary_path(path)
    if (
        path.name != "runtime.sqlite3"
        or not path.is_file()
        or path.stat().st_nlink != 1
    ):
        raise Refused("runtime_database_required")
    with closing(
        sqlite3.connect(
            path.as_uri() + "?mode=rw", uri=True, isolation_level=None, timeout=0
        )
    ) as db:
        db.execute("PRAGMA locking_mode=EXCLUSIVE")
        db.execute("BEGIN EXCLUSIVE")
        epoch = db.execute(
            "SELECT state FROM private_storage_epoch WHERE singleton=1"
        ).fetchone()
        if epoch not in (("active",), ("activated",)):
            raise Refused("storage_transition")
        mode = db.execute("PRAGMA auto_vacuum").fetchone()[0]
        if mode:
            return {"auto_vacuum": mode, "rebuilt": False}
        # The online budget backfill resumes by rowid; a rebuild may renumber rows.
        if db.execute(
            "SELECT scan_through FROM cache_budget_state WHERE singleton=1"
        ).fetchone() != (None,):
            raise Refused("cache_backfill_pending")
        db.commit()
        before = path.stat().st_size
        db.execute("PRAGMA auto_vacuum=INCREMENTAL")
        db.execute("VACUUM")
        if db.execute("PRAGMA auto_vacuum").fetchone() != (2,):
            raise Refused("incremental_mode_unavailable")
    # Closing the last WAL connection can checkpoint and truncate the main file.
    return {
        "auto_vacuum": 2,
        "rebuilt": True,
        "before_bytes": before,
        "after_bytes": path.stat().st_size,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument(
        "--data-root",
        type=Path,
        help="absolute legacy plugin data directory",
    )
    target.add_argument(
        "--enable-incremental",
        type=Path,
        metavar="DATABASE",
        help="convert the stopped instance's active runtime.sqlite3 in place",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="write a new candidate outside the data root in an owner-private directory",
    )
    parser.add_argument(
        "--host-stopped",
        action="store_true",
        help="confirm the instance and other writers are stopped",
    )
    args = parser.parse_args(argv)
    if not args.host_stopped:
        parser.error(
            "--host-stopped is required; keep writers stopped through verification and manual cutover"
        )
    if args.enable_incremental and args.output:
        parser.error("--output only applies to --data-root")
    try:
        result = (
            enable_incremental(args.enable_incremental)
            if args.enable_incremental
            else run(args.data_root, args.output)
        )
        print(json.dumps({"status": "ok", **result}))
    except Refused as exc:
        print(json.dumps({"status": "blocked", "code": str(exc)}))
        return 2
    except (OSError, sqlite3.Error, RuntimeError, ValueError):
        print(
            json.dumps({"status": "blocked", "code": "storage_or_validation_failure"})
        )
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
