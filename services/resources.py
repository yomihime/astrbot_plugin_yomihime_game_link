"""Invocation-bound resource registration and reads."""

from __future__ import annotations

import asyncio
import math
from collections.abc import AsyncIterator, Awaitable
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Callable, TypeVar
from uuid import uuid4

from ..core.context_issuer import ContextIssuer, InvalidInvocation
from ..core.contracts.validation_boundary import validate_contract
from ..core.ports import (
    AdmissionLease,
    AdmissionPort,
    FileStage,
    GrantStore,
    ResourceRepository,
    SafeFileStore,
    ScheduledLease,
)
from ..core.ports_jobs import JobRunLease
from ..yomihime_game_link_sdk.contexts import InvocationView
from ..yomihime_game_link_sdk.services import (
    ResourceAccess,
    ResourceCacheClass,
    ResourceCacheStats,
    ResourceReference,
)
from ..yomihime_game_link_sdk.storage import (
    CacheVisibility,
    OwnerScope,
    ResourceMetadata,
)
from .identity import (
    InvocationPrincipalResolver,
    PrincipalResolutionDenied,
    PrincipalResolutionUnavailable,
)
from .managed_resources import drain_on_cancel, resource_source

_T = TypeVar("_T")


class ResourceAccessError(PermissionError):
    """Controlled resource failure without paths, bytes, or secret material."""

    def __init__(
        self,
        message: str = "resource access is unavailable",
        *,
        code: str = "resource_access_denied",
    ) -> None:
        super().__init__(message)
        self.code = code


def _asset_id(value: object) -> str:
    if (
        type(value) is not str
        or not value.strip()
        or any(char in value for char in ("/", "\\", "\n", "\r", ".."))
    ):
        raise ValueError("asset id is invalid")
    return value


class _ResourceAccessCoordinator:
    __slots__ = (
        "__invocation",
        "__repository",
        "__file_store",
        "__issuer",
        "__grant_store",
        "__registration_lookup",
        "__admission",
        "__principal_resolver",
        "__clock",
        "__resource_ttl",
    )

    def __init__(
        self,
        invocation: InvocationView,
        repository: ResourceRepository,
        file_store: SafeFileStore | None = None,
        *,
        issuer: ContextIssuer | None = None,
        grant_store: GrantStore | None = None,
        registration_lookup: object | None = None,
        admission: AdmissionPort | None = None,
        principal_resolver: InvocationPrincipalResolver | None = None,
        clock: Callable[[], float] = monotonic,
        resource_ttl_seconds: float | None = None,
    ) -> None:
        validate_contract(invocation)
        if not isinstance(invocation, InvocationView):
            raise TypeError("resource service requires an invocation")
        if not all(
            callable(getattr(repository, method, None))
            for method in ("metadata", "register", "read")
        ):
            raise TypeError("resource repository is not usable")
        if file_store is None:
            file_store = getattr(repository, "file_store", None)
        if not all(
            callable(getattr(file_store, method, None))
            for method in ("stage", "commit", "read", "discard", "mark_orphan")
        ):
            raise TypeError("safe file store is not usable")
        if issuer is not None and not callable(getattr(issuer, "require", None)):
            raise TypeError("issuer is not usable")
        if grant_store is not None and not callable(
            getattr(grant_store, "current_grant", None)
        ):
            raise TypeError("grant store is not usable")
        if registration_lookup is not None and not callable(
            getattr(registration_lookup, "require_registered", None)
        ):
            raise TypeError("registration lookup is not usable")
        if admission is not None and not callable(getattr(admission, "check", None)):
            raise TypeError("admission port is not usable")
        if principal_resolver is not None and not callable(
            getattr(principal_resolver, "principal_id", None)
        ):
            raise TypeError("principal resolver is not usable")
        if resource_ttl_seconds is not None and (
            isinstance(resource_ttl_seconds, bool)
            or not isinstance(resource_ttl_seconds, (int, float))
            or not math.isfinite(float(resource_ttl_seconds))
            or resource_ttl_seconds <= 0
        ):
            raise ValueError("resource ttl must be a finite positive number")
        object.__setattr__(self, "_ResourceAccessCoordinator__invocation", invocation)
        object.__setattr__(self, "_ResourceAccessCoordinator__repository", repository)
        object.__setattr__(self, "_ResourceAccessCoordinator__file_store", file_store)
        object.__setattr__(self, "_ResourceAccessCoordinator__issuer", issuer)
        object.__setattr__(self, "_ResourceAccessCoordinator__grant_store", grant_store)
        object.__setattr__(
            self, "_ResourceAccessCoordinator__registration_lookup", registration_lookup
        )
        object.__setattr__(self, "_ResourceAccessCoordinator__admission", admission)
        object.__setattr__(
            self, "_ResourceAccessCoordinator__principal_resolver", principal_resolver
        )
        object.__setattr__(self, "_ResourceAccessCoordinator__clock", clock)
        object.__setattr__(
            self, "_ResourceAccessCoordinator__resource_ttl", resource_ttl_seconds
        )

    def view(self) -> "ResourceAccessService":
        return ResourceAccessService(self)

    async def _admit(self) -> None:
        invocation = self.__invocation
        self._check_admission()
        if invocation.deadline is not None and invocation.deadline <= self.__clock():
            raise ResourceAccessError(
                "invocation deadline has expired", code="invocation_expired"
            )
        await self._assert_grant_current()

    async def _assert_grant_current(self) -> datetime | None:
        invocation = self.__invocation
        if invocation.grant_id is None:
            return None
        if self.__grant_store is None:
            raise ResourceAccessError(
                "grant authority is unavailable", code="grant_unavailable"
            )
        self._check_admission()
        principal_id = await self._principal_id()
        try:
            grant = await self.__grant_store.current_grant(invocation.grant_id)
        except Exception as exc:
            self._check_admission()
            raise ResourceAccessError(
                "grant authority is unavailable", code="grant_unavailable"
            ) from exc
        except BaseException:
            self._check_admission()
            raise
        self._check_admission()
        status = getattr(getattr(grant, "status", None), "value", None)
        if status == "expired":
            raise ResourceAccessError("grant has expired", code="grant_expired")
        if grant is None or status != "active":
            raise ResourceAccessError("grant is no longer active", code="grant_revoked")
        if (
            grant.revision != invocation.grant_revision
            or grant.principal_id != principal_id
            or grant.module_id != invocation.module_id
        ):
            raise ResourceAccessError(
                "grant does not match invocation", code="grant_mismatch"
            )
        if grant.expires_at is not None and grant.expires_at <= datetime.now(UTC):
            raise ResourceAccessError("grant has expired", code="grant_expired")
        return grant.expires_at

    def _check_admission(self) -> None:
        """Require the exact issuer sidecar lease at every access boundary."""
        issuer = self.__issuer
        admission = self.__admission
        if issuer is None or admission is None:
            raise ResourceAccessError(
                "admission authority is unavailable", code="admission_unavailable"
            )
        try:
            issuer.require(self.__invocation)
            lease = issuer.lease_for(self.__invocation)
            if not isinstance(lease, (AdmissionLease, ScheduledLease, JobRunLease)):
                raise InvalidInvocation("invocation has no admission lease")
            admission.check(lease)
        except ResourceAccessError:
            raise
        except Exception as exc:
            raise ResourceAccessError(
                "invocation admission is no longer active", code="admission_denied"
            ) from exc

    async def _await_boundary(self, operation: Callable[[], Awaitable[_T]]) -> _T:
        self._check_admission()
        await self._assert_grant_current()
        try:
            result = await operation()
        except asyncio.CancelledError:
            # Accepted SQLite jobs drain in their worker. Do not enqueue a
            # second authorization read while propagating caller cancellation.
            raise
        except BaseException:
            self._check_admission()
            await self._assert_grant_current()
            raise
        self._check_admission()
        await self._assert_grant_current()
        return result

    @asynccontextmanager
    async def _write_mutation(self, owner: str) -> AsyncIterator[None]:
        if self.__invocation.grant_id is None:
            yield
            return
        admission = self.__admission
        if admission is None:
            raise ResourceAccessError(
                "admission authority is unavailable", code="admission_unavailable"
            )
        async with admission.mutation(owner):
            await self._assert_grant_current()
            yield

    async def _recover_registration_failure(
        self,
        stage: FileStage,
        metadata: ResourceMetadata,
        failure: BaseException,
    ) -> None:
        """Orphan only after an immediately available read proves index absence.

        Cancellation, a closed/full SQLite executor, an unavailable status port,
        and any mismatched row all leave the pending marker as the recovery owner.
        """
        validate_contract(metadata)
        task = asyncio.current_task()
        if isinstance(failure, asyncio.CancelledError) or (
            task is not None and task.cancelling()
        ):
            return
        registration_state = getattr(self.__repository, "registration_state", None)
        if not callable(registration_state):
            return
        database = getattr(self.__repository, "database", None)
        executor = getattr(database, "executor", None)
        if executor is not None:
            if getattr(executor, "state", None) != "OPEN":
                return
            state_lock = getattr(executor, "_state_lock", None)
            if state_lock is not None:
                with state_lock:
                    if (
                        getattr(executor, "_outstanding", 0) != 0
                        or not getattr(
                            getattr(executor, "_queue", None), "empty", lambda: True
                        )()
                    ):
                        return
        try:
            state = await registration_state(metadata.asset_id, metadata.scope)
        except BaseException:
            return
        if state is not None:
            # Compare the complete resource snapshot. A matching revision proves
            # registration survived confirm or a postcheck expiry; a mismatched
            # row is uncertain and must retain the pending recovery marker.
            registered_exactly = state == metadata
            if registered_exactly:
                return
            return
        try:
            await self.__file_store.mark_orphan(stage, "resource index absent")
        except BaseException:
            # Preserve the pending marker if compensation cannot be confirmed.
            return

    async def _discard_uncommitted_stage(self, stage: FileStage) -> None:
        """Remove this call's temporary bytes, or make them discoverable."""
        try:
            await self.__file_store.discard(stage)
            return
        except BaseException:
            pass
        try:
            await self.__file_store.mark_orphan(stage, "resource stage cleanup failed")
        except BaseException:
            # Both LocalSafeFileStore operations are synchronous filesystem
            # calls behind async methods. If a custom store is unavailable,
            # keep the original failure and avoid a detached cleanup task.
            return

    async def _principal_id(self) -> str:
        resolver = self.__principal_resolver
        if resolver is None:
            raise ResourceAccessError(
                "principal authority is unavailable", code="principal_unavailable"
            )
        self._check_admission()
        try:
            principal_id = await resolver.principal_id(self.__invocation)
        except PrincipalResolutionDenied:
            raise ResourceAccessError(
                "principal is unavailable", code="principal_denied"
            ) from None
        except PrincipalResolutionUnavailable:
            raise ResourceAccessError(
                "principal authority is unavailable", code="principal_unavailable"
            ) from None
        except Exception:
            raise ResourceAccessError(
                "principal is unavailable", code="principal_denied"
            ) from None
        self._check_admission()
        return principal_id

    async def _scope(self, visibility: CacheVisibility | None = None) -> OwnerScope:
        validate_contract(visibility)
        invocation = self.__invocation
        if visibility is None:
            visibility = self._default_visibility()
        if visibility is CacheVisibility.PUBLIC:
            return OwnerScope.public()
        if invocation.actor_id is None:
            raise ResourceAccessError(
                "user scope requires an actor", code="scope_denied"
            )
        principal_id = await self._principal_id()
        if visibility is CacheVisibility.USER:
            return OwnerScope.user(principal_id)
        if invocation.grant_id is None or invocation.grant_revision is None:
            raise ResourceAccessError(
                "authorised scope requires a grant", code="scope_denied"
            )
        from ..yomihime_game_link_sdk.storage import GrantReference

        return OwnerScope.authorized(
            principal_id,
            validate_contract(
                GrantReference(invocation.grant_id, invocation.grant_revision)
            ),
        )

    async def register(
        self,
        asset_id: str,
        media_type: str,
        content: bytes,
        *,
        visibility: CacheVisibility | None = None,
        ttl_seconds: float | None = None,
        expires_at: datetime | None = None,
    ) -> ResourceReference:
        validate_contract(visibility)
        await self._admit()
        asset_id = _asset_id(asset_id)
        if not isinstance(content, bytes):
            raise TypeError("resource content must be bytes")
        if (
            not isinstance(media_type, str)
            or not media_type.strip()
            or "\n" in media_type
            or "\r" in media_type
        ):
            raise ValueError("media type is invalid")
        if visibility is None:
            visibility = self._default_visibility()
        if not isinstance(visibility, CacheVisibility):
            raise TypeError("resource visibility is invalid")
        scope = await self._scope(visibility)
        if ttl_seconds is not None:
            if (
                isinstance(ttl_seconds, bool)
                or not isinstance(ttl_seconds, (int, float))
                or not math.isfinite(float(ttl_seconds))
                or ttl_seconds <= 0
            ):
                raise ValueError("resource ttl must be a finite positive number")
            expires_at = datetime.now(UTC) + timedelta(seconds=float(ttl_seconds))
        elif expires_at is None and self.__resource_ttl is not None:
            expires_at = datetime.now(UTC) + timedelta(
                seconds=float(self.__resource_ttl)
            )
        if expires_at is not None and (
            expires_at.tzinfo is None or expires_at.utcoffset() is None
        ):
            raise ValueError("resource expiry must be timezone-aware")
        operation_id = f"resource_{uuid4().hex}"
        self._check_admission()
        await self._assert_grant_current()
        try:
            stage = await self.__file_store.stage(operation_id, content, scope)
        except asyncio.CancelledError:
            raise
        except BaseException:
            self._check_admission()
            await self._assert_grant_current()
            raise
        committed = False
        try:
            self._check_admission()
            await self._assert_grant_current()
            if stage.asset_id != asset_id:
                raise ValueError("asset id does not match content")
            metadata = validate_contract(
                ResourceMetadata(asset_id, media_type, scope, len(content), expires_at)
            )
            async with self._write_mutation("resource-register"):
                try:
                    self._check_admission()
                    await self._assert_grant_current()
                    await self.__file_store.commit(
                        stage,
                        metadata,
                        placement=(
                            resource_source(self.__invocation.module_id),
                            "registered",
                            None,
                        ),
                    )
                    committed = True
                    self._check_admission()
                    grant_deadline = await self._assert_grant_current()
                    authorization_deadline = (
                        grant_deadline if scope.grant is not None else None
                    )
                    registered = await self._await_boundary(
                        lambda: self.__repository.register(
                            metadata,
                            authorization_deadline=authorization_deadline,
                        )
                    )
                except BaseException as failure:
                    if committed:
                        await self._recover_registration_failure(
                            stage, metadata, failure
                        )
                    raise
        except BaseException:
            if not committed:
                await self._discard_uncommitted_stage(stage)
            raise
        return validate_contract(
            ResourceReference(
                registered.asset_id, registered.media_type, registered.scope
            )
        )

    async def read(
        self, asset_id: str, *, visibility: CacheVisibility | None = None
    ) -> bytes:
        validate_contract(visibility)
        await self._admit()
        asset_id = _asset_id(asset_id)
        scopes = await self._read_scopes(visibility)
        for scope in scopes:
            metadata = await self._await_boundary(
                lambda: self.__repository.metadata(asset_id, scope)
            )
            if metadata is None or metadata.scope != scope:
                continue
            manager = getattr(self.__repository, "managed_cache", None)
            content = await self._await_boundary(
                lambda: self.__repository.read(asset_id, scope)
                if manager is None
                else manager.read(asset_id, scope, read=self.__repository.read)
            )
            if not isinstance(content, bytes):
                raise ValueError("resource repository returned invalid content")
            return content
        raise FileNotFoundError("resource is unavailable")

    async def store(
        self,
        media_type: str,
        content: bytes,
        *,
        visibility: CacheVisibility | None = None,
        ttl_seconds: float | None = None,
        cache_class: ResourceCacheClass = ResourceCacheClass.DEFAULT,
        purpose: str | None = None,
        public_item_key: str | None = None,
    ) -> ResourceReference:
        validate_contract(visibility)
        if type(cache_class) is not ResourceCacheClass:
            raise ValueError("invalid resource cache class")
        await self._admit()
        scope = await self._scope(visibility)
        manager = getattr(self.__repository, "managed_cache", None)
        if manager is None:
            raise ResourceAccessError(
                "resource storage is unavailable", code="resource_unavailable"
            )

        async def operation():
            async with self._write_mutation("resource-store"):
                deadline = await self._assert_grant_current()
                metadata = await manager.store(
                    media_type,
                    content,
                    scope,
                    module_id=self.__invocation.module_id,
                    ttl_seconds=ttl_seconds,
                    cache_class=cache_class,
                    purpose=purpose,
                    public_item_key=public_item_key,
                    check=self._admit,
                    authorization_deadline=deadline
                    if scope.grant is not None
                    else None,
                )
                await self._admit()
                return validate_contract(
                    ResourceReference(
                        metadata.asset_id, metadata.media_type, metadata.scope
                    )
                )

        return await drain_on_cancel(operation())

    async def pin(self, asset_ids, *, lease_seconds=300):
        await self._admit()
        if type(asset_ids) is not tuple or not 1 <= len(asset_ids) <= 1000:
            raise ValueError("invalid resource pin batch")
        if type(lease_seconds) is not int or not 1 <= lease_seconds <= 1800:
            raise ValueError("invalid resource pin lifetime")
        invocation = self.__invocation
        owner = (
            await self._principal_id()
            if invocation.actor_id is not None
            else invocation.public_session_id
        )
        if not owner:
            raise ResourceAccessError(code="scope_denied")
        references = []
        for asset_id in tuple(dict.fromkeys(asset_ids)):
            metadata = await self.metadata(asset_id)
            if metadata is None:
                raise FileNotFoundError("resource is unavailable")
            references.append((asset_id, metadata.scope))
        now = datetime.now(UTC)
        ttl = lease_seconds
        if invocation.deadline is not None:
            ttl = min(ttl, max(0, invocation.deadline - self.__clock()))
        if ttl <= 0:
            raise ResourceAccessError(code="invocation_expired")
        manager = self.__repository.managed_cache
        async with manager._lock:
            await self._admit()
            pin_id = await self.__repository.pin_resources(
                tuple(references),
                module_id=invocation.module_id,
                invocation_id=invocation.invocation_id,
                owner_key=owner,
                expires_at=now + timedelta(seconds=ttl),
                now=now,
                commit_guard=lambda: self.__admission.commit_guard(
                    self.__issuer.lease_for(invocation)
                ),
            )
            await self._admit()
            return pin_id

    async def unpin(self, pin_id):
        await self._admit()
        invocation = self.__invocation
        owner = (
            await self._principal_id()
            if invocation.actor_id is not None
            else invocation.public_session_id
        )
        await self.__repository.unpin_resources(
            _asset_id(pin_id),
            module_id=invocation.module_id,
            invocation_id=invocation.invocation_id,
            owner_key=owner,
            commit_guard=lambda: self.__admission.commit_guard(
                self.__issuer.lease_for(invocation)
            ),
        )
        await self._admit()

    async def stats(
        self, *, visibility: CacheVisibility | None = None
    ) -> ResourceCacheStats:
        validate_contract(visibility)
        await self._admit()
        scope = await self._scope(visibility)
        manager = getattr(self.__repository, "managed_cache", None)
        if manager is None:
            raise ResourceAccessError(
                "resource storage is unavailable", code="resource_unavailable"
            )
        return validate_contract(
            await self._await_boundary(lambda: manager.stats(scope))
        )

    async def metadata(
        self, asset_id: str, *, visibility: CacheVisibility | None = None
    ) -> ResourceMetadata | None:
        validate_contract(visibility)
        await self._admit()
        asset_id = _asset_id(asset_id)
        for scope in await self._read_scopes(visibility):
            metadata = await self._await_boundary(
                lambda: self.__repository.metadata(asset_id, scope)
            )
            if metadata is not None and metadata.scope == scope:
                manager = getattr(self.__repository, "managed_cache", None)
                if manager is not None:
                    try:
                        await self._await_boundary(
                            lambda: manager.snapshot(asset_id, scope)
                        )
                    except FileNotFoundError:
                        continue
                return metadata
        return None

    async def collage_snapshot(self, asset_id, visibility):
        validate_contract(visibility)
        await self._admit()
        asset_id = _asset_id(asset_id)
        manager = getattr(self.__repository, "managed_cache", None)
        if manager is None:
            return None
        for scope in await self._read_scopes(visibility):
            try:
                return await self._await_boundary(
                    lambda: manager.snapshot(asset_id, scope)
                )
            except FileNotFoundError:
                continue
        return None

    async def collage_snapshots(self, references):
        await self._admit()
        if type(references) is not tuple or not 1 <= len(references) <= 1000:
            raise ValueError("resource portfolio is invalid")
        result = {}
        grouped = {}
        retained_budget = {"bytes": 0}
        for asset_id, visibility in references:
            _asset_id(asset_id)
            validate_contract(visibility)
            grouped.setdefault(visibility, []).append(asset_id)
        manager = getattr(self.__repository, "managed_cache", None)
        if manager is None:
            return {(visibility, asset_id): None for asset_id, visibility in references}
        for visibility, asset_ids in grouped.items():
            pending = tuple(dict.fromkeys(asset_ids))
            for scope in await self._read_scopes(visibility):
                if not pending:
                    break
                found = await self._await_boundary(
                    lambda: manager.snapshots(
                        pending, scope, retained_budget=retained_budget
                    )
                )
                for asset_id, snapshot in found.items():
                    if snapshot is not None:
                        result[visibility, asset_id] = snapshot
                pending = tuple(
                    asset_id
                    for asset_id in pending
                    if (visibility, asset_id) not in result
                )
            for asset_id in pending:
                result[visibility, asset_id] = None
        return result

    async def collage_read(self, snapshot, visibility):
        from .managed_resources import ResourceIntegritySnapshot

        validate_contract(visibility)
        await self._admit()
        if (
            type(snapshot) is not ResourceIntegritySnapshot
            or snapshot.metadata.scope not in await self._read_scopes(visibility)
        ):
            raise FileNotFoundError("resource is unavailable")
        manager = getattr(self.__repository, "managed_cache", None)
        if manager is None:
            raise FileNotFoundError("resource is unavailable")
        return await self._await_boundary(lambda: manager.read_snapshot(snapshot))

    @asynccontextmanager
    async def collage_source_leases(self, snapshots):
        from .managed_resources import ResourceIntegritySnapshot

        await self._admit()
        manager = getattr(self.__repository, "managed_cache", None)
        allowed = {}
        retained = []
        async with AsyncExitStack() as leases:
            for (visibility, asset_id), snapshot in snapshots.items():
                if snapshot is None:
                    continue
                if visibility not in allowed:
                    allowed[visibility] = await self._read_scopes(visibility)
                if (
                    type(snapshot) is not ResourceIntegritySnapshot
                    or snapshot.metadata.asset_id != asset_id
                    or snapshot.metadata.scope not in allowed[visibility]
                ):
                    raise FileNotFoundError("collage source is unavailable")
                retained.append((asset_id, snapshot.metadata.scope))
            if manager is not None and retained:
                await self._await_boundary(
                    lambda: leases.enter_async_context(manager.lease_many(retained))
                )
            await self._admit()
            yield
            await self._admit()

    async def delete(
        self, asset_id: str, *, visibility: CacheVisibility | None = None
    ) -> None:
        validate_contract(visibility)
        await self._admit()
        delete = getattr(self.__repository, "delete", None)
        if not callable(delete):
            raise ResourceAccessError(
                "resource deletion is unavailable", code="resource_unavailable"
            )
        scopes = await self._read_scopes(visibility)
        if visibility is None and len(scopes) != 1:
            raise ResourceAccessError(
                "resource deletion requires an explicit scope", code="scope_required"
            )
        async with self._write_mutation("resource-delete"):
            grant_deadline = await self._assert_grant_current()
            authorization_deadline = (
                grant_deadline if scopes[0].grant is not None else None
            )
            await self._await_boundary(
                lambda: delete(
                    _asset_id(asset_id),
                    scopes[0],
                    authorization_deadline=authorization_deadline,
                )
            )

    async def _read_scopes(
        self, visibility: CacheVisibility | None = None
    ) -> tuple[OwnerScope, ...]:
        """Resolve trusted metadata scopes without treating asset_id as authority.

        Public metadata is checked first for actor-bearing command invocations,
        because public resources are intentionally shareable.  A private
        fallback is still bound to the current actor or grant.  Callers may
        select one visibility explicitly; the enum is only a query selector,
        while metadata and (for authorized scopes) the current Grant remain
        the authorization facts.
        """
        validate_contract(visibility)
        if visibility is not None:
            return (await self._scope(visibility),)
        default = await self._scope()
        if default.kind.value == "public":
            return (default,)
        public = OwnerScope.public()
        return (public, default)

    def _default_visibility(self) -> CacheVisibility:
        if self.__invocation.grant_id is not None:
            return CacheVisibility.AUTHORIZED
        if self.__invocation.actor_id is not None:
            return CacheVisibility.USER
        return CacheVisibility.PUBLIC


class ResourceAccessService(ResourceAccess):
    """The module-facing resource facade; no filesystem path is exposed."""

    __slots__ = ("__coordinator",)

    def __init__(
        self,
        coordinator_or_invocation: _ResourceAccessCoordinator | InvocationView,
        repository: ResourceRepository | None = None,
        file_store: SafeFileStore | None = None,
        **kwargs: object,
    ) -> None:
        validate_contract(coordinator_or_invocation)
        if isinstance(coordinator_or_invocation, _ResourceAccessCoordinator):
            if repository is not None or file_store is not None or kwargs:
                raise TypeError("coordinator facade does not accept storage arguments")
            coordinator = coordinator_or_invocation
        else:
            if repository is None:
                raise TypeError("resource service requires a repository")
            coordinator = _ResourceAccessCoordinator(
                coordinator_or_invocation, repository, file_store, **kwargs
            )
        object.__setattr__(self, "_ResourceAccessService__coordinator", coordinator)

    async def register(
        self,
        asset_id: str,
        media_type: str,
        content: bytes,
        *,
        visibility: CacheVisibility | None = None,
        ttl_seconds: float | None = None,
        expires_at: datetime | None = None,
    ) -> ResourceReference:
        validate_contract(visibility)
        return await self.__coordinator.register(
            asset_id,
            media_type,
            content,
            visibility=visibility,
            ttl_seconds=ttl_seconds,
            expires_at=expires_at,
        )

    async def read(
        self, asset_id: str, *, visibility: CacheVisibility | None = None
    ) -> bytes:
        validate_contract(visibility)
        return await self.__coordinator.read(asset_id, visibility=visibility)

    async def store(
        self,
        media_type: str,
        content: bytes,
        *,
        visibility: CacheVisibility | None = None,
        ttl_seconds: float | None = None,
        cache_class: ResourceCacheClass = ResourceCacheClass.DEFAULT,
        purpose: str | None = None,
        public_item_key: str | None = None,
    ) -> ResourceReference:
        return await self.__coordinator.store(
            media_type,
            content,
            visibility=visibility,
            ttl_seconds=ttl_seconds,
            cache_class=cache_class,
            purpose=purpose,
            public_item_key=public_item_key,
        )

    async def pin(self, asset_ids, *, lease_seconds=300):
        return await self.__coordinator.pin(asset_ids, lease_seconds=lease_seconds)

    async def unpin(self, pin_id):
        return await self.__coordinator.unpin(pin_id)

    async def stats(
        self, *, visibility: CacheVisibility | None = None
    ) -> ResourceCacheStats:
        return await self.__coordinator.stats(visibility=visibility)

    async def metadata(
        self, asset_id: str, *, visibility: CacheVisibility | None = None
    ) -> ResourceMetadata | None:
        validate_contract(visibility)
        return await self.__coordinator.metadata(asset_id, visibility=visibility)

    async def _collage_snapshot(self, asset_id, visibility):
        return await self.__coordinator.collage_snapshot(asset_id, visibility)

    async def _collage_snapshots(self, references):
        return await self.__coordinator.collage_snapshots(references)

    async def _collage_read(self, snapshot, visibility):
        return await self.__coordinator.collage_read(snapshot, visibility)

    def _collage_source_leases(self, snapshots):
        return self.__coordinator.collage_source_leases(snapshots)

    async def delete(
        self, asset_id: str, *, visibility: CacheVisibility | None = None
    ) -> None:
        validate_contract(visibility)
        return await self.__coordinator.delete(asset_id, visibility=visibility)


ResourceAccessCoordinator = _ResourceAccessCoordinator
ResourceService = ResourceAccessService

__all__ = [
    "ResourceAccessCoordinator",
    "ResourceAccessError",
    "ResourceAccessService",
    "ResourceService",
]
