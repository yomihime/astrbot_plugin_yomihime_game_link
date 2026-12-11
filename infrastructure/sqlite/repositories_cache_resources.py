"""SQLite repositories for scope-bound cache and resource metadata."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import OrderedDict
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from time import time_ns
from typing import Any
from uuid import uuid4

from ...core.contracts.services import CacheAccessRequest, validate_cache_access_request
from ...core.contracts.storage import OwnerScope_validate, freeze_json
from ...core.contracts.validation_boundary import validate_contract
from ...core.ports import (
    AuthorizationWindowExpired,
    RevisionConflict,
    UniqueConstraintViolation,
)
from ...yomihime_game_link_sdk.errors import CacheUnavailable
from ...yomihime_game_link_sdk.storage import (
    CacheEntry,
    CacheLookup,
    CacheLookupStatus,
    OwnerScope,
    OwnershipKind,
    ResourceMetadata,
)
from ..sync_diagnostics import measure_stage
from .database import SQLiteDatabase, SQLiteUnitOfWork, SQLiteUnitOfWorkFactory


def _database(
    value: SQLiteDatabase | SQLiteUnitOfWorkFactory | str | Path,
) -> SQLiteDatabase:
    if isinstance(value, SQLiteDatabase):
        return value
    if isinstance(value, SQLiteUnitOfWorkFactory):
        return value.database
    if isinstance(value, (str, Path)):
        return SQLiteDatabase(value)
    raise TypeError("database must be a SQLiteDatabase, factory, or path")


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(UTC).isoformat()


def _datetime(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value).astimezone(UTC)


def _plain(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_plain(item) for item in value]
    return value


def _json(value: object) -> str:
    try:
        return json.dumps(
            _plain(freeze_json(value)),
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError):
        raise ValueError("value is not valid JSON") from None


def _load_json(value: object) -> Mapping[str, Any]:
    if not isinstance(value, str):
        raise ValueError("stored cache payload is invalid")
    try:
        result = freeze_json(json.loads(value))
    except (TypeError, ValueError, json.JSONDecodeError):
        raise ValueError("stored cache payload is invalid") from None
    if not isinstance(result, Mapping):
        raise ValueError("stored cache payload must be an object")
    return result


def _scope_parts(scope: OwnerScope) -> tuple[str, str | None, str | None, int | None]:
    validate_contract(scope)
    scope = OwnerScope_validate(scope)
    if scope.kind is OwnershipKind.PUBLIC:
        return "public", None, None, None
    if scope.kind is OwnershipKind.USER:
        return "user", scope.user_id, None, None
    assert scope.grant is not None
    return "authorized", scope.user_id, scope.grant.grant_id, scope.grant.revision


def _scope_from_row(row: sqlite3.Row) -> OwnerScope:
    """Rebuild the scope from the actual 0040 ``assets`` columns."""
    try:
        kind = row["scope_kind"]
        user_id = row["user_id"]
        grant_id = row["grant_id"]
        grant_revision = row["grant_revision"]
        if kind == "public":
            if (
                user_id is not None
                or grant_id is not None
                or grant_revision is not None
            ):
                raise ValueError("public resource row carries owner data")
            return OwnerScope.public()
        if kind == "user":
            if user_id is None or grant_id is not None or grant_revision is not None:
                raise ValueError("user resource row carries invalid grant data")
            return OwnerScope.user(user_id)
        if kind == "authorized":
            from ...yomihime_game_link_sdk.storage import GrantReference

            if user_id is None or grant_id is None or grant_revision is None:
                raise ValueError("authorized resource row is incomplete")
            return OwnerScope.authorized(
                user_id,
                validate_contract(GrantReference(grant_id, int(grant_revision))),
            )
    except (IndexError, KeyError, TypeError, ValueError):
        raise ValueError("stored owner scope is invalid") from None
    raise ValueError("stored owner scope is invalid")


def _validate_source_version(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("source version must be a non-negative integer")
    return value


def _authorization_deadline(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValueError("authorization deadline must be timezone-aware")
    return value.astimezone(UTC)


def _check_authorization_deadline(value: datetime | None) -> None:
    if value is not None and datetime.now(UTC) >= value:
        raise AuthorizationWindowExpired("grant authorization window has expired")


def _next_cache_revision(previous: int) -> int:
    # SQLite signed INTEGER revisions cannot wrap without admitting stale CAS.
    if previous >= (1 << 63) - 1:
        raise OverflowError("cache revision exhausted")
    return previous + 1


class SQLiteCacheRepository:
    """A real SQLite implementation of the frozen ``CacheRepository`` port."""

    max_bytes = 64 * 1024 * 1024
    max_items = 32768
    max_entry_bytes = 4 * 1024 * 1024
    _batch_bytes = 4 * 1024 * 1024

    def __init__(self, database: SQLiteDatabase | SQLiteUnitOfWorkFactory | str | Path):
        self.database = _database(database)
        self._recent_hits = OrderedDict()

    def _remember_hit(self, request, lookup):
        # Reads stay read-only. Only public eviction order is estimated, with
        # references to at most 512 recently hit keys and no cached payloads.
        if (
            request.visibility.value == "public"
            and lookup.status is CacheLookupStatus.HIT
        ):
            self._recent_hits[request.key] = time_ns() // 1_000_000
            self._recent_hits.move_to_end(request.key)
            if len(self._recent_hits) > 512:
                self._recent_hits.popitem(last=False)
        return lookup

    @staticmethod
    def _request(request: CacheAccessRequest) -> CacheAccessRequest:
        return validate_cache_access_request(request)

    @staticmethod
    def _entry(row: sqlite3.Row) -> CacheEntry:
        return validate_contract(
            CacheEntry(
                row["cache_key"],
                _load_json(row["payload_json"]),
                _datetime(row["expires_at"]),
                int(row["revision"]),
            )
        )

    @staticmethod
    def _lookup_params(request: CacheAccessRequest) -> tuple[Any, ...]:
        kind, user_id, grant_id, grant_revision = _scope_parts(request.scope)
        return request.key, request.visibility.value, user_id, grant_id, grant_revision

    async def get(
        self,
        request: CacheAccessRequest,
        *,
        minimum_source_version: int | None = None,
    ) -> CacheLookup:
        request = self._request(request)
        if minimum_source_version is not None:
            minimum_source_version = _validate_source_version(minimum_source_version)

        result = await self.database.executor.run_read(
            lambda unit: self._read_one(unit, request), measure_cache=True
        )
        with measure_stage("cache_decode"):
            return self._remember_hit(
                request, self._decode_lookup(result, minimum_source_version)
            )

    async def get_many(self, requests):
        if type(requests) is not tuple or not 1 <= len(requests) <= 12:
            raise ValueError("invalid cache batch size")
        requests = tuple(self._request(request) for request in requests)
        if any(
            request.scope != requests[0].scope
            or request.visibility is not requests[0].visibility
            for request in requests
        ):
            raise ValueError("cache batch must use one scope")
        # One guarded SQLite job, using the same exact partition predicates and
        # prior-grant rejection semantics as a single read.
        rows = await self.database.executor.run_read(
            lambda unit: tuple(self._read_one(unit, request) for request in requests),
            measure_cache=True,
        )
        with measure_stage("cache_decode"):
            return tuple(
                self._remember_hit(request, self._decode_lookup(row, None))
                for request, row in zip(requests, rows, strict=True)
            )

    def _read_one(self, unit, request):
        row = unit.connection.execute(
            "SELECT * FROM cache_entries WHERE cache_key=? AND visibility=? "
            "AND user_id IS ? AND grant_id IS ? AND grant_revision IS ?",
            self._lookup_params(request),
        ).fetchone()
        grant_mismatch = False
        if row is None and request.visibility.value == "authorized":
            grant = request.scope.grant
            assert grant is not None
            prior = unit.connection.execute(
                "SELECT 1 FROM cache_entries WHERE cache_key=? AND visibility='authorized' "
                "AND user_id=? AND grant_id=? LIMIT 1",
                (request.key, request.scope.user_id, grant.grant_id),
            ).fetchone()
            grant_mismatch = prior is not None
        detached = None
        if row is not None:
            detached = (
                bool(row["invalidated"]),
                row["expires_at"],
                int(row["source_version"]),
                row["cache_key"],
                row["payload_json"],
                int(row["revision"]),
            )
        return grant_mismatch, detached

    @staticmethod
    def _decode_lookup(result, minimum_source_version):
        grant_mismatch, row = result
        if grant_mismatch:
            return validate_contract(CacheLookup(CacheLookupStatus.REJECTED))
        if row is None or row[0]:
            return validate_contract(CacheLookup(CacheLookupStatus.MISS))
        expires_at = _datetime(row[1])
        if expires_at is None or expires_at <= datetime.now(UTC):
            return validate_contract(CacheLookup(CacheLookupStatus.EXPIRED))
        if minimum_source_version is not None and row[2] < minimum_source_version:
            return validate_contract(CacheLookup(CacheLookupStatus.REJECTED))
        entry = validate_contract(
            CacheEntry(row[3], _load_json(row[4]), expires_at, row[5])
        )
        return validate_contract(CacheLookup(CacheLookupStatus.HIT, entry))

    async def put(
        self,
        request: CacheAccessRequest,
        entry: CacheEntry,
        *,
        expected_revision: int | None = None,
        source_version: int = 0,
        authorization_deadline: datetime | None = None,
    ) -> CacheEntry:
        validate_contract(entry)
        request = self._request(request)
        if not isinstance(entry, CacheEntry):
            raise TypeError("entry must be a CacheEntry")
        if entry.key != request.key:
            raise ValueError("cache entry key does not match request")
        if expected_revision is not None and (
            isinstance(expected_revision, bool)
            or not isinstance(expected_revision, int)
            or expected_revision < 0
        ):
            raise ValueError("expected revision must be non-negative")
        source_version = _validate_source_version(source_version)
        authorization_deadline = _authorization_deadline(authorization_deadline)
        params = self._lookup_params(request)
        payload_json = _json(entry.payload)
        payload_bytes = len(payload_json.encode("utf-8"))
        expires_at = _iso(entry.expires_at)

        def _write(unit: SQLiteUnitOfWork) -> int:
            _check_authorization_deadline(authorization_deadline)
            row = unit.connection.execute(
                "SELECT revision,accounted_bytes FROM cache_entries WHERE cache_key=? "
                "AND visibility=? AND user_id IS ? AND grant_id IS ? AND grant_revision IS ?",
                params,
            ).fetchone()
            current = None if row is None else int(row["revision"])
            if current != expected_revision:
                raise RevisionConflict("cache", expected_revision or 0, current or 0)
            old_size = (row["accounted_bytes"] or 0) if row is not None else 0
            size_delta = payload_bytes - old_size
            count_delta = int(row is None or row["accounted_bytes"] is None)
            usage = unit.execute(
                "SELECT total_bytes,entry_count FROM cache_budget_state WHERE singleton=1"
            ).fetchone()
            if (
                payload_bytes > self.max_entry_bytes
                or size_delta > 0
                and usage[0] + size_delta > self.max_bytes
                or count_delta
                and usage[1] + count_delta > self.max_items
            ):
                raise CacheUnavailable()
            if expected_revision is None:
                floor = unit.execute(
                    "SELECT retired_revision FROM cache_revision_floor WHERE singleton=1"
                ).fetchone()[0]
                revision = _next_cache_revision(floor)
                try:
                    unit.execute(
                        "INSERT INTO cache_entries(cache_key,visibility,user_id,grant_id,grant_revision,"
                        "payload_json,expires_at,source_version,revision,accounted_bytes,invalidated) VALUES (?,?,?,?,?,?,?,?,?,?,0)",
                        (
                            *params,
                            payload_json,
                            expires_at,
                            source_version,
                            revision,
                            payload_bytes,
                        ),
                    )
                except sqlite3.IntegrityError:
                    raise UniqueConstraintViolation("cache") from None
            else:
                revision = _next_cache_revision(expected_revision)
                unit.execute(
                    "UPDATE cache_entries SET payload_json=?, expires_at=?, source_version=?, "
                    "revision=?, accounted_bytes=?, invalidated=0 WHERE cache_key=? AND visibility=? AND user_id IS ? "
                    "AND grant_id IS ? AND grant_revision IS ? AND revision=?",
                    (
                        payload_json,
                        expires_at,
                        source_version,
                        revision,
                        payload_bytes,
                        *params,
                        expected_revision,
                    ),
                )
            _check_authorization_deadline(authorization_deadline)
            return revision

        revision = await self.database.executor.run_transaction(
            _write, begin_mode="IMMEDIATE"
        )
        return validate_contract(
            CacheEntry(entry.key, entry.payload, entry.expires_at, revision)
        )

    async def invalidate(
        self,
        request: CacheAccessRequest,
        *,
        authorization_deadline: datetime | None = None,
    ) -> None:
        request = self._request(request)
        authorization_deadline = _authorization_deadline(authorization_deadline)
        params = self._lookup_params(request)

        def _write(unit: SQLiteUnitOfWork) -> None:
            _check_authorization_deadline(authorization_deadline)
            unit.execute(
                "UPDATE cache_entries SET invalidated=1, revision=MIN(revision+1,9223372036854775807) "
                "WHERE cache_key=? AND visibility=? AND user_id IS ? AND grant_id IS ? AND grant_revision IS ?",
                params,
            )
            _check_authorization_deadline(authorization_deadline)

        await self.database.executor.run_transaction(_write, begin_mode="IMMEDIATE")

    async def prune_expired(self) -> int:
        """Retire up to 128 expired cache rows using the expiry index."""
        cutoff = datetime.now(UTC).isoformat()

        def has_expired(unit: SQLiteUnitOfWork) -> bool:
            return (
                unit.execute(
                    "SELECT 1 FROM cache_entries WHERE expires_at<=? LIMIT 1", (cutoff,)
                ).fetchone()
                is not None
            )

        if not await self.database.executor.run_read(has_expired):
            return 0

        return await self.database.executor.run_transaction(
            lambda unit: self._prune_expired_batch(unit, cutoff), begin_mode="IMMEDIATE"
        )

    def _prune_expired_batch(self, unit, cutoff):
        # Check under the write lock: a put may have renewed a row since the
        # read. Both pressure relief and nightly expiry use the same CAS floor.
        victims = []
        size = 0
        for rowid, charge in unit.execute(
            "SELECT rowid,coalesce(accounted_bytes,length(CAST(payload_json AS BLOB))) "
            "FROM cache_entries WHERE expires_at<=? ORDER BY expires_at LIMIT 128",
            (cutoff,),
        ):
            if victims and size + charge > self._batch_bytes:
                break
            size += charge
            victims.append((rowid,))
        unit.executemany("DELETE FROM cache_entries WHERE rowid=?", victims)
        return len(victims)

    def _budget_work(self, unit):
        size, count, through, trimming = unit.execute(
            "SELECT total_bytes,entry_count,scan_through,trimming FROM cache_budget_state WHERE singleton=1"
        ).fetchone()
        if through is not None:
            return True
        threshold = 80 if trimming else 90
        if (
            size * 100 > self.max_bytes * threshold
            or count * 100 > self.max_items * threshold
        ):
            return (
                unit.execute("SELECT 1 FROM cache_public_access LIMIT 1").fetchone()
                is not None
                or unit.execute(
                    "SELECT 1 FROM cache_entries WHERE expires_at<=? LIMIT 1",
                    (_iso(datetime.now(UTC)),),
                ).fetchone()
                is not None
            )
        return bool(trimming)

    def _account_legacy_batch(self, unit, after, through):
        lower_bound = "" if after is None else "AND rowid>?"
        args = (through,) if after is None else (through, after)
        rows = unit.execute(
            "SELECT rowid,accounted_bytes,CASE WHEN accounted_bytes IS NULL THEN length(CAST(payload_json AS BLOB)) END "
            f"FROM cache_entries WHERE rowid<=? {lower_bound} ORDER BY rowid LIMIT 128",
            args,
        )
        used = 0
        last = after
        visited = 0
        for rowid, accounted, charge in rows:
            if accounted is None:
                if visited and used + charge > self._batch_bytes:
                    break
                used += charge
                unit.execute(
                    "UPDATE cache_entries SET accounted_bytes=? WHERE rowid=?",
                    (charge, rowid),
                )
            last = rowid
            visited += 1
        else:
            if visited < 128 or last == through:
                through = None
        unit.execute(
            "UPDATE cache_budget_state SET scan_after=?,scan_through=? WHERE singleton=1",
            (last, through),
        )

    def _trim_public_batch(self, unit, size, count, hits):
        removed_bytes = 0
        # A hit can only move a key later in the LRU order. At most len(hits)
        # indexed candidates can move, so this prefix contains the coldest 128.
        keys = unit.execute(
            "SELECT cache_key,used_at FROM cache_public_access ORDER BY used_at,cache_key LIMIT ?",
            (128 + len(hits),),
        ).fetchall()
        if hits:
            keys.sort(
                key=lambda row: (
                    max(row[1], hits.get(row[0], 0)),
                    row[0] in hits,
                    row[0],
                )
            )
        for key, _ in keys[:128]:
            if size * 100 <= self.max_bytes * 80 and count * 100 <= self.max_items * 80:
                break
            row = unit.execute(
                "SELECT rowid,accounted_bytes FROM cache_entries WHERE cache_key=? AND visibility='public' "
                "AND user_id IS NULL AND grant_id IS NULL AND grant_revision IS NULL AND accounted_bytes IS NOT NULL LIMIT 1",
                (key,),
            ).fetchone()
            if row is None:
                unit.execute(
                    "DELETE FROM cache_public_access WHERE cache_key=?", (key,)
                )
                continue
            if removed_bytes and removed_bytes + row[1] > self._batch_bytes:
                break
            unit.execute("DELETE FROM cache_entries WHERE rowid=?", (row[0],))
            removed_bytes += row[1]
            size -= row[1]
            count -= 1

        trimming = int(
            size * 100 > self.max_bytes * 80 or count * 100 > self.max_items * 80
        )
        unit.execute(
            "UPDATE cache_budget_state SET trimming=? WHERE singleton=1", (trimming,)
        )

    async def maintain_budget(self) -> bool:
        """Account legacy rows and relieve pressure in independent short batches."""
        if not await self.database.executor.run_read(self._budget_work):
            return False
        # The worker gets a bounded snapshot. Reads never write LRU timestamps.
        hits = dict(self._recent_hits)

        def maintain(unit):
            size, count, after, through, trimming = unit.execute(
                "SELECT total_bytes,entry_count,scan_after,scan_through,trimming FROM cache_budget_state WHERE singleton=1"
            ).fetchone()
            threshold = 80 if trimming else 90
            pressure = (
                size * 100 > self.max_bytes * threshold
                or count * 100 > self.max_items * threshold
            )
            if pressure and self._prune_expired_batch(unit, _iso(datetime.now(UTC))):
                unit.execute(
                    "UPDATE cache_budget_state SET trimming=1 WHERE singleton=1"
                )
                return self._budget_work(unit)
            if (
                pressure
                and unit.execute("SELECT 1 FROM cache_public_access LIMIT 1").fetchone()
            ):
                self._trim_public_batch(unit, size, count, hits)
            elif through is not None:
                self._account_legacy_batch(unit, after, through)
            elif trimming:
                unit.execute(
                    "UPDATE cache_budget_state SET trimming=0 WHERE singleton=1"
                )
            return self._budget_work(unit)

        return await self.database.executor.run_transaction(
            maintain, begin_mode="IMMEDIATE"
        )

    async def current_revision(self, request: CacheAccessRequest) -> int | None:
        request = self._request(request)

        def _read(unit: SQLiteUnitOfWork) -> int | None:
            row = unit.connection.execute(
                "SELECT revision FROM cache_entries WHERE cache_key=? AND visibility=? "
                "AND user_id IS ? AND grant_id IS ? AND grant_revision IS ?",
                self._lookup_params(request),
            ).fetchone()
            return None if row is None else int(row["revision"])

        return await self.database.executor.run_read(_read)


_MEDIA_TYPE = re.compile(r"^[a-z][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*$")


def _validate_metadata(metadata: ResourceMetadata) -> ResourceMetadata:
    validate_contract(metadata)
    if not isinstance(metadata, ResourceMetadata):
        raise TypeError("metadata must be ResourceMetadata")
    metadata = validate_contract(
        ResourceMetadata(
            metadata.asset_id,
            metadata.media_type,
            metadata.scope,
            metadata.size_bytes,
            metadata.expires_at,
            metadata.temporary,
            metadata.revision,
        )
    )
    if not _MEDIA_TYPE.fullmatch(metadata.media_type.lower()):
        raise ValueError("unsupported media type")
    if metadata.asset_id in {".", ".."} or ".." in metadata.asset_id:
        raise ValueError("asset id cannot contain traversal")
    return metadata


class SQLiteResourceRepository:
    """SQLite index for resources; bytes are supplied by a SafeFileStore."""

    def __init__(
        self,
        database: SQLiteDatabase | SQLiteUnitOfWorkFactory | str | Path,
        file_store: Any = None,
        *,
        root: str | Path | None = None,
    ) -> None:
        self.database = _database(database)
        self._file_store = (
            None
            if file_store is None or isinstance(file_store, (str, Path))
            else file_store
        )
        self._file_store_root = (
            file_store
            if isinstance(file_store, (str, Path))
            else root or (self.database.path.parent / "assets")
        )
        if self._file_store is not None:
            self._bind_file_store(self._file_store)

    def _bind_file_store(self, store):
        from ..files import LocalSafeFileStore
        from .resource_paths import SQLiteResourcePathIndex

        if isinstance(store, LocalSafeFileStore):
            store.bind_path_index(
                SQLiteResourcePathIndex(
                    self.database, store.root, self.managed_scope_key
                )
            )

    @property
    def file_store(self) -> Any:
        if self._file_store is None:
            from ..files import LocalSafeFileStore

            self._file_store = LocalSafeFileStore(self._file_store_root)
            self._bind_file_store(self._file_store)
        return self._file_store

    @staticmethod
    def _params(asset_id: str, scope: OwnerScope) -> tuple[Any, ...]:
        validate_contract(scope)
        if (
            not isinstance(asset_id, str)
            or not asset_id.strip()
            or "/" in asset_id
            or "\\" in asset_id
        ):
            raise ValueError("asset id is invalid")
        kind, user_id, grant_id, grant_revision = _scope_parts(scope)
        return asset_id, kind, user_id, grant_id, grant_revision

    @staticmethod
    def _metadata(row: sqlite3.Row) -> ResourceMetadata:
        return validate_contract(
            ResourceMetadata(
                row["asset_id"],
                row["media_type"],
                _scope_from_row(row),
                int(row["size_bytes"]),
                _datetime(row["expires_at"]),
                bool(row["temporary"]),
                int(row["revision"]),
            )
        )

    @property
    def managed_cache(self):
        """One lifecycle coordinator shared by all invocation facades."""
        manager = getattr(self, "_managed_cache", None)
        if manager is None:
            from ...services.managed_resources import ManagedResourceCache

            manager = ManagedResourceCache(self)
            self._managed_cache = manager
        return manager

    @staticmethod
    def managed_scope_key(scope: OwnerScope) -> str:
        # Database-only normalized key, never an SDK ownership capability.
        return json.dumps(_scope_parts(scope), separators=(",", ":"))

    async def managed_entry(self, asset_id: str, scope: OwnerScope):
        key = self.managed_scope_key(scope)

        def read(unit):
            row = unit.execute(
                "SELECT content_sha256,size_bytes,expires_at,last_access,evicting "
                "FROM managed_resource_entries WHERE scope_key=? AND asset_id=?",
                (key, asset_id),
            ).fetchone()
            return None if row is None else tuple(row)

        return await self.database.executor.run_read(read)

    async def managed_owner(self, asset_id, scope):
        key = self.managed_scope_key(scope)

        def read(unit):
            row = unit.execute(
                "SELECT module_id,cache_class FROM managed_resource_entries "
                "WHERE scope_key=? AND asset_id=? AND evicting=0",
                (key, asset_id),
            ).fetchone()
            return None if row is None else tuple(row)

        return await self.database.executor.run_read(read)

    async def managed_class_usage(self, scope, cache_class):
        return await self.database.executor.run_read(
            lambda unit: tuple(
                unit.execute(
                    "SELECT COALESCE(SUM(size_bytes),0),COUNT(*) FROM managed_resource_entries "
                    "WHERE scope_key=? AND cache_class=?",
                    (self.managed_scope_key(scope), cache_class),
                ).fetchone()
            )
        )

    async def pinned_asset_ids(self, scope, now):
        return await self.database.executor.run_read(
            lambda unit: tuple(
                row[0]
                for row in unit.execute(
                    "SELECT DISTINCT asset_id FROM managed_resource_pins WHERE scope_key=? AND expires_at>?",
                    (self.managed_scope_key(scope), _iso(now)),
                ).fetchall()
            )
        )

    async def pin_resources(
        self,
        references,
        *,
        module_id,
        invocation_id,
        owner_key,
        expires_at,
        now,
        pin_id=None,
        commit_guard=None,
    ):
        pin_id = pin_id or uuid4().hex

        def write(unit):
            unit.execute(
                "DELETE FROM managed_resource_pins WHERE expires_at<=?", (_iso(now),)
            )
            count = unit.execute(
                "SELECT COUNT(DISTINCT pin_id) FROM managed_resource_pins WHERE invocation_id=?",
                (invocation_id,),
            ).fetchone()[0]
            if count >= 16:
                existing = unit.execute(
                    "SELECT 1 FROM managed_resource_pins WHERE pin_id=? AND invocation_id=? "
                    "AND module_id=? AND owner_key=?",
                    (pin_id, invocation_id, module_id, owner_key),
                ).fetchone()
                if existing is None:
                    raise ValueError("resource pin capacity exceeded")
            prior = unit.execute(
                "SELECT module_id,invocation_id,owner_key FROM managed_resource_pins WHERE pin_id=? LIMIT 1",
                (pin_id,),
            ).fetchone()
            if prior is not None and tuple(prior) != (
                module_id,
                invocation_id,
                owner_key,
            ):
                raise PermissionError("resource pin is outside invocation")
            for asset_id, scope in references:
                row = unit.execute(
                    "SELECT expires_at FROM assets WHERE asset_id=? AND scope_kind=? "
                    "AND user_id IS ? AND grant_id IS ? AND grant_revision IS ?",
                    self._params(asset_id, scope),
                ).fetchone()
                if row is None or (row[0] is not None and row[0] <= _iso(now)):
                    raise FileNotFoundError("resource is unavailable")
                entry = unit.execute(
                    "SELECT evicting FROM managed_resource_entries WHERE scope_key=? AND asset_id=?",
                    (self.managed_scope_key(scope), asset_id),
                ).fetchone()
                if entry is not None and entry[0]:
                    raise FileNotFoundError("resource is unavailable")
                expiry = (
                    min(_iso(expires_at), row[0])
                    if row[0] is not None
                    else _iso(expires_at)
                )
                unit.execute(
                    "INSERT INTO managed_resource_pins VALUES (?,?,?,?,?,?,?) "
                    "ON CONFLICT(pin_id,scope_key,asset_id) DO UPDATE SET expires_at=excluded.expires_at",
                    (
                        pin_id,
                        module_id,
                        invocation_id,
                        owner_key,
                        self.managed_scope_key(scope),
                        asset_id,
                        expiry,
                    ),
                )
            if (
                unit.execute(
                    "SELECT COUNT(*) FROM managed_resource_pins WHERE pin_id=?",
                    (pin_id,),
                ).fetchone()[0]
                > 1000
            ):
                raise ValueError("resource pin member limit exceeded")
            if commit_guard is not None:
                unit.add_commit_guard(commit_guard)
            return pin_id

        return await self.database.executor.run_transaction(
            write, begin_mode="IMMEDIATE"
        )

    async def unpin_resources(
        self, pin_id, *, module_id, invocation_id, owner_key, commit_guard=None
    ):
        def write(unit):
            row = unit.execute(
                "SELECT module_id,invocation_id,owner_key FROM managed_resource_pins WHERE pin_id=? LIMIT 1",
                (pin_id,),
            ).fetchone()
            if row is not None and tuple(row) != (module_id, invocation_id, owner_key):
                raise PermissionError("resource pin is outside invocation")
            unit.execute("DELETE FROM managed_resource_pins WHERE pin_id=?", (pin_id,))
            if commit_guard is not None:
                unit.add_commit_guard(commit_guard)

        await self.database.executor.run_transaction(write, begin_mode="IMMEDIATE")

    async def release_invocation_pins(self, invocation_id):
        await self.database.executor.run_transaction(
            lambda unit: unit.execute(
                "DELETE FROM managed_resource_pins WHERE invocation_id=?",
                (invocation_id,),
            ).rowcount,
            begin_mode="IMMEDIATE",
        )

    async def managed_touch_many(self, asset_ids, scope, now):
        unique = tuple(dict.fromkeys(asset_ids))
        if not unique:
            return
        if len(unique) > 1000:
            raise ValueError("resource touch batch exceeded")
        slots = ",".join("?" for _ in unique)
        await self.database.executor.run_transaction(
            lambda unit: unit.execute(
                "UPDATE managed_resource_entries SET last_access=? WHERE scope_key=? AND evicting=0 "
                f"AND asset_id IN ({slots})",
                (_iso(now), self.managed_scope_key(scope), *unique),
            ).rowcount,
            begin_mode="IMMEDIATE",
        )

    async def integrity_snapshot(self, asset_id: str, scope: OwnerScope):
        key = self.managed_scope_key(scope)

        def read(unit):
            row = unit.execute(
                "SELECT revision,content_sha256,file_identity FROM resource_integrity_snapshots WHERE scope_key=? AND asset_id=?",
                (key, asset_id),
            ).fetchone()
            if row is None:
                return None
            try:
                identity = json.loads(row[2])
                if (
                    type(identity) is not list
                    or len(identity) != 5
                    or any(type(v) is not int for v in identity)
                    or type(row[1]) is not str
                    or len(row[1]) != 64
                ):
                    return None
                return int(row[0]), row[1], tuple(identity)
            except (ValueError, TypeError):
                return None

        return await self.database.executor.run_read(read)

    async def integrity_portfolio(self, asset_ids, scope):
        """Bounded join of live registration and trusted verification evidence."""
        if type(asset_ids) is not tuple or not 1 <= len(asset_ids) <= 1000:
            raise ValueError("resource portfolio is invalid")
        for asset_id in asset_ids:
            self._params(asset_id, scope)
        key = self.managed_scope_key(scope)
        parts = self._params(asset_ids[0], scope)[1:]

        def read(unit):
            result = {}
            for start in range(0, len(asset_ids), 200):
                batch = asset_ids[start : start + 200]
                rows = unit.execute(
                    "SELECT a.*,m.content_sha256 AS managed_sha,m.size_bytes AS managed_size,m.expires_at AS managed_expiry,m.last_access AS managed_access,m.evicting AS managed_evicting,i.revision AS integrity_revision,i.content_sha256 AS verified_sha,i.file_identity AS verified_identity FROM assets a LEFT JOIN managed_resource_entries m ON m.scope_key=? AND m.asset_id=a.asset_id LEFT JOIN resource_integrity_snapshots i ON i.scope_key=? AND i.asset_id=a.asset_id WHERE a.asset_id IN ("
                    + ",".join("?" for _ in batch)
                    + ") AND a.scope_kind=? AND a.user_id IS ? AND a.grant_id IS ? AND a.grant_revision IS ?",
                    (key, key, *batch, *parts),
                ).fetchall()
                for row in rows:
                    metadata = self._metadata(row)
                    entry = (
                        None
                        if row["managed_sha"] is None
                        else (
                            row["managed_sha"],
                            row["managed_size"],
                            row["managed_expiry"],
                            row["managed_access"],
                            row["managed_evicting"],
                        )
                    )
                    saved = None
                    try:
                        identity = json.loads(row["verified_identity"])
                        digest = row["verified_sha"]
                        if (
                            type(identity) is list
                            and len(identity) == 5
                            and all(type(value) is int for value in identity)
                            and type(digest) is str
                            and len(digest) == 64
                        ):
                            saved = (
                                int(row["integrity_revision"]),
                                digest,
                                tuple(identity),
                            )
                    except (ValueError, TypeError):
                        pass
                    result[metadata.asset_id] = metadata, entry, saved
            return result

        return await self.database.executor.run_read(read)

    async def remember_integrity(self, asset_id, scope, revision, digest, identity):
        key = self.managed_scope_key(scope)

        def write(unit):
            unit.execute(
                "INSERT INTO resource_integrity_snapshots(scope_key,asset_id,revision,content_sha256,file_identity) VALUES (?,?,?,?,?) ON CONFLICT(scope_key,asset_id) DO UPDATE SET revision=excluded.revision,content_sha256=excluded.content_sha256,file_identity=excluded.file_identity",
                (
                    key,
                    asset_id,
                    revision,
                    digest,
                    json.dumps(identity, separators=(",", ":")),
                ),
            )

        await self.database.executor.run_transaction(write, begin_mode="IMMEDIATE")

    async def managed_usage(self, scope: OwnerScope) -> tuple[int, int, int]:
        key = self.managed_scope_key(scope)

        def read(unit):
            row = unit.execute(
                "SELECT COALESCE(SUM(size_bytes),0),COUNT(*) "
                "FROM managed_resource_entries WHERE scope_key=?",
                (key,),
            ).fetchone()
            counter = unit.execute(
                "SELECT evictions FROM managed_resource_scopes WHERE scope_key=?",
                (key,),
            ).fetchone()
            return int(row[0]), int(row[1]), 0 if counter is None else int(counter[0])

        return await self.database.executor.run_read(read)

    async def managed_candidates(
        self,
        scope: OwnerScope,
        *,
        now: datetime,
        limit: int,
        expired_only: bool,
        excluded_asset_ids: tuple[str, ...] = (),
        protect_raw: bool = False,
    ) -> tuple[tuple[str, int], ...]:
        key = self.managed_scope_key(scope)
        # Exclude current readers before LIMIT, so a leased LRU prefix cannot
        # hide an eligible entry beyond the bounded returned candidate batch.
        exclusion = (" AND cache_class<>'raw'" if protect_raw else "") + (
            " AND asset_id NOT IN (" + ",".join("?" for _ in excluded_asset_ids) + ")"
            if excluded_asset_ids
            else ""
        )

        def read(unit):
            if expired_only:
                rows = unit.execute(
                    "SELECT asset_id,size_bytes FROM managed_resource_entries "
                    "WHERE scope_key=? AND (evicting=1 OR expires_at<=?) "
                    + exclusion
                    + " ORDER BY evicting DESC,expires_at,asset_id LIMIT ?",
                    (key, _iso(now), *excluded_asset_ids, limit),
                ).fetchall()
            else:
                rows = unit.execute(
                    "SELECT asset_id,size_bytes FROM managed_resource_entries "
                    "WHERE scope_key=?"
                    + exclusion
                    + " ORDER BY last_access,asset_id LIMIT ?",
                    (key, *excluded_asset_ids, limit),
                ).fetchall()
            return tuple((str(row[0]), int(row[1])) for row in rows)

        return await self.database.executor.run_read(read)

    async def managed_expiry_page(self, scope, now, *, evicting, after, limit):
        """Seek past pinned or ineligible rows without scanning other scopes."""
        conditions = ["scope_key=?", "evicting=?"]
        args = [self.managed_scope_key(scope), int(evicting)]
        if not evicting:
            conditions.append("expires_at<=?")
            args.append(_iso(now))
        if after is not None:
            conditions.append("(expires_at,rowid)>(?,?)")
            args.extend(after)
        args.append(limit)
        sql = (
            "SELECT asset_id,size_bytes,expires_at,rowid,cache_class "
            "FROM managed_resource_entries WHERE "
            + " AND ".join(conditions)
            + " ORDER BY expires_at,rowid LIMIT ?"
        )
        return await self.database.executor.run_read(
            lambda unit: tuple(tuple(row) for row in unit.execute(sql, args))
        )

    async def managed_mark_evicting(
        self,
        asset_id: str,
        scope: OwnerScope,
        *,
        authorization_deadline=None,
        idle_before=None,
    ) -> bool:
        key = self.managed_scope_key(scope)
        if idle_before is not None and scope.kind is not OwnershipKind.PUBLIC:
            return False

        def write(unit):
            _check_authorization_deadline(authorization_deadline)
            sql = (
                "UPDATE managed_resource_entries SET evicting=1 WHERE scope_key=? AND asset_id=? "
                "AND NOT EXISTS(SELECT 1 FROM managed_resource_pins p WHERE p.scope_key=managed_resource_entries.scope_key "
                "AND p.asset_id=managed_resource_entries.asset_id AND p.expires_at>?)"
            )
            args = [key, asset_id, _iso(datetime.now(UTC))]
            if idle_before is not None:
                # Recheck under the writer lock. Legacy registrations, output
                # receipts, live renewals and private partitions stay untouched.
                sql += (
                    " AND cache_class IN ('raw','derived') AND (evicting=1 OR expires_at<=?) "
                    "AND EXISTS(SELECT 1 FROM assets WHERE asset_id=? AND scope_kind='public' "
                    "AND user_id IS NULL AND grant_id IS NULL AND grant_revision IS NULL "
                    "AND temporary=1 AND media_type LIKE 'image/%' AND (managed_resource_entries.evicting=1 OR expires_at<=?))"
                )
                args.extend((_iso(idle_before), asset_id, _iso(idle_before)))
            changed = unit.execute(sql, args).rowcount
            _check_authorization_deadline(authorization_deadline)
            return changed == 1

        return await self.database.executor.run_transaction(
            write, begin_mode="IMMEDIATE"
        )

    async def managed_finish_eviction(
        self, asset_id: str, scope: OwnerScope, *, authorization_deadline=None
    ) -> None:
        key = self.managed_scope_key(scope)
        params = self._params(asset_id, scope)

        def write(unit):
            _check_authorization_deadline(authorization_deadline)
            row = unit.execute(
                "SELECT evicting FROM managed_resource_entries "
                "WHERE scope_key=? AND asset_id=?",
                (key, asset_id),
            ).fetchone()
            if row is None or not row[0]:
                return
            unit.execute(
                "DELETE FROM assets WHERE asset_id=? AND scope_kind=? AND user_id IS ? "
                "AND grant_id IS ? AND grant_revision IS ?",
                params,
            )
            unit.execute(
                "DELETE FROM managed_resource_entries WHERE scope_key=? AND asset_id=?",
                (key, asset_id),
            )
            unit.execute(
                "DELETE FROM resource_integrity_snapshots WHERE scope_key=? AND asset_id=?",
                (key, asset_id),
            )
            unit.execute(
                "INSERT INTO managed_resource_scopes(scope_key,evictions) VALUES (?,1) "
                "ON CONFLICT(scope_key) DO UPDATE SET evictions=evictions+1",
                (key,),
            )
            _check_authorization_deadline(authorization_deadline)

        await self.database.executor.run_transaction(write, begin_mode="IMMEDIATE")

    async def managed_touch(
        self, asset_id: str, scope: OwnerScope, now: datetime
    ) -> None:
        key = self.managed_scope_key(scope)

        def write(unit):
            unit.execute(
                "UPDATE managed_resource_entries SET last_access=? "
                "WHERE scope_key=? AND asset_id=? AND evicting=0",
                (_iso(now), key, asset_id),
            )

        await self.database.executor.run_transaction(write, begin_mode="IMMEDIATE")

    async def register_managed(
        self,
        metadata: ResourceMetadata,
        *,
        module_id: str,
        content_sha256: str,
        now: datetime,
        authorization_deadline=None,
        cache_class="default",
    ) -> ResourceMetadata:
        """Commit resource/index retention facts together; never adopt legacy rows."""
        metadata = _validate_metadata(metadata)
        params = self._params(metadata.asset_id, metadata.scope)
        key = self.managed_scope_key(metadata.scope)

        def write(unit):
            _check_authorization_deadline(authorization_deadline)
            row = unit.execute(
                "SELECT revision FROM assets WHERE asset_id=? AND scope_kind=? "
                "AND user_id IS ? AND grant_id IS ? AND grant_revision IS ?",
                params,
            ).fetchone()
            managed = unit.execute(
                "SELECT 1 FROM managed_resource_entries WHERE scope_key=? AND asset_id=?",
                (key, metadata.asset_id),
            ).fetchone()
            revision = 1 if row is None else int(row[0]) + 1
            if row is None:
                unit.execute(
                    "INSERT INTO assets(asset_id,media_type,scope_kind,user_id,grant_id,"
                    "grant_revision,size_bytes,expires_at,temporary,revision) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        params[0],
                        metadata.media_type,
                        *params[1:],
                        metadata.size_bytes,
                        _iso(metadata.expires_at),
                        1,
                        revision,
                    ),
                )
            else:
                unit.execute(
                    "UPDATE assets SET media_type=?,size_bytes=?,expires_at=?,revision=? "
                    "WHERE asset_id=? AND scope_kind=? AND user_id IS ? AND grant_id IS ? "
                    "AND grant_revision IS ?",
                    (
                        metadata.media_type,
                        metadata.size_bytes,
                        _iso(metadata.expires_at),
                        revision,
                        *params,
                    ),
                )
            if row is None or managed is not None:
                unit.execute(
                    "INSERT INTO managed_resource_entries(scope_key,asset_id,module_id,"
                    "content_sha256,size_bytes,expires_at,last_access,evicting,cache_class) "
                    "VALUES (?,?,?,?,?,?,?,0,?) ON CONFLICT(scope_key,asset_id) DO UPDATE SET "
                    "content_sha256=excluded.content_sha256,size_bytes=excluded.size_bytes,"
                    "expires_at=excluded.expires_at,last_access=excluded.last_access,evicting=0,"
                    "cache_class=CASE WHEN managed_resource_entries.cache_class='raw' THEN 'raw' ELSE excluded.cache_class END",
                    (
                        key,
                        metadata.asset_id,
                        module_id,
                        content_sha256,
                        metadata.size_bytes,
                        _iso(metadata.expires_at),
                        _iso(now),
                        cache_class,
                    ),
                )
            _check_authorization_deadline(authorization_deadline)
            return revision

        revision = await self.database.executor.run_transaction(
            write, begin_mode="IMMEDIATE"
        )
        await self.file_store.confirm(metadata)
        return ResourceMetadata(
            metadata.asset_id,
            metadata.media_type,
            metadata.scope,
            metadata.size_bytes,
            metadata.expires_at,
            True,
            revision,
        )

    async def current_revision(self, asset_id: str, scope: OwnerScope) -> int | None:
        validate_contract(scope)
        params = self._params(asset_id, scope)

        def _read(unit: SQLiteUnitOfWork) -> int | None:
            row = unit.connection.execute(
                "SELECT revision FROM assets WHERE asset_id=? AND scope_kind=? AND user_id IS ? "
                "AND grant_id IS ? AND grant_revision IS ?",
                params,
            ).fetchone()
            return None if row is None else int(row["revision"])

        return await self.database.executor.run_read(_read)

    async def register(
        self,
        metadata: ResourceMetadata,
        *,
        expected_revision: int | None = None,
        authorization_deadline: datetime | None = None,
    ) -> ResourceMetadata:
        validate_contract(metadata)
        metadata = _validate_metadata(metadata)
        authorization_deadline = _authorization_deadline(authorization_deadline)
        if expected_revision is not None and (
            isinstance(expected_revision, bool)
            or not isinstance(expected_revision, int)
            or expected_revision < 0
        ):
            raise ValueError("expected revision must be non-negative")
        params = self._params(metadata.asset_id, metadata.scope)

        def _register(unit: SQLiteUnitOfWork) -> int:
            _check_authorization_deadline(authorization_deadline)
            try:
                row = unit.connection.execute(
                    "SELECT * FROM assets WHERE asset_id=? AND scope_kind=? AND user_id IS ? "
                    "AND grant_id IS ? AND grant_revision IS ?",
                    params,
                ).fetchone()
                current = None if row is None else int(row["revision"])
                if expected_revision is None:
                    if current is not None:
                        raise RevisionConflict("asset", 0, current)
                    revision = 1
                    unit.execute(
                        "INSERT INTO assets(asset_id,media_type,scope_kind,user_id,grant_id,grant_revision,"
                        "size_bytes,expires_at,temporary,revision) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (
                            params[0],
                            metadata.media_type,
                            *params[1:],
                            metadata.size_bytes,
                            _iso(metadata.expires_at),
                            int(metadata.temporary),
                            revision,
                        ),
                    )
                else:
                    if current != expected_revision:
                        raise RevisionConflict("asset", expected_revision, current or 0)
                    revision = expected_revision + 1
                    unit.execute(
                        "UPDATE assets SET media_type=?,size_bytes=?,expires_at=?,temporary=?,revision=? "
                        "WHERE asset_id=? AND scope_kind=? AND user_id IS ? AND grant_id IS ? AND grant_revision IS ? "
                        "AND revision=?",
                        (
                            metadata.media_type,
                            metadata.size_bytes,
                            _iso(metadata.expires_at),
                            int(metadata.temporary),
                            revision,
                            *params,
                            expected_revision,
                        ),
                    )
                _check_authorization_deadline(authorization_deadline)
                return revision
            except sqlite3.IntegrityError:
                raise UniqueConstraintViolation("asset") from None

        revision = await self.database.executor.run_transaction(
            _register, begin_mode="IMMEDIATE"
        )
        confirm = getattr(self.file_store, "confirm", None)
        if confirm is not None:
            await confirm(metadata)
        return validate_contract(
            ResourceMetadata(
                metadata.asset_id,
                metadata.media_type,
                metadata.scope,
                metadata.size_bytes,
                metadata.expires_at,
                metadata.temporary,
                revision,
            )
        )

    async def registration_state(
        self, asset_id: str, scope: OwnerScope
    ) -> ResourceMetadata | None:
        """Return the exact index row without filtering resource expiry."""
        validate_contract(scope)
        params = self._params(asset_id, scope)

        def _read(unit: SQLiteUnitOfWork) -> ResourceMetadata | None:
            row = unit.connection.execute(
                "SELECT * FROM assets WHERE asset_id=? AND scope_kind=? AND user_id IS ? "
                "AND grant_id IS ? AND grant_revision IS ?",
                params,
            ).fetchone()
            return None if row is None else self._metadata(row)

        metadata = await self.database.executor.run_read(_read)
        if metadata is not None and metadata.scope != OwnerScope_validate(scope):
            raise ValueError("stored owner scope does not match lookup")
        return metadata

    async def metadata(
        self, asset_id: str, scope: OwnerScope
    ) -> ResourceMetadata | None:
        validate_contract(scope)
        params = self._params(asset_id, scope)

        def _read(unit: SQLiteUnitOfWork) -> ResourceMetadata | None:
            row = unit.connection.execute(
                "SELECT * FROM assets WHERE asset_id=? AND scope_kind=? AND user_id IS ? "
                "AND grant_id IS ? AND grant_revision IS ?",
                params,
            ).fetchone()
            return None if row is None else self._metadata(row)

        metadata = await self.database.executor.run_read(_read)
        if metadata is None:
            return None
        if metadata.scope != OwnerScope_validate(scope):
            raise ValueError("stored owner scope does not match lookup")
        if metadata.expires_at is not None and metadata.expires_at <= datetime.now(UTC):
            return None
        return metadata

    async def read(self, asset_id: str, scope: OwnerScope) -> bytes:
        validate_contract(scope)
        metadata = await self.metadata(asset_id, scope)
        if metadata is None:
            raise FileNotFoundError("resource is unavailable")
        content = await self.file_store.read(asset_id, metadata.scope)
        if len(content) != metadata.size_bytes:
            raise ValueError("resource size does not match metadata")
        return content

    async def delete(
        self,
        asset_id: str,
        scope: OwnerScope,
        *,
        authorization_deadline: datetime | None = None,
    ) -> None:
        validate_contract(scope)
        params = self._params(asset_id, scope)
        authorization_deadline = _authorization_deadline(authorization_deadline)

        def _delete(unit: SQLiteUnitOfWork) -> None:
            _check_authorization_deadline(authorization_deadline)
            unit.execute(
                "DELETE FROM assets WHERE asset_id=? AND scope_kind=? AND user_id IS ? "
                "AND grant_id IS ? AND grant_revision IS ?",
                params,
            )
            unit.execute(
                "DELETE FROM resource_integrity_snapshots WHERE scope_key=? AND asset_id=?",
                (self.managed_scope_key(scope), asset_id),
            )
            _check_authorization_deadline(authorization_deadline)

        await self.database.executor.run_transaction(_delete, begin_mode="IMMEDIATE")


CacheRepository = SQLiteCacheRepository
CacheStore = SQLiteCacheRepository
ResourceRepository = SQLiteResourceRepository
AssetRepository = SQLiteResourceRepository

__all__ = [
    "SQLiteCacheRepository",
    "SQLiteResourceRepository",
    "CacheRepository",
    "CacheStore",
    "ResourceRepository",
    "AssetRepository",
]
