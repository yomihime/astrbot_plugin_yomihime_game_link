from __future__ import annotations

from collections.abc import Awaitable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from types import MappingProxyType
from typing import Protocol, runtime_checkable

from .contexts import CommandInput, InvocationView, MessageContext
from .declarations import CapabilityReference
from .jobs import JobHandler, JobOperations
from .results import CapabilityResult, CommandReply
from .storage import (
    CacheEntry,
    CacheLookup,
    CacheQuery,
    CacheVisibility,
    GrantReference,
    JsonObject,
    OwnerScope,
    RecordCollection,
    ResourceMetadata,
    SecretMetadata,
)
from .storage import JsonValue as JsonValue
from .subscriptions import (
    Collector,
    PublicEventComposer,
    PublicEventProjector,
    SubscriptionEvaluator,
    SubscriptionRequest,
    SubscriptionView,
)


@dataclass(frozen=True, slots=True)
class ConfigSnapshot:
    revision: int
    values: JsonObject
    secret_metadata: tuple[SecretMetadata, ...] = ()
    target: "ConfigTarget | None" = None

    def __post_init__(self) -> None:
        if isinstance(self.values, Mapping):
            object.__setattr__(self, "values", MappingProxyType(dict(self.values)))
        if self.secret_metadata is not None:
            object.__setattr__(self, "secret_metadata", tuple(self.secret_metadata))


@dataclass(frozen=True, slots=True)
class ResolvedIdentity:
    identity_id: str
    provider: str
    subject: str
    principal_id: str | None = None


@dataclass(frozen=True, slots=True)
class ConfigTarget:
    principal_id: str
    module_id: str


@dataclass(frozen=True, slots=True)
class BindingView:
    binding_id: str
    revision: int
    identity: ResolvedIdentity
    is_default: bool


@dataclass(frozen=True, slots=True)
class HttpRequest:
    source_id: str
    path: str
    method: str = "GET"
    query: tuple[tuple[str, str], ...] = ()
    body: bytes | None = None
    headers: Mapping[str, str] | None = None

    def __post_init__(self) -> None:
        if self.query is not None:
            object.__setattr__(self, "query", tuple(self.query))
        if isinstance(self.headers, Mapping):
            object.__setattr__(self, "headers", MappingProxyType(dict(self.headers)))


@dataclass(frozen=True, slots=True)
class PlayerReferenceField:
    """Opaque issuer reference restricted to its signed field purpose and format."""

    purpose: str
    version: int
    reference: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class PlayerDeviceResult:
    """Private metadata from one issuer-confirmed device operation."""

    code: int
    fingerprint: str = field(repr=False)
    device_id: str = field(repr=False)
    seed_id: str = field(repr=False)
    seed_time: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class PlayerExchangeFieldsResult:
    """One confirmed, atomic set of issuer-private references."""

    code: int
    fields: tuple[PlayerReferenceField, ...] = ()
    account_alias: str | None = field(default=None, repr=False)
    profile_json: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class PlayerExchangeResult:
    """Issuer-confirmed outcome of one account exchange."""

    code: int
    reference: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class PlayerReadExpectation:
    """Compare-only identity of the original credential and optional game role."""

    account_id: str | None = field(repr=False)
    credential_sha256: str = field(repr=False)
    role_id: str | None = field(default=None, repr=False)
    region: str | None = field(default=None, repr=False)
    form_choice: str | None = field(default=None, repr=False)
    application_sha256: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status_code: int
    headers: Mapping[str, str]
    body: bytes
    final_url: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.headers, Mapping):
            object.__setattr__(self, "headers", MappingProxyType(dict(self.headers)))


@dataclass(frozen=True, slots=True)
class ResourceReference:
    asset_id: str
    media_type: str
    scope: OwnerScope


class ResourceCacheClass(str, Enum):
    DEFAULT = "default"
    RAW = "raw"
    DERIVED = "derived"
    OUTPUT = "output"


@dataclass(frozen=True, slots=True)
class ResourceCacheStats:
    """Managed binary cache usage in the invocation-selected partition."""

    bytes: int
    items: int
    max_bytes: int
    max_items: int
    evictions: int


class ConfigView(Protocol):
    async def current(self) -> ConfigSnapshot: ...


class IdentityResolver(Protocol):
    async def default_identity(
        self, invocation: InvocationView
    ) -> ResolvedIdentity | None: ...


class AccountOperations(Protocol):
    """Command-authorized account operations; the issuer validates provenance."""

    async def status(
        self, invocation: InvocationView, *, source_id: str | None = None
    ) -> GrantReference | None: ...

    async def begin_login(
        self, invocation: InvocationView, *, source_id: str | None = None
    ) -> str: ...

    async def confirm_player_login(
        self, invocation: InvocationView, session_id: str, confirmation: str
    ) -> GrantReference: ...

    async def bind(
        self, invocation: InvocationView, identity: ResolvedIdentity
    ) -> BindingView: ...

    async def bindings(self, invocation: InvocationView) -> tuple[BindingView, ...]: ...

    async def unbind(
        self, invocation: InvocationView, binding_id: str, *, expected_revision: int
    ) -> None: ...

    async def revoke(
        self, invocation: InvocationView, grant: GrantReference
    ) -> None: ...


class SubscriptionOperations(Protocol):
    """Module-facing subscription operations.

    Implementations must validate the exact B03 issuer object and require
    COMMAND origin before every operation. InvocationView.origin is not proof
    on its own, and internal or Tool invocation cannot promote authority.
    Executable create_request/revise_request use collector command input.
    Creation omits ID/revision; Core generates both. Repeated creates can make
    distinct subscriptions sharing a collection job unless creation_key is set.
    creation_key atomically reuses an active subscription for this trusted owner,
    full route, type and collection. Cancelled generations are never reused.
    Revision requires ID/revision and current CAS. cancel is revision-checked
    and removes this association while preserving other subscribers' jobs/data.
    SubscriptionView is matcher-facing and has no collector command data.
    A paused owner with fresh current proof may list/revise/cancel, not create;
    old issued contexts and service handles cannot survive module exit.
    """

    async def create_request(
        self, invocation: InvocationView, request: SubscriptionRequest
    ) -> SubscriptionView: ...

    async def revise_request(
        self, invocation: InvocationView, request: SubscriptionRequest
    ) -> SubscriptionView: ...

    async def list_current(
        self, invocation: InvocationView
    ) -> tuple[SubscriptionView, ...]: ...

    async def cancel(
        self,
        invocation: InvocationView,
        subscription_id: str,
        *,
        expected_revision: int,
    ) -> None: ...


class ModuleRecords(Protocol):
    """Returns a collection pre-bound to the invocation's authorized scope."""

    async def collection(self, name: str) -> RecordCollection: ...


class CacheAccess(Protocol):
    """Invocation-bound cache; Core derives the current owner's partition.

    lookup preserves HIT/MISS/EXPIRED/REJECTED. Only HIT carries an entry.
    Current authorization, invocation, deadline and service failures raise;
    cancellation propagates. They are never cache misses.
    """

    async def get(self, key: str) -> CacheEntry | None:
        """Default-partition lookup projection: full HIT entry or nonhit None.

        Preserves key, payload, expiry and revision; discards the distinction
        between MISS, EXPIRED and stored-row REJECTED. Does not catch errors.
        """
        ...

    async def lookup(self, request: CacheQuery) -> CacheLookup:
        """Canonical query with optional visibility, never an owner/proof selector."""
        ...

    async def put(
        self,
        key: str,
        payload: JsonObject,
        *,
        ttl_seconds: float,
        visibility: CacheVisibility | None = None,
    ) -> CacheEntry: ...


@dataclass(frozen=True, slots=True)
class HttpBudgetStatus:
    source_id: str
    requests_per_hour: int | None
    used: int
    remaining: int | None
    next_available_at: datetime | None = None


class SourceHttp(Protocol):
    async def exchange_player_device(
        self, source_id: str, *, account_id: str, stage: str, input_sha256: str
    ) -> PlayerDeviceResult:
        """Request one authorized register, login or save operation."""
        ...

    async def exchange_player_fields(
        self,
        source_id: str,
        *,
        account_id: str,
        kind: str,
        input_sha256: str,
        profile_id: str | None = None,
    ) -> PlayerExchangeFieldsResult:
        """Receive only the result shape selected by the host's granted issuer policy."""
        ...

    async def exchange_player_reference(
        self, source_id: str, *, account_id: str, kind: str, input_sha256: str
    ) -> PlayerExchangeResult:
        """Call the configured consenting issuer, comparing only an input fingerprint."""
        ...

    async def resolve_player_reference(
        self, source_id: str, *, account_id: str, kind: str, input_sha256: str
    ) -> str:
        """Resolve a digest-bound private account reference attested at owner login."""
        ...

    async def fetch(self, request: HttpRequest) -> HttpResponse: ...

    async def fetch_player(
        self, request: HttpRequest, *, expected: PlayerReadExpectation | None = None
    ) -> HttpResponse: ...

    async def can_reuse_player_read(
        self, request: HttpRequest, *, expected: PlayerReadExpectation
    ) -> bool:
        """Recheck a completed fixed GET without issuing a network request.

        Pass the original request instance and its expectation. Only the same
        private caller, route, capability and installed generation may reuse a
        result. Missing or expired receipts are cache misses. Revocation is an
        error. No response or wire credentials are retained by this check.
        """
        ...

    async def budget(self, source_id: str) -> HttpBudgetStatus:
        """Shared local rolling-hour wire-attempt budget, excluding cache hits."""
        ...


class ResourceAccess(Protocol):
    """Register declared content in the scope bound by InvocationServiceBinder."""

    async def register(
        self, asset_id: str, media_type: str, content: bytes
    ) -> ResourceReference: ...

    async def store(
        self,
        media_type: str,
        content: bytes,
        *,
        visibility: CacheVisibility | None = None,
        ttl_seconds: float | None = None,
        cache_class: ResourceCacheClass = ResourceCacheClass.DEFAULT,
    ) -> ResourceReference:
        """Allocate/reuse an opaque reference to bounded persistent bytes."""
        ...

    async def read(
        self, asset_id: str, *, visibility: CacheVisibility | None = None
    ) -> bytes: ...

    async def metadata(
        self, asset_id: str, *, visibility: CacheVisibility | None = None
    ) -> ResourceMetadata | None: ...

    async def stats(
        self, *, visibility: CacheVisibility | None = None
    ) -> ResourceCacheStats: ...

    async def pin(self, asset_ids: tuple[str, ...], *, lease_seconds: int = 300) -> str:
        """Protect current-authorized bytes for a bounded run; no new read rights."""
        ...

    async def unpin(self, pin_id: str) -> None: ...


@dataclass(frozen=True, slots=True)
class CallerCapability:
    """Issuer-bound identity of the capability making a dependency call.

    This is descriptive data.  A trusted binder issues and retains the exact
    object on a capability-bound DependencyInvoker; modules receive neither an
    issuer nor a caller argument with which to select another identity.
    """

    module_id: str
    capability_id: str
    registry_revision: int
    module_epoch: int


class DependencyInvoker(Protocol):
    """Invoker bound by the host to one issuer-created caller capability."""

    @property
    def caller_capability(self) -> CallerCapability: ...

    async def invoke(
        self,
        invocation: InvocationView,
        capability: str | CapabilityReference,
        parameters: JsonObject,
    ) -> "CapabilityResult": ...


class TaskScope(Protocol):
    @property
    def deadline_monotonic(self) -> float | None: ...

    def create_task(self, work: Awaitable[object], *, name: str) -> None: ...


@dataclass(frozen=True, slots=True)
class ModuleServices:
    config: ConfigView
    identities: IdentityResolver
    accounts: AccountOperations
    subscriptions: SubscriptionOperations
    scopes: "InvocationServiceBinder"


class NotificationStatus(str, Enum):
    """Adapter dispatch status. UNKNOWN must never trigger automatic replay."""

    ACCEPTED = "accepted"
    REJECTED = "rejected"
    UNKNOWN = "unknown"


class NotificationChannel(Protocol):
    """A revocable channel for one consenting conversation and module run.

    It carries no account, source, storage, member lookup or scheduling rights.
    Expires on revocation, module exit, adapter replacement or the host time limit.
    """

    @property
    def active(self) -> bool: ...

    async def send(self, reply: CommandReply) -> NotificationStatus:
        """Submit ordered notifications. No command quote or sender mention."""
        ...

    def close(self) -> None:
        """Stop admitting notifications on this channel."""
        ...


class MessageAccess(Protocol):
    """Read the current invocation's message without exposing host objects."""

    async def read(self) -> MessageContext: ...

    async def command_input(self) -> CommandInput:
        """Read the command's sender facts and non-text segments in input order.

        Only available inside a live, verified public or direct owner command.
        Quoted bodies, local paths and arbitrary group membership are excluded.
        A reply to ask() carries its own input in the returned context.
        """
        ...

    async def request_notifications(self) -> NotificationChannel | None:
        """Ask through Core's own consent prompt on this command.

        Requires an owner command in private or a public command by the
        current group's administrator. Decline or timeout returns None.
        A module cannot supply an address or answer its own prompt.
        """
        ...

    async def send_reply(self, reply: CommandReply) -> NotificationStatus:
        """Send an intermediate reply to this command's own conversation.

        Shares the eight intermediate turns with ask(). No recipient can be
        supplied. Stop on an unknown outcome without replaying the message.
        """
        ...

    async def ask(
        self, prompt: str | CommandReply, *, timeout: float = 60
    ) -> MessageContext | None:
        """Ask the current command sender, returning None on reply timeout.

        Public commands can prompt in the current conversation. Owner commands
        require a private chat. Each of at most eight turns stays bound to the
        same sender, bot and conversation within the command's deadline.
        """
        ...


class DiagnosticAccess(Protocol):
    """Emit only declared, trusted-policy-selected events for this invocation.

    Identity and trace are derived by Core. Ordinary sink failures or limits
    drop diagnostics; authority, expiry and cancellation failures propagate.
    """

    async def emit(self, event_id: str, payload: JsonObject) -> None: ...


class InvocationServices(Protocol):
    """Scope-sensitive handles bound by the core to one issued invocation."""

    @property
    def invocation(self) -> InvocationView: ...

    @property
    def message(self) -> MessageAccess: ...

    @property
    def diagnostics(self) -> DiagnosticAccess: ...

    @property
    def records(self) -> ModuleRecords: ...

    @property
    def cache(self) -> CacheAccess: ...

    @property
    def http(self) -> SourceHttp: ...

    @property
    def resources(self) -> ResourceAccess: ...

    @property
    def dependencies(self) -> DependencyInvoker: ...

    @property
    def tasks(self) -> TaskScope: ...

    @property
    def jobs(self) -> JobOperations: ...


class InvocationServiceBinder(Protocol):
    async def bind(self, invocation: InvocationView) -> InvocationServices: ...


@runtime_checkable
class CapabilityHandler(Protocol):
    async def invoke(
        self, context: InvocationView, parameters: JsonObject
    ) -> "CapabilityResult": ...


@dataclass(frozen=True, slots=True)
class ModuleHandlers:
    capabilities: Mapping[str, CapabilityHandler]
    collectors: Mapping[str, "Collector"]
    evaluators: Mapping[str, "SubscriptionEvaluator"]
    event_composers: Mapping[str, PublicEventComposer] = field(default_factory=dict)
    event_projectors: Mapping[str, PublicEventProjector] = field(default_factory=dict)
    jobs: Mapping[str, JobHandler] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("event_projectors", "jobs"):
            value = getattr(self, name)
            if isinstance(value, Mapping):
                object.__setattr__(self, name, MappingProxyType(dict(value)))
        if isinstance(self.capabilities, Mapping):
            object.__setattr__(
                self, "capabilities", MappingProxyType(dict(self.capabilities))
            )
        if isinstance(self.collectors, Mapping):
            object.__setattr__(
                self, "collectors", MappingProxyType(dict(self.collectors))
            )
        if isinstance(self.event_composers, Mapping):
            object.__setattr__(
                self, "event_composers", MappingProxyType(dict(self.event_composers))
            )
        if isinstance(self.evaluators, Mapping):
            object.__setattr__(
                self, "evaluators", MappingProxyType(dict(self.evaluators))
            )


class HealthStatus(str, Enum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class CapabilityHealth:
    status: HealthStatus
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class HealthReport:
    capabilities: Mapping[str, CapabilityHealth]

    def __post_init__(self) -> None:
        if isinstance(self.capabilities, Mapping):
            object.__setattr__(
                self, "capabilities", MappingProxyType(dict(self.capabilities))
            )


@runtime_checkable
class ModuleInstance(Protocol):
    def handlers(self) -> ModuleHandlers: ...

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def check_health(self) -> HealthReport: ...


@runtime_checkable
class ModuleFactory(Protocol):
    """Factory ABI v1: one async ``create`` call with Core-issued services.

    Implementations are resolved only after static manifest validation and
    package-root containment checks. A factory receives no host object, admin
    authority, filesystem root, or unrestricted service container.
    """

    async def create(self, services: ModuleServices) -> ModuleInstance: ...
