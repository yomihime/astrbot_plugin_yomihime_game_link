"""Command-scoped login sessions and authorization grants.

This service owns the small state machine around the frozen ``Grant`` and
``LoginSession`` contracts.  It deliberately does not know how a provider
authenticates a user: a provider-specific adapter must verify an exchange and
pass its result to :meth:`complete_login`.

The service never returns a secret, login challenge, account credential, or
provider payload.  A grant is usable only when its current SQLite row is
active and its opaque secret reference can be resolved by the injected
availability check.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from ..core.context_issuer import ContextIssuer, InvalidInvocation
from ..core.contracts.services import (
    Grant,
    GrantStatus,
    LoginSession,
    LoginSessionStatus,
)
from ..core.contracts.storage import GrantReference_validate
from ..core.contracts.validation_boundary import validate_contract
from ..core.ports import (
    AdmissionLease,
    AdmissionPort,
    AuthorizationRepository,
    GrantRevocationCoordinator,
    LoginSessionRepository,
    RevisionConflict,
    ScheduledLease,
    SecretOwner,
    UniqueConstraintViolation,
)
from ..yomihime_game_link_sdk.contexts import InvocationOrigin, InvocationView
from ..yomihime_game_link_sdk.storage import GrantReference, SecretRef
from .identity import (
    InvocationPrincipalResolver,
    PrincipalResolutionDenied,
    PrincipalResolutionUnavailable,
)


class AuthorizationError(RuntimeError):
    """Sanitized base error for authorization state transitions."""

    code: str = "authorization_error"

    def __init__(self, message: str = "authorization operation failed") -> None:
        super().__init__(message)


class AuthorizationPermissionError(PermissionError, AuthorizationError):
    code = "authorization_forbidden"

    def __init__(self, message: str = "authorization operation is not permitted"):
        super().__init__(message)


class AuthorizationConflict(AuthorizationError):
    code = "revision_conflict"

    def __init__(self, message: str = "authorization state changed"):
        super().__init__(message)


class AuthorizationNotFound(AuthorizationError):
    code = "authorization_not_found"

    def __init__(self, message: str = "authorization state was not found"):
        super().__init__(message)


class AuthorizationUnavailable(AuthorizationError):
    code = "authorization_unavailable"

    def __init__(self, message: str = "authorization is unavailable"):
        super().__init__(message)


class LoginSessionExpired(AuthorizationError):
    code = "login_session_expired"

    def __init__(self, message: str = "login session is no longer active"):
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class AuthorizationStatus:
    """A redacted status snapshot suitable for command presentation.

    It intentionally contains no account identifier, secret reference, or
    provider response.  ``grant`` is only a versioned capability reference;
    it is not authority on its own.
    """

    grant: GrantReference | None
    grant_status: GrantStatus | None
    secret_available: bool
    login_status: LoginSessionStatus | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.grant is not None:
            object.__setattr__(self, "grant", GrantReference_validate(self.grant))
        if self.grant_status is not None and not isinstance(
            self.grant_status, GrantStatus
        ):
            raise TypeError("grant status must be a GrantStatus")
        if not isinstance(self.secret_available, bool):
            raise TypeError("secret availability must be a bool")
        if self.login_status is not None and not isinstance(
            self.login_status, LoginSessionStatus
        ):
            raise TypeError("login status must be a LoginSessionStatus")
        if self.reason is not None:
            if type(self.reason) is not str or not self.reason:
                raise ValueError("status reason must be non-empty text")
            if any(ord(char) < 32 for char in self.reason):
                raise ValueError("status reason contains control characters")


class AuthorizationExchange(Protocol):
    """Provider adapter boundary used by the generic callback state machine."""

    async def verify(
        self, session: LoginSession
    ) -> Grant:  # pragma: no cover - protocol declaration
        ...


SecretAvailability = Callable[[Grant], bool | Awaitable[bool]]


def _bounded_text(value: object, field: str) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError(f"{field} must be non-empty text")
    if any(ord(char) < 32 for char in value):
        raise ValueError(f"{field} contains control characters")
    return value


class AuthorizationService:
    """Implement command-only login, grant status, and revocation.

    ``identity_repository``, ``conversation_repository`` and
    ``module_lookup`` are optional host-side checks.  When supplied, they are
    used exactly like the A1 identity service.  The issuer remains mandatory:
    a copied or manually-created ``InvocationView`` is never accepted.
    """

    __slots__ = (
        "_grants",
        "_sessions",
        "_revocation_coordinator",
        "_issuer",
        "_identity_repository",
        "_conversation_repository",
        "_module_lookup",
        "_identity_namespace",
        "_principal_resolver",
        "_secret_store",
        "_secret_available",
        "_exchange_verifier",
        "_player_verifiers",
        "_generations",
        "_current_sessions",
        "_session_conversations",
        "_max_generation_retries",
        "_admission",
        "_now",
    )

    def __init__(
        self,
        grant_store: AuthorizationRepository,
        login_repository: LoginSessionRepository,
        issuer: ContextIssuer,
        *,
        revocation_coordinator: GrantRevocationCoordinator | None = None,
        identity_repository: object | None = None,
        conversation_repository: object | None = None,
        module_lookup: object | None = None,
        identity_namespace: str | None = None,
        principal_resolver: InvocationPrincipalResolver | None = None,
        secret_store: object | None = None,
        secret_available: SecretAvailability | None = None,
        player_verifiers=None,
        exchange_verifier: Callable[..., Grant | Awaitable[Grant]] | None = None,
        max_generation_retries: int = 8,
        admission: AdmissionPort | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._require_port(grant_store, "current_grant", "grant store")
        self._require_port(grant_store, "list_for", "grant store")
        self._require_port(grant_store, "create_grant", "grant store")
        self._require_port(grant_store, "rotate_grant", "grant store")
        self._require_port(grant_store, "revoke_grant", "grant store")
        self._require_port(grant_store, "complete_login", "authorization repository")
        self._require_port(login_repository, "current", "login repository")
        self._require_port(login_repository, "next_generation", "login repository")
        self._require_port(login_repository, "save", "login repository")
        self._require_port(
            login_repository, "expire_pending_on_restart", "login repository"
        )
        if not isinstance(issuer, ContextIssuer):
            raise TypeError("authorization requires a ContextIssuer")
        if revocation_coordinator is None:
            candidate = getattr(grant_store, "revoke_grant_with_invalidation", None)
            if callable(candidate):
                revocation_coordinator = grant_store
        if revocation_coordinator is not None:
            self._require_port(
                revocation_coordinator,
                "revoke_grant_with_invalidation",
                "grant revocation coordinator",
            )
        if identity_repository is not None:
            self._require_port(
                identity_repository, "find_principal", "identity repository"
            )
        if conversation_repository is not None:
            self._require_port(
                conversation_repository, "current", "conversation repository"
            )
        if module_lookup is not None:
            self._require_port(module_lookup, "require_registered", "module lookup")
        if identity_namespace is not None:
            identity_namespace = _bounded_text(identity_namespace, "identity_namespace")
        if principal_resolver is not None and not callable(
            getattr(principal_resolver, "principal_id", None)
        ):
            raise TypeError("principal resolver is not usable")
        if secret_available is not None and not callable(secret_available):
            raise TypeError("secret availability checker is not callable")
        if secret_store is not None and not callable(
            getattr(secret_store, "read", None)
        ):
            raise TypeError("secret store is not usable")
        if exchange_verifier is not None and not callable(exchange_verifier):
            raise TypeError("exchange verifier is not callable")
        if admission is not None and not callable(getattr(admission, "mutation", None)):
            raise TypeError("admission mutation gate is not usable")
        if now is not None and not callable(now):
            raise TypeError("authorization clock is not callable")
        if (
            isinstance(max_generation_retries, bool)
            or not isinstance(max_generation_retries, int)
            or max_generation_retries < 1
        ):
            raise ValueError("max generation retries must be positive")
        self._grants = grant_store
        self._sessions = login_repository
        self._revocation_coordinator = revocation_coordinator
        self._issuer = issuer
        self._identity_repository = identity_repository
        self._conversation_repository = conversation_repository
        self._module_lookup = module_lookup
        self._identity_namespace = identity_namespace
        if principal_resolver is None and identity_repository is not None:
            if identity_namespace is None:
                raise ValueError(
                    "identity namespace is required with identity repository"
                )
            principal_resolver = InvocationPrincipalResolver(
                issuer,
                identity_repository,
                identity_namespace=identity_namespace,
                admission=admission,
            )
        self._principal_resolver = principal_resolver
        self._secret_store = secret_store
        self._secret_available = secret_available
        self._exchange_verifier = exchange_verifier
        self._player_verifiers = dict(player_verifiers or {})
        if self._player_verifiers and exchange_verifier is not None:
            raise ValueError("ambiguous player credential authority")
        self._generations: dict[tuple[str, str, str | None], int] = {}
        self._current_sessions: dict[tuple[str, str, str | None], str] = {}
        self._session_conversations: dict[str, tuple[str, str]] = {}
        self._max_generation_retries = max_generation_retries
        self._admission = admission
        self._now = now or (lambda: datetime.now(UTC))

    def _utc_now(self) -> datetime:
        value = self._now()
        if not isinstance(value, datetime) or value.tzinfo is None:
            raise AuthorizationUnavailable("authorization clock is unavailable")
        return value.astimezone(UTC)

    @staticmethod
    def _require_port(value: object, method: str, label: str) -> None:
        if not callable(getattr(value, method, None)):
            raise TypeError(f"{label} is not usable")

    async def _scope(
        self,
        invocation: InvocationView,
        *,
        allow_derived_command: bool = False,
    ) -> tuple[InvocationView, str, str]:
        validate_contract(invocation)
        try:
            checked = self._issuer.require_adapter(invocation)
        except (InvalidInvocation, TypeError, ValueError):
            raise AuthorizationPermissionError() from None
        if checked.origin is not InvocationOrigin.COMMAND or (
            checked.parent_id is not None and not allow_derived_command
        ):
            raise AuthorizationPermissionError()
        self._check_live(checked)
        if checked.actor_id is None or checked.conversation_id is None:
            raise AuthorizationPermissionError()
        if checked.adapter_id is None:
            raise AuthorizationPermissionError()
        if self._module_lookup is not None:
            try:
                registration = await self._module_lookup.require_registered(
                    checked.module_id
                )
                if getattr(registration, "module_id", None) != checked.module_id:
                    raise AuthorizationUnavailable("module registration is unavailable")
                if getattr(registration, "enabled", True) is False:
                    raise AuthorizationUnavailable("module is unavailable")
            except AuthorizationError:
                raise
            except Exception:
                raise AuthorizationUnavailable(
                    "module registration is unavailable"
                ) from None
        if self._conversation_repository is not None:
            try:
                conversation = await self._conversation_repository.current(
                    checked.adapter_id, checked.conversation_id
                )
                if (
                    conversation is None
                    or conversation.adapter_id != checked.adapter_id
                    or conversation.conversation_id != checked.conversation_id
                ):
                    raise AuthorizationPermissionError()
            except AuthorizationError:
                raise
            except Exception:
                raise AuthorizationUnavailable("conversation is unavailable") from None
        principal_id = checked.actor_id
        if self._principal_resolver is not None:
            try:
                principal_id = await self._principal_resolver.principal_id(checked)
            except PrincipalResolutionDenied:
                raise AuthorizationPermissionError() from None
            except PrincipalResolutionUnavailable:
                raise AuthorizationUnavailable("identity is unavailable") from None
            except Exception:
                raise AuthorizationUnavailable("identity is unavailable") from None
        self._check_live(checked)
        return checked, principal_id, checked.module_id

    def _check_live(self, invocation: InvocationView) -> None:
        validate_contract(invocation)
        try:
            self._issuer.require(invocation)
            if self._admission is not None:
                lease = self._issuer.lease_for(invocation)
                if not isinstance(lease, AdmissionLease):
                    raise ValueError
                self._admission.check(lease)
        except Exception:
            raise AuthorizationPermissionError() from None

    @asynccontextmanager
    async def _mutation(self, owner: str):
        if self._admission is None:
            # Direct construction remains supported for isolated service
            # contracts. Runtime composition always injects its shared gate.
            yield
            return
        async with self._admission.mutation(owner):
            yield

    def _player_verifier(self, source_id):
        if type(source_id) is not str:
            return None
        return self._player_verifiers.get(source_id)

    async def _login_source(self, invocation, source_id):
        if source_id is None and not self._player_verifiers:
            return None
        if source_id is None and len(self._player_verifiers) == 1:
            source_id = next(iter(self._player_verifiers))
        verifier = self._player_verifier(source_id)
        if (
            verifier is None
            or verifier.policy.module_id != invocation.module_id
            or verifier.policy.capability_id != invocation.capability_id
        ):
            raise AuthorizationPermissionError()
        await self._check_player_command(invocation)
        return source_id

    async def _check_player_command(self, invocation):
        from ..yomihime_game_link_sdk.contexts import InvocationConversationKind
        from ..yomihime_game_link_sdk.subscriptions import ConversationKind

        if (
            invocation.origin is not InvocationOrigin.COMMAND
            or invocation.conversation_kind is not InvocationConversationKind.DIRECT
            or invocation.parent_id is not None
            or invocation.grant_id is not None
            or self._conversation_repository is None
        ):
            raise AuthorizationPermissionError()
        room = await self._conversation_repository.current(
            invocation.adapter_id, invocation.conversation_id
        )
        if room is None or room.kind is not ConversationKind.DIRECT:
            raise AuthorizationPermissionError()
        self._check_live(invocation)

    async def _require_no_legacy_player_grant(self, principal_id, module_id, source_id):
        if source_id is None:
            return
        rows = await self._grants.list_for(principal_id, module_id)
        for grant in rows:
            if not isinstance(grant, Grant):
                raise AuthorizationUnavailable("grant authority returned invalid state")
            if (
                grant.principal_id == principal_id
                and grant.module_id == module_id
                and grant.source_id is None
                and grant.status is GrantStatus.ACTIVE
                and (grant.expires_at is None or grant.expires_at > self._utc_now())
            ):
                raise AuthorizationConflict()

    async def begin_login(self, invocation: InvocationView, *, source_id=None) -> str:
        """Start a new login generation and return only its opaque session id."""

        validate_contract(invocation)
        checked, principal_id, module_id = await self._scope(invocation)
        async with self._mutation(f"authorization-login:{module_id}"):
            self._check_live(checked)
            source = await self._login_source(checked, source_id)
            await self._require_no_legacy_player_grant(principal_id, module_id, source)
            self._check_live(checked)
            return await self._begin_login_locked(
                checked, principal_id, module_id, source
            )

    async def _begin_login_locked(
        self, checked: InvocationView, principal_id: str, module_id: str, source_id=None
    ) -> str:
        validate_contract(checked)
        key = (principal_id, module_id, source_id)
        expected = self._generations.get(key, 0)
        for _ in range(self._max_generation_retries):
            try:
                session = await self._sessions.next_generation(
                    principal_id,
                    module_id,
                    expected_generation=expected,
                    **({"source_id": source_id} if source_id is not None else {}),
                )
            except RevisionConflict as error:
                if error.resource != "login_session_generation":
                    raise AuthorizationConflict() from None
                actual = getattr(error, "actual_revision", None)
                if type(actual) is not int or actual < expected:
                    actual = expected + 1
                expected = actual
                continue
            except Exception:
                raise AuthorizationUnavailable("login session is unavailable") from None
            if not isinstance(session, LoginSession):
                raise AuthorizationUnavailable("login session is invalid")
            if (
                session.principal_id != principal_id
                or session.module_id != module_id
                or session.status is not LoginSessionStatus.PENDING
                or session.source_id != source_id
            ):
                raise AuthorizationUnavailable("login session is invalid")
            self._check_live(checked)
            self._generations[key] = session.generation
            self._current_sessions[key] = session.session_id
            self._session_conversations[session.session_id] = (
                checked.adapter_id or "",
                checked.conversation_id or "",
            )
            return session.session_id
        raise AuthorizationConflict()

    async def reopen(self, invocation: InvocationView) -> str:
        """Start a fresh generation; the old callback remains unusable."""

        validate_contract(invocation)
        return await self.begin_login(invocation)

    reopen_login = reopen

    async def restart(self) -> int:
        """Expire unfinished login sessions after a process restart."""

        async with self._mutation("authorization-restart"):
            try:
                count = await self._sessions.expire_pending_on_restart()
            except Exception:
                raise AuthorizationUnavailable(
                    "login session recovery is unavailable"
                ) from None
            if type(count) is not int or count < 0:
                raise AuthorizationUnavailable("login session recovery is invalid")
            self._current_sessions.clear()
            self._session_conversations.clear()
            return count

    recover = restart

    async def _current_grant(
        self, principal_id: str, module_id: str, grant_ref: GrantReference
    ) -> Grant:
        validate_contract(grant_ref)
        try:
            grant = await self._grants.current_grant(grant_ref.grant_id)
        except Exception:
            raise AuthorizationUnavailable("grant authority is unavailable") from None
        if grant is None:
            raise AuthorizationNotFound()
        if (
            grant.principal_id != principal_id
            or grant.module_id != module_id
            or grant.revision != grant_ref.revision
        ):
            raise AuthorizationConflict()
        return grant

    async def _has_secret(self, grant: Grant) -> bool:
        if not isinstance(grant.secret_ref, SecretRef):
            return False
        if self._secret_available is not None:
            try:
                result = self._secret_available(grant)
                result = await result if inspect.isawaitable(result) else result
                return result is True
            except Exception:
                return False
        if self._secret_store is None:
            return False
        try:
            ref = grant.secret_ref
            owner = SecretOwner(
                grant.principal_id, grant.module_id, ref.field, ref.operation_id
            )
            value = await self._secret_store.read(ref, owner=owner)
            return value is not None
        except Exception:
            return False

    async def status_details(
        self, invocation: InvocationView, *, source_id=None
    ) -> AuthorizationStatus:
        """Read current redacted login/grant status for a command invocation."""

        validate_contract(invocation)
        _, principal_id, module_id = await self._scope(invocation)
        verifier = None
        if source_id is not None:
            verifier = self._player_verifier(
                await self._login_source(invocation, source_id)
            )
        try:
            grants = await self._grants.list_for(principal_id, module_id)
        except Exception:
            raise AuthorizationUnavailable("grant authority is unavailable") from None
        matching: list[Grant] = []
        for grant in grants:
            if not isinstance(grant, Grant):
                raise AuthorizationUnavailable("grant authority returned invalid state")
            if grant.principal_id != principal_id or grant.module_id != module_id:
                continue
            if source_id is not None and grant.source_id not in (None, source_id):
                continue
            matching.append(grant)
        login_status: LoginSessionStatus | None = None
        pending_source = source_id
        if pending_source is None and len(self._player_verifiers) == 1:
            pending_source = next(iter(self._player_verifiers))
        session_id = self._current_sessions.get(
            (principal_id, module_id, pending_source)
        )
        if session_id is not None:
            try:
                session = await self._sessions.current(session_id)
            except Exception:
                raise AuthorizationUnavailable("login session is unavailable") from None
            if session is not None:
                login_status = session.status
        now = self._utc_now()
        usable: list[Grant] = []
        for grant in matching:
            if grant.status is not GrantStatus.ACTIVE:
                continue
            if grant.expires_at is not None and grant.expires_at <= now:
                continue
            if verifier is not None:
                ref = grant.secret_ref
                if (
                    ref is None
                    or ref.field != verifier.policy.field
                    or verifier.policy.scope not in grant.scopes
                    or self._secret_store is None
                ):
                    continue
                try:
                    ticket = await self._secret_store.read(
                        ref,
                        owner=SecretOwner(
                            grant.principal_id,
                            grant.module_id,
                            ref.field,
                            ref.operation_id,
                        ),
                    )
                    verifier.grant_claims(grant, ticket.decode("ascii"))
                    if await self._grants.current_grant(grant.grant_id) != grant:
                        continue
                except Exception:
                    continue
                self._check_live(invocation)
                usable.append(grant)
            elif await self._has_secret(grant):
                usable.append(grant)
        # The repository permits one active owner/module grant. If legacy or
        # corrupt data violates that rule, fail closed instead of comparing
        # revisions from unrelated grant IDs.
        if len(usable) != 1:
            return AuthorizationStatus(
                None, None, False, login_status, "not_authorized"
            )
        current = usable[0]
        return AuthorizationStatus(
            validate_contract(GrantReference(current.grant_id, current.revision)),
            GrantStatus.ACTIVE,
            True,
            login_status,
            None,
        )

    async def status(
        self, invocation: InvocationView, *, source_id=None
    ) -> GrantReference | None:
        """Return a current usable grant reference, never its secret."""

        validate_contract(invocation)
        snapshot = await self.status_details(invocation, source_id=source_id)
        return snapshot.grant if snapshot.grant_status is GrantStatus.ACTIVE else None

    async def require_current_grant(self, invocation: InvocationView) -> Grant:
        """Return the actual active grant after identity and secret checks.

        A GrantReference on a view is only a lookup key; this method verifies
        that it still names the authenticated principal's active persisted row
        and that its secret reference is available.
        """

        validate_contract(invocation)
        checked, principal_id, module_id = await self._scope(invocation)
        return await self._require_current_grant_for_scope(
            checked, principal_id, module_id
        )

    async def require_current_derived_grant(self, invocation: InvocationView) -> Grant:
        """Revalidate a grant inherited by an exact COMMAND dependency view.

        This internal binding path is narrower than ordinary command grant
        authorization: only an issuer-owned child view with a live admission
        lease is accepted. ``ContextIssuer.require`` checks its complete live
        parent chain, while the persisted row must belong to this child module
        and principal. Account and subscription entry points continue to use
        the root-only ``_scope`` default.
        """

        validate_contract(invocation)
        checked, principal_id, module_id = await self._scope(
            invocation, allow_derived_command=True
        )
        if checked.parent_id is None:
            raise AuthorizationPermissionError()
        return await self._require_current_grant_for_scope(
            checked, principal_id, module_id
        )

    async def _require_current_grant_for_scope(
        self, checked: InvocationView, principal_id: str, module_id: str
    ) -> Grant:
        validate_contract(checked)
        if checked.grant_id is None or checked.grant_revision is None:
            raise AuthorizationPermissionError()
        try:
            reference = validate_contract(
                GrantReference(checked.grant_id, checked.grant_revision)
            )
        except (TypeError, ValueError):
            raise AuthorizationPermissionError() from None
        grant = await self._current_grant(principal_id, module_id, reference)
        self._check_live(checked)
        if not self._grant_is_current(grant, principal_id, module_id, reference):
            raise AuthorizationPermissionError()

        secret_available = await self._has_secret(grant)
        self._check_live(checked)
        if not secret_available:
            raise AuthorizationPermissionError()

        # Secret resolution may yield while another command revokes, rotates,
        # or expires this row. Re-read durable authority before returning it.
        current = await self._current_grant(principal_id, module_id, reference)
        self._check_live(checked)
        if (
            not self._grant_is_current(current, principal_id, module_id, reference)
            or current.secret_ref != grant.secret_ref
        ):
            raise AuthorizationPermissionError()
        return current

    async def require_player_read_grant(
        self, invocation, *, source_scope, credential_field
    ):
        """Select only the current actor's unique, purpose-bound credential."""
        from ..yomihime_game_link_sdk.contexts import InvocationConversationKind
        from ..yomihime_game_link_sdk.subscriptions import ConversationKind

        checked, principal_id, module_id = await self._scope(invocation)
        if (
            checked.origin is not InvocationOrigin.COMMAND
            or checked.parent_id is not None
            or checked.conversation_kind is not InvocationConversationKind.DIRECT
            or checked.grant_id is not None
            or checked.grant_revision is not None
            or self._conversation_repository is None
        ):
            raise AuthorizationPermissionError()

        async def selected():
            room = await self._conversation_repository.current(
                checked.adapter_id, checked.conversation_id
            )
            if (
                room is None
                or room.kind is not ConversationKind.DIRECT
                or room.adapter_id != checked.adapter_id
                or room.conversation_id != checked.conversation_id
            ):
                raise AuthorizationPermissionError()
            grants = await self._grants.list_for(principal_id, module_id)
            self._check_live(checked)
            rows = [
                row
                for row in grants
                if row.principal_id == principal_id
                and row.module_id == module_id
                and row.status is GrantStatus.ACTIVE
                and (row.expires_at is None or row.expires_at > self._utc_now())
                and source_scope in row.scopes
                and row.secret_ref is not None
                and row.secret_ref.field == credential_field
            ]
            if len(rows) != 1:
                raise AuthorizationPermissionError()
            return rows[0]

        result = await selected()
        if not await self._has_secret(result) or await selected() != result:
            raise AuthorizationPermissionError()
        self._check_live(checked)
        return result

    def _grant_is_current(
        self,
        grant: Grant,
        principal_id: str,
        module_id: str,
        reference: GrantReference,
    ) -> bool:
        validate_contract(reference)
        return (
            grant.grant_id == reference.grant_id
            and grant.revision == reference.revision
            and grant.principal_id == principal_id
            and grant.module_id == module_id
            and grant.status is GrantStatus.ACTIVE
            and (grant.expires_at is None or grant.expires_at > self._utc_now())
        )

    def _check_dependency_views(
        self, parent: InvocationView, child: InvocationView
    ) -> tuple[InvocationView, AdmissionLease, AdmissionLease]:
        """Fence an exact same-module child in a COMMAND invocation chain."""

        validate_contract(parent)
        validate_contract(child)
        try:
            checked_parent = self._issuer.require_adapter(parent)
            checked_child = self._issuer.require_adapter(child)
            if (
                checked_parent.origin is not InvocationOrigin.COMMAND
                or checked_child.origin is not InvocationOrigin.COMMAND
                or checked_child.parent_id != checked_parent.invocation_id
                or checked_parent.module_id != checked_child.module_id
                or checked_parent.module_epoch != checked_child.module_epoch
                or checked_parent.registry_revision != checked_child.registry_revision
                or checked_parent.actor_id != checked_child.actor_id
                or checked_parent.conversation_id != checked_child.conversation_id
                or checked_parent.adapter_id != checked_child.adapter_id
                or checked_parent.grant_id is None
                or checked_parent.grant_revision is None
                or checked_child.grant_id != checked_parent.grant_id
                or checked_child.grant_revision != checked_parent.grant_revision
                or checked_child.capability_id is None
                or checked_parent.subscription_id is not None
                or checked_child.subscription_id is not None
            ):
                raise ValueError
            parent_lease = self._issuer.lease_for(checked_parent)
            child_lease = self._issuer.lease_for(checked_child)
            if (
                not isinstance(parent_lease, AdmissionLease)
                or not isinstance(child_lease, AdmissionLease)
                or self._admission is None
            ):
                raise ValueError
            self._admission.check(parent_lease)
            self._admission.check(child_lease)
            return checked_child, parent_lease, child_lease
        except Exception:
            raise AuthorizationPermissionError() from None

    async def require_dependency_grant(
        self, parent: InvocationView, child: InvocationView
    ) -> Grant:
        """Authorize a declared same-module private child of a COMMAND chain.

        Login, status, and revoke entry points continue to use ``_scope`` with
        its root-only default. Only DependencyInvoker receives this method.
        """

        validate_contract(parent)
        validate_contract(child)
        self._check_dependency_views(parent, child)
        checked, principal_id, module_id = await self._scope(
            parent, allow_derived_command=True
        )
        self._check_dependency_views(checked, child)
        if (
            checked.grant_id is None
            or checked.grant_revision is None
            or child.grant_id != checked.grant_id
            or child.grant_revision != checked.grant_revision
        ):
            raise AuthorizationPermissionError()
        try:
            reference = validate_contract(
                GrantReference(checked.grant_id, checked.grant_revision)
            )
        except (TypeError, ValueError):
            raise AuthorizationPermissionError() from None

        grant = await self._current_grant(principal_id, module_id, reference)
        self._check_dependency_views(checked, child)
        if not self._grant_is_current(grant, principal_id, module_id, reference):
            raise AuthorizationPermissionError()
        secret_available = await self._has_secret(grant)
        self._check_dependency_views(checked, child)
        if not secret_available:
            raise AuthorizationPermissionError()

        current = await self._current_grant(principal_id, module_id, reference)
        self._check_dependency_views(checked, child)
        if (
            not self._grant_is_current(current, principal_id, module_id, reference)
            or current.secret_ref != grant.secret_ref
        ):
            raise AuthorizationPermissionError()
        return current

    def _check_scheduled_live(
        self, invocation: InvocationView, lease: ScheduledLease
    ) -> None:
        """Require the exact active scheduler lease attached by this issuer."""

        validate_contract(invocation)
        try:
            checked = self._issuer.require(invocation)
            if (
                checked.origin is not InvocationOrigin.SCHEDULER
                or checked.parent_id is not None
                or checked.capability_id is not None
                or checked.module_id != lease.module_id
                or checked.module_epoch != lease.module_epoch
                or self._issuer.lease_for(checked) is not lease
                or self._admission is None
            ):
                raise ValueError
            self._admission.check(lease)
        except Exception:
            raise AuthorizationPermissionError() from None

    def _scheduled_grant_is_current(
        self, grant: Grant, invocation: InvocationView, reference: GrantReference
    ) -> bool:
        validate_contract(invocation)
        validate_contract(reference)
        return (
            grant.grant_id == reference.grant_id
            and grant.revision == reference.revision
            and grant.principal_id == invocation.actor_id
            and grant.module_id == invocation.module_id
            and grant.status is GrantStatus.ACTIVE
            and (grant.expires_at is None or grant.expires_at > self._utc_now())
        )

    async def require_scheduled_grant(
        self, invocation: InvocationView, lease: ScheduledLease
    ) -> Grant:
        """Validate a persisted grant carried by an exact scheduler claim.

        Scheduler views have no adapter conversation identity, so they cannot
        use the command identity path. The persisted scheduler execution claim
        and its sidecar lease provide the authority to look up the same
        actor/module/grant tuple. Tool and nested views never enter this path.
        """

        validate_contract(invocation)
        if not isinstance(lease, ScheduledLease):
            raise AuthorizationPermissionError()
        self._check_scheduled_live(invocation, lease)
        if (
            invocation.actor_id is None
            or invocation.grant_id is None
            or invocation.grant_revision is None
        ):
            raise AuthorizationPermissionError()
        try:
            reference = validate_contract(
                GrantReference(invocation.grant_id, invocation.grant_revision)
            )
        except (TypeError, ValueError):
            raise AuthorizationPermissionError() from None

        # Check the lease after every awaited authority boundary. A grant
        # reference on the InvocationView is only a lookup key, never proof.
        grant = await self._current_grant(
            invocation.actor_id, invocation.module_id, reference
        )
        self._check_scheduled_live(invocation, lease)
        if not self._scheduled_grant_is_current(grant, invocation, reference):
            raise AuthorizationPermissionError()
        secret_available = await self._has_secret(grant)
        self._check_scheduled_live(invocation, lease)
        if not secret_available:
            raise AuthorizationPermissionError()

        # Secret resolution can yield. Re-read the durable row and fence the
        # exact lease again so revocation/rotation during that await fails.
        current = await self._current_grant(
            invocation.actor_id, invocation.module_id, reference
        )
        self._check_scheduled_live(invocation, lease)
        if (
            not self._scheduled_grant_is_current(current, invocation, reference)
            or current.secret_ref != grant.secret_ref
        ):
            raise AuthorizationPermissionError()
        return current

    async def _verify_exchange(self, session: LoginSession, exchange: object) -> Grant:
        verifier = (
            self._player_verifier(session.source_id)
            if session.source_id is not None
            else self._exchange_verifier
        )
        if verifier is None:
            raise AuthorizationPermissionError("authorization exchange is unverified")
        else:
            try:
                result = verifier(session, exchange)
            except Exception:
                raise AuthorizationPermissionError(
                    "authorization exchange is unverified"
                ) from None
        try:
            result = await result if inspect.isawaitable(result) else result
        except Exception:
            raise AuthorizationPermissionError(
                "authorization exchange is unverified"
            ) from None
        if not isinstance(result, Grant):
            raise AuthorizationPermissionError("authorization exchange is unverified")
        return result

    async def resolve_player_reference(
        self, invocation, source_id, *, account_id, kind, input_sha256
    ):
        """Read a pre-authorized private reference from this owner's signed login."""
        from .player_issuer import BoundPlayerIssuer
        from .player_references import resolve_reference

        verifier = self._player_verifier(source_id)
        if not isinstance(verifier, BoundPlayerIssuer) or self._secret_store is None:
            raise AuthorizationPermissionError()
        policy = verifier.policy
        if (
            type(source_id) is not str
            or source_id != policy.source_id
            or invocation.module_id != policy.module_id
            or invocation.capability_id != policy.capability_id
            or getattr(policy.delivery, "issuer_references", False) is not True
        ):
            raise AuthorizationPermissionError()

        async def current():
            return await self.require_player_read_grant(
                invocation, source_scope=policy.scope, credential_field=policy.field
            )

        grant = await current()
        ref = grant.secret_ref
        token = await self._secret_store.read(
            ref,
            owner=SecretOwner(
                grant.principal_id, policy.module_id, policy.field, ref.operation_id
            ),
        )
        if type(token) is not bytes or await current() != grant:
            raise AuthorizationPermissionError()
        try:
            return resolve_reference(
                verifier.grant_claims(grant, token.decode("ascii")),
                account_id,
                kind,
                input_sha256,
            )
        except Exception:
            raise AuthorizationPermissionError() from None

    async def exchange_player_reference(
        self,
        invocation,
        source_id,
        *,
        account_id,
        kind,
        input_sha256,
        fields=False,
        device=False,
        profile_id=None,
    ):
        from .player_live_exchange import exchange

        return await exchange(
            self,
            invocation,
            source_id,
            account_id=account_id,
            kind=kind,
            input_sha256=input_sha256,
            fields=fields,
            device=device,
            profile_id=profile_id,
        )

    def player_query_for_grant(self, policy, grant, token, **target):
        """Host-only projection from the same verifier used for player login."""
        from .player_issuer import BoundPlayerIssuer

        verifier = self._player_verifier(policy.source_id)
        if not isinstance(verifier, BoundPlayerIssuer) or verifier.policy != policy:
            raise AuthorizationPermissionError()
        try:
            return verifier.grant_query(grant, token, **target)
        except Exception:
            raise AuthorizationPermissionError() from None

    async def player_material_for_grant(
        self, policy, grant, token, path, query, expected, check
    ):
        from ..yomihime_game_link_sdk.errors import SourceHttpError
        from .player_delivery import obtain_material
        from .player_issuer import BoundPlayerIssuer

        verifier = self._player_verifier(policy.source_id)
        if not isinstance(verifier, BoundPlayerIssuer) or verifier.policy != policy:
            raise SourceHttpError("credentials_unavailable")
        try:
            return await obtain_material(
                verifier.config,
                grant,
                token,
                path,
                query,
                expected,
                check,
                enrolled=lambda: verifier.grant_claims(grant, token)[
                    "credential_sha256"
                ],
            )
        except Exception:
            raise SourceHttpError("credentials_unavailable") from None

    async def confirm_player_login(self, invocation, session_id, confirmation):
        """Complete only a host-registered player issuer's direct root command."""
        from .player_issuer import BoundPlayerIssuer

        checked, principal, module = await self._scope(invocation)
        await self._check_player_command(checked)
        if type(session_id) is not str or not 1 <= len(session_id) <= 256:
            raise AuthorizationPermissionError()
        session = await self._sessions.current(session_id)
        if (
            session is None
            or session.principal_id != principal
            or session.module_id != module
        ):
            raise AuthorizationPermissionError()
        verifier = self._player_verifier(session.source_id)
        if (
            not isinstance(verifier, BoundPlayerIssuer)
            or module != verifier.policy.module_id
            or checked.capability_id != verifier.policy.capability_id
        ):
            raise AuthorizationPermissionError()
        async with self._mutation(f"authorization-complete:{module}"):
            staged = []

            async def before_commit():
                check, _, _ = await self._scope(checked)
                await self._check_player_command(check)

            try:
                return await self._complete_login_locked(
                    checked,
                    session_id,
                    confirmation,
                    staged=staged,
                    before_commit=before_commit,
                )
            except BaseException as failure:
                for grant in staged:
                    ref = grant.secret_ref
                    await verifier.recover_failed_attempt(
                        SecretOwner(
                            grant.principal_id,
                            grant.module_id,
                            ref.field,
                            ref.operation_id,
                        ),
                        failure,
                    )
                raise

    async def complete_login(
        self,
        invocation: InvocationView,
        session_id: str,
        exchange: object,
        *,
        generation: int | None = None,
    ) -> GrantReference:
        validate_contract(invocation)
        checked, _, module_id = await self._scope(invocation)
        async with self._mutation(f"authorization-complete:{module_id}"):
            self._check_live(checked)
            return await self._complete_login_locked(
                checked, session_id, exchange, generation=generation
            )

    async def _complete_login_locked(
        self,
        invocation: InvocationView,
        session_id: str,
        exchange: object,
        *,
        generation: int | None = None,
        staged=None,
        before_commit=None,
    ) -> GrantReference:
        """Commit a verified exchange only for the current login generation."""

        validate_contract(invocation)
        checked, principal_id, module_id = await self._scope(invocation)
        try:
            session_id = _bounded_text(session_id, "session_id")
        except ValueError:
            raise AuthorizationNotFound() from None
        try:
            session = await self._sessions.current(session_id)
        except Exception:
            raise AuthorizationUnavailable("login session is unavailable") from None
        if (
            session is None
            or session.principal_id != principal_id
            or session.module_id != module_id
            or session.status is not LoginSessionStatus.PENDING
            or session.expires_at <= self._utc_now()
            or (generation is not None and generation != session.generation)
        ):
            raise LoginSessionExpired()
        key = (principal_id, module_id, session.source_id)
        if (
            self._current_sessions.get(key) != session.session_id
            or self._generations.get(key) != session.generation
        ):
            # Persisted PENDING rows from another runtime are not callbacks
            # for this runtime's current login flow.
            raise LoginSessionExpired()
        conversation = self._session_conversations.get(session.session_id)
        if conversation is not None and conversation != (
            checked.adapter_id,
            checked.conversation_id,
        ):
            raise AuthorizationPermissionError()
        await self._require_no_legacy_player_grant(
            principal_id, module_id, session.source_id
        )
        self._check_live(checked)
        grant = await self._verify_exchange(session, exchange)
        if staged is not None:
            staged.append(grant)
        if (
            grant.principal_id != principal_id
            or grant.module_id != module_id
            or grant.source_id != session.source_id
            or grant.status is not GrantStatus.ACTIVE
            or not await self._has_secret(grant)
        ):
            raise AuthorizationUnavailable("authorization exchange is unavailable")
        existing: Grant | None
        try:
            existing = await self._grants.current_grant(grant.grant_id)
        except Exception:
            raise AuthorizationUnavailable("grant authority is unavailable") from None
        completed = LoginSession(
            session.session_id,
            session.principal_id,
            session.module_id,
            session.generation,
            LoginSessionStatus.COMPLETED,
            session.expires_at,
            session.source_id,
        )
        expected_grant_revision: int | None = None
        expired_owner = None
        if existing is not None and (
            existing.principal_id != principal_id
            or existing.module_id != module_id
            or existing.source_id != grant.source_id
        ):
            raise AuthorizationConflict()

        if existing is not None and existing.status is GrantStatus.ACTIVE:
            expected_grant_revision = existing.revision
            grant = Grant(
                grant.grant_id,
                existing.revision + 1,
                grant.principal_id,
                grant.module_id,
                grant.account_id,
                grant.scopes,
                grant.secret_ref,
                grant.status,
                grant.expires_at,
                grant.source_id,
            )
        else:
            # The unique account row also survives revocation and natural expiry.
            try:
                owner_grants = await self._grants.list_for(principal_id, module_id)
            except Exception:
                raise AuthorizationUnavailable(
                    "grant authority is unavailable"
                ) from None
            if any(not isinstance(item, Grant) for item in owner_grants):
                raise AuthorizationUnavailable("grant authority returned invalid state")
            account_rows = [
                item
                for item in owner_grants
                if item.principal_id == principal_id
                and item.module_id == module_id
                and item.account_id == grant.account_id
                and item.source_id == grant.source_id
            ]
            if len(account_rows) > 1:
                raise AuthorizationConflict()
            account_row = account_rows[0] if account_rows else None
            if (
                account_row is not None
                and session.source_id is not None
                and account_row.status in (GrantStatus.ACTIVE, GrantStatus.EXPIRED)
                and account_row.expires_at is not None
                and account_row.expires_at <= self._utc_now()
                and staged is not None
            ):
                verifier = self._player_verifier(session.source_id)
                expired_owner = await verifier.expired_predecessor(
                    account_row, self._utc_now()
                )
                if expired_owner is None:
                    raise AuthorizationConflict()
            if account_row is not None and (
                account_row.status is GrantStatus.REVOKED or expired_owner is not None
            ):
                if existing is not None and existing.grant_id != account_row.grant_id:
                    raise AuthorizationConflict()
                expected_grant_revision = account_row.revision
                grant = Grant(
                    account_row.grant_id,
                    account_row.revision + 1,
                    grant.principal_id,
                    grant.module_id,
                    grant.account_id,
                    grant.scopes,
                    grant.secret_ref,
                    grant.status,
                    grant.expires_at,
                    grant.source_id,
                )
            elif existing is not None:
                raise AuthorizationConflict()
        if before_commit is not None:
            await before_commit()
        try:
            persisted_session, persisted = await self._grants.complete_login(
                completed,
                grant,
                expected_generation=session.generation,
                expected_grant_revision=expected_grant_revision,
                **(
                    {"expired_predecessor": account_row.secret_ref}
                    if expired_owner is not None
                    else {}
                ),
            )
        except RevisionConflict:
            raise AuthorizationConflict() from None
        except UniqueConstraintViolation:
            raise AuthorizationConflict() from None
        except AuthorizationError:
            raise
        except Exception:
            raise AuthorizationUnavailable(
                "authorization could not be committed"
            ) from None
        if (
            not isinstance(persisted_session, LoginSession)
            or persisted_session.session_id != session.session_id
            or persisted_session.generation != session.generation
            or persisted_session.source_id != session.source_id
            or persisted_session.status is not LoginSessionStatus.COMPLETED
            or not isinstance(persisted, Grant)
            or persisted.source_id != session.source_id
            or persisted.status is not GrantStatus.ACTIVE
            or persisted.principal_id != principal_id
            or persisted.module_id != module_id
        ):
            raise AuthorizationUnavailable(
                "authorization repository returned invalid state"
            )
        if self._generations.get(key, session.generation) <= session.generation:
            self._generations[key] = session.generation
            self._current_sessions[key] = session.session_id
            self._session_conversations[session.session_id] = (
                checked.adapter_id or "",
                checked.conversation_id or "",
            )
        if expired_owner is not None:
            await verifier.recover_failed_attempt(
                expired_owner, ValueError("superseded expired login")
            )
        return validate_contract(GrantReference(persisted.grant_id, persisted.revision))

    complete = complete_login
    confirm = complete_login

    async def revoke(self, invocation: InvocationView, grant: GrantReference) -> None:
        validate_contract(invocation)
        validate_contract(grant)
        checked, _, module_id = await self._scope(invocation)
        async with self._mutation(f"authorization-revoke:{module_id}"):
            self._check_live(checked)
            await self._revoke_locked(checked, grant)

    async def _revoke_locked(
        self, invocation: InvocationView, grant: GrantReference
    ) -> None:
        """CAS-revoke a user-owned grant and invalidate private data."""

        validate_contract(invocation)
        validate_contract(grant)
        _, principal_id, module_id = await self._scope(invocation)
        try:
            grant = GrantReference_validate(grant)
        except (TypeError, ValueError):
            raise AuthorizationPermissionError() from None
        current = await self._current_grant(principal_id, module_id, grant)
        if current.status is GrantStatus.REVOKED:
            raise AuthorizationConflict()
        coordinator = self._revocation_coordinator
        if coordinator is None:
            raise AuthorizationUnavailable("atomic grant revocation is unavailable")
        try:
            revoked = await coordinator.revoke_grant_with_invalidation(
                current, expected_revision=grant.revision
            )
        except RevisionConflict:
            raise AuthorizationConflict() from None
        except Exception:
            raise AuthorizationUnavailable("grant revocation is unavailable") from None
        if (
            not isinstance(revoked, Grant)
            or revoked.status is not GrantStatus.REVOKED
            or revoked.grant_id != current.grant_id
            or revoked.principal_id != current.principal_id
            or revoked.module_id != current.module_id
            or revoked.revision != current.revision + 1
        ):
            raise AuthorizationUnavailable("grant authority returned invalid state")
        key = (principal_id, module_id, current.source_id)
        session_id = self._current_sessions.pop(key, None)
        if session_id is not None:
            self._session_conversations.pop(session_id, None)


AuthorizationServiceImpl = AuthorizationService
AccountAuthorizationService = AuthorizationService

__all__ = [
    "AccountAuthorizationService",
    "AuthorizationConflict",
    "AuthorizationError",
    "AuthorizationExchange",
    "AuthorizationNotFound",
    "AuthorizationPermissionError",
    "AuthorizationService",
    "AuthorizationServiceImpl",
    "AuthorizationStatus",
    "AuthorizationUnavailable",
    "LoginSessionExpired",
]
