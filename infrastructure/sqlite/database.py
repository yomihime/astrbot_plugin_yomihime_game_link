"""Standard-library SQLite connection and transaction boundaries."""

from __future__ import annotations

import os
import sqlite3
import stat
import threading
from contextlib import nullcontext, suppress
from pathlib import Path
from typing import Any, Iterable, Sequence

from ...core.ports import RevisionConflict, UniqueConstraintViolation
from .migrations import MigrationRunner

SQLITE_HEADER = b"SQLite format 3\x00"


class SQLiteDatabaseError(RuntimeError):
    """Base error for controlled SQLite infrastructure failures."""


class DatabaseCorruptionError(SQLiteDatabaseError):
    """An existing file is not a valid SQLite database."""


class DatabaseClosedError(SQLiteDatabaseError):
    """An operation was attempted after a connection was closed."""


class SQLiteBusyError(SQLiteDatabaseError):
    """SQLite could not obtain a lock before the configured timeout."""


class StorageEpochChangedError(SQLiteDatabaseError):
    """This source is fenced, replaced, or belongs to a newer storage epoch."""


class _GuardedConnection(sqlite3.Connection):
    """Carries the database's private transaction fence, never crosses SDK."""

    storage_guard = None

    def commit(self):
        # Startup migrations use the synchronous connection directly, while
        # normal repository jobs use UnitOfWork. Both must fence actual COMMIT.
        if self.storage_guard is not None and self.in_transaction:
            self.storage_guard(self)
        return super().commit()


def _translate_sqlite_error(exc: sqlite3.Error) -> SQLiteDatabaseError | None:
    if isinstance(exc, sqlite3.OperationalError) and any(
        marker in str(exc).lower()
        for marker in ("database is locked", "database is busy")
    ):
        return SQLiteBusyError("database lock timeout")
    return None


class SQLiteDatabase:
    """A caller-owned SQLite file with explicit migration and connection setup."""

    def __init__(
        self,
        path: str | Path,
        *,
        migrations_dir: str | Path | None = None,
        timeout: float = 1.0,
        busy_timeout_ms: int | None = None,
        migration_commit_guard=None,
        migration_source=None,
        storage_layout: str = "unspecified",
    ) -> None:
        if not isinstance(path, (str, Path)) or not str(path).strip():
            raise ValueError("database path must be non-empty")
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or timeout < 0
        ):
            raise ValueError("timeout must be non-negative")
        if busy_timeout_ms is None:
            busy_timeout_ms = max(0, int(float(timeout) * 1000))
        if (
            isinstance(busy_timeout_ms, bool)
            or not isinstance(busy_timeout_ms, int)
            or busy_timeout_ms < 0
        ):
            raise ValueError("busy_timeout_ms must be non-negative")
        self.path = Path(path).expanduser()
        self.migrations_dir = (
            Path(migrations_dir).expanduser()
            if migrations_dir is not None
            else Path(__file__).with_name("migrations")
        )
        self.timeout = float(timeout)
        self.busy_timeout_ms = busy_timeout_ms
        self._init_lock = threading.Lock()
        self._sync_initialized = False
        self._executor_lock = threading.Lock()
        self._executor: Any = None
        self._storage_epoch: int | None = None
        self._migration_commit_guard = migration_commit_guard
        self._migration_source = migration_source
        self._storage_layout = storage_layout

    def _validate_existing_file(self) -> None:
        if not self.path.exists():
            return
        if not self.path.is_file():
            raise DatabaseCorruptionError("database path is not a file")
        try:
            with self.path.open("rb") as handle:
                header = handle.read(len(SQLITE_HEADER))
        except OSError as exc:
            raise DatabaseCorruptionError("database file cannot be read") from exc
        if len(header) != len(SQLITE_HEADER) or header != SQLITE_HEADER:
            raise DatabaseCorruptionError("existing database file is not SQLite")

    def _connect(self) -> sqlite3.Connection:
        """Open a connection without doing database-wide maintenance checks."""

        self._validate_existing_file()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(
                str(self.path),
                timeout=self.timeout,
                isolation_level=None,
                check_same_thread=True,
                factory=_GuardedConnection,
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
            connection.execute("PRAGMA schema_version")
            connection.storage_guard = self._assert_storage_epoch
            return connection
        except sqlite3.DatabaseError as exc:
            if connection is not None:
                connection.close()
            translated = _translate_sqlite_error(exc)
            if translated is not None:
                raise translated from None
            raise DatabaseCorruptionError("database file cannot be opened") from exc

    def connect(self) -> sqlite3.Connection:
        """Open one non-shareable synchronous connection.

        This primitive intentionally does not run migrations or integrity
        checks. Production async callers use :class:`SQLiteExecutor`; direct
        synchronous callers must explicitly call ``initialize`` first.
        """

        connection = self._connect()
        try:
            self._assert_storage_epoch(connection)
        except BaseException:
            connection.close()
            raise
        return connection

    def _assert_storage_epoch(self, connection):
        present = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='private_storage_epoch'"
        ).fetchone()
        if present is None:
            if self._storage_epoch is not None:
                raise StorageEpochChangedError("storage epoch unavailable")
            return
        row = connection.execute(
            "SELECT epoch,state FROM private_storage_epoch WHERE singleton=1"
        ).fetchone()
        if row is None or row[1] not in {"active", "activated"}:
            raise StorageEpochChangedError("storage source fenced")
        epoch = int(row[0])
        if self._storage_epoch is None:
            self._storage_epoch = epoch
        if epoch != self._storage_epoch:
            raise StorageEpochChangedError("storage epoch changed")

    @staticmethod
    def _check_integrity(connection: sqlite3.Connection) -> None:
        try:
            integrity = connection.execute("PRAGMA integrity_check").fetchone()
        except sqlite3.DatabaseError as exc:
            raise DatabaseCorruptionError("database integrity check failed") from exc
        if integrity is None or integrity[0] != "ok":
            raise DatabaseCorruptionError("database integrity check failed")

    def _initialize_sync(self) -> int:
        """Validate the schema and migrate without scanning application data."""

        with self._init_lock:
            connection = self._connect()
            readonly_facts = None
            try:
                self._assert_storage_epoch(connection)
                runner = self._migration_runner(connection)
                if connection.execute("PRAGMA page_count").fetchone()[0] == 0:
                    # SQLite needs the pointer map before the first schema
                    # transaction. This pragma writes the new database header.
                    guard = self._migration_commit_guard
                    with guard() if guard is not None else nullcontext():
                        connection.execute("PRAGMA auto_vacuum=INCREMENTAL")
                version = runner.apply(commit_guard=self._migration_commit_guard)
                self._assert_storage_epoch(connection)
            except sqlite3.DatabaseError as exc:
                if getattr(exc, "sqlite_errorcode", 0) & 255 == sqlite3.SQLITE_READONLY:
                    readonly_facts = exc.ygl_readonly_facts = {
                        "db_file": "runtime.sqlite3"
                        if self.path.name == "runtime.sqlite3"
                        else "other",
                        "storage_layout": self._storage_layout,
                        "db_bytes": None,
                        "win_readonly": None,
                        "query_only": None,
                        "win_db_write": None,
                        "win_dir_add_file": None,
                    }
                    with suppress(sqlite3.Error):
                        row = connection.execute("PRAGMA query_only").fetchone()
                        if row is not None:
                            readonly_facts["query_only"] = row[0]
                    raise
                if (
                    "malformed" in str(exc).lower()
                    or "not a database" in str(exc).lower()
                ):
                    raise DatabaseCorruptionError(
                        "database file is malformed"
                    ) from None
                raise
            finally:
                connection.close()
                if readonly_facts is not None:
                    # Observe access after releasing SQLite's own file handle.
                    # Diagnostics must never replace the original SQLite error.
                    with suppress(OSError):
                        info = self.path.lstat()
                        readonly_facts["db_bytes"] = info.st_size
                        if os.name == "nt":
                            readonly_facts["win_readonly"] = bool(
                                info.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
                            )
                    if os.name == "nt":
                        with suppress(Exception):
                            from ..windows.sqlite_access import inspect_write_access

                            readonly_facts.update(inspect_write_access(self.path))
            self._sync_initialized = True
            return version

    def initialize(self) -> int:
        """Synchronously validate and migrate for explicit CLI/test use only."""

        return self._initialize_sync()

    def migrate(self) -> int:
        return self.initialize()

    def _migration_runner(self, connection):
        if self._migration_source is None:
            return MigrationRunner(connection, directory=self.migrations_dir)
        return MigrationRunner(connection, migrations=self._migration_source())

    def schema_version(self) -> int:
        self.initialize()
        connection = self._connect()
        try:
            return self._migration_runner(connection).current_version()
        finally:
            connection.close()

    def unit_of_work(self, *, begin_mode: str = "DEFERRED") -> "SQLiteUnitOfWork":
        # Kept as a synchronous compatibility primitive for direct tests. All
        # production async repositories go through the executor below.
        if not self._sync_initialized:
            self.initialize()
        return SQLiteUnitOfWork(self._connect(), begin_mode=begin_mode)

    @property
    def executor(self) -> Any:
        """Return this database's lazily created, single-thread async executor."""

        with self._executor_lock:
            if self._executor is None:
                from .executor import SQLiteExecutor

                self._executor = SQLiteExecutor(self)
            return self._executor

    async def begin(self) -> "SQLiteUnitOfWork":
        """Legacy direct-UoW adapter retained for explicit tests.

        Production async code must use ``database.executor.run_transaction``
        so the unit of work never leaves its worker thread.
        """

        unit = self.unit_of_work()
        await unit.__aenter__()
        return unit

    def factory(self) -> "SQLiteUnitOfWorkFactory":
        return SQLiteUnitOfWorkFactory(self)


class SQLiteUnitOfWork:
    """One SQLite connection and one explicit transaction scope."""

    def __init__(
        self, connection: sqlite3.Connection, *, begin_mode: str = "DEFERRED"
    ) -> None:
        if not isinstance(connection, sqlite3.Connection):
            raise TypeError("connection must be sqlite3.Connection")
        begin_mode = begin_mode.upper()
        if begin_mode not in {"DEFERRED", "IMMEDIATE", "EXCLUSIVE"}:
            raise ValueError("begin_mode must be DEFERRED, IMMEDIATE, or EXCLUSIVE")
        self._connection = connection
        self.begin_mode = begin_mode
        self._closed = False
        self._entered = False
        self._commit_guards = []

    def add_commit_guard(self, guard) -> None:
        """Register a synchronous authorization lock/check for commit."""
        self._ensure_open()
        if guard not in self._commit_guards:
            self._commit_guards.append(guard)

    @property
    def connection(self) -> sqlite3.Connection:
        self._ensure_open()
        return self._connection

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def in_transaction(self) -> bool:
        return not self._closed and self._connection.in_transaction

    def _ensure_open(self) -> None:
        if self._closed:
            raise DatabaseClosedError("unit of work is closed")

    async def __aenter__(self) -> "SQLiteUnitOfWork":
        self._begin_sync()
        return self

    def _begin_sync(self) -> None:
        self._ensure_open()
        if not self._entered:
            try:
                self._connection.execute(f"BEGIN {self.begin_mode}")
            except sqlite3.Error as exc:
                translated = _translate_sqlite_error(exc)
                if translated is not None:
                    raise translated from None
                raise
            self._entered = True
            self._check_storage()

    def _check_storage(self):
        guard = getattr(self._connection, "storage_guard", None)
        if guard is not None:
            guard(self._connection)

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        try:
            if exc_type is None:
                await self.commit()
            else:
                await self.rollback()
        finally:
            await self.close()

    def execute(self, sql: str, parameters: Iterable[Any] = ()) -> sqlite3.Cursor:
        self._ensure_open()
        # BEGIN pins the checked SQLite snapshot until COMMIT or ROLLBACK.
        if not self._entered or not self._connection.in_transaction:
            self._check_storage()
        try:
            return self._connection.execute(sql, tuple(parameters))
        except sqlite3.IntegrityError as exc:
            if "unique" in str(exc).lower():
                raise UniqueConstraintViolation("sqlite") from None
            raise
        except sqlite3.Error as exc:
            translated = _translate_sqlite_error(exc)
            if translated is not None:
                raise translated from None
            raise

    def executemany(
        self, sql: str, parameters: Iterable[Sequence[Any]]
    ) -> sqlite3.Cursor:
        self._ensure_open()
        if not self._entered or not self._connection.in_transaction:
            self._check_storage()
        try:
            return self._connection.executemany(sql, parameters)
        except sqlite3.IntegrityError as exc:
            if "unique" in str(exc).lower():
                raise UniqueConstraintViolation("sqlite") from None
            raise
        except sqlite3.Error as exc:
            translated = _translate_sqlite_error(exc)
            if translated is not None:
                raise translated from None
            raise

    def compare_and_swap(
        self,
        sql: str,
        parameters: Iterable[Any],
        *,
        resource: str,
        expected_revision: int,
        actual_revision: int | None = None,
    ) -> sqlite3.Cursor:
        cursor = self.execute(sql, parameters)
        if cursor.rowcount != 1:
            actual = expected_revision if actual_revision is None else actual_revision
            raise RevisionConflict(resource, expected_revision, actual)
        return cursor

    cas_update = compare_and_swap

    async def commit(self) -> None:
        self.commit_sync()

    def commit_sync(self) -> None:
        self._ensure_open()
        try:
            from contextlib import ExitStack

            # Invalidation takes these same locks. Successful commit is the
            # linearization point; cancellation after it cannot undo an effect.
            with ExitStack() as stack:
                for guard in self._commit_guards:
                    stack.enter_context(guard())
                if not isinstance(self._connection, _GuardedConnection):
                    self._check_storage()
                self._connection.commit()
        except sqlite3.Error as exc:
            translated = _translate_sqlite_error(exc)
            if translated is not None:
                raise translated from None
            raise

    async def rollback(self) -> None:
        self.rollback_sync()

    def rollback_sync(self) -> None:
        self._ensure_open()
        try:
            self._connection.rollback()
        except sqlite3.Error as exc:
            translated = _translate_sqlite_error(exc)
            if translated is not None:
                raise translated from None
            raise

    async def close(self) -> None:
        self.close_sync()

    def close_sync(self) -> None:
        if self._closed:
            return
        try:
            if self._connection.in_transaction:
                self._connection.rollback()
            self._connection.close()
        finally:
            self._closed = True


class SQLiteUnitOfWorkFactory:
    """Async adapter implementing ``core.ports.UnitOfWorkFactory``."""

    def __init__(
        self,
        database: SQLiteDatabase | str | Path,
        *,
        begin_mode: str = "DEFERRED",
        **kwargs: Any,
    ) -> None:
        self.database = (
            database
            if isinstance(database, SQLiteDatabase)
            else SQLiteDatabase(database, **kwargs)
        )
        if kwargs and isinstance(database, SQLiteDatabase):
            raise TypeError("connection options belong on SQLiteDatabase")
        self.begin_mode = begin_mode.upper()
        if self.begin_mode not in {"DEFERRED", "IMMEDIATE", "EXCLUSIVE"}:
            raise ValueError("begin_mode must be DEFERRED, IMMEDIATE, or EXCLUSIVE")

    async def begin(self) -> SQLiteUnitOfWork:
        """Legacy test adapter; repositories must use SQLiteExecutor."""

        unit = self.database.unit_of_work(begin_mode=self.begin_mode)
        await unit.__aenter__()
        return unit


Database = SQLiteDatabase
UnitOfWork = SQLiteUnitOfWork
UnitOfWorkFactory = SQLiteUnitOfWorkFactory


__all__ = [
    "Database",
    "DatabaseClosedError",
    "DatabaseCorruptionError",
    "SQLiteBusyError",
    "SQLiteDatabase",
    "SQLiteDatabaseError",
    "StorageEpochChangedError",
    "SQLiteUnitOfWork",
    "SQLiteUnitOfWorkFactory",
    "UnitOfWork",
    "UnitOfWorkFactory",
]
