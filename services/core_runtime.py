"""Host-independent composition root for one Yomihime runtime."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from math import isfinite
from pathlib import Path
from time import monotonic
from types import MappingProxyType
from typing import Protocol
from uuid import uuid4

from ..core.admission import CapabilityUnavailable
from ..core.context_issuer import ContextIssuer
from ..core.contracts.administration import (
    AdminAuthorizationDenied,
    AdminOperation,
    ManagementRecoveryProjection,
)
from ..core.contracts.contexts import valid_bot_self_id
from ..core.contracts.subscriptions import CadenceConfiguration
from ..core.contracts.validation_boundary import validate_contract
from ..core.handler_dispatch import HandlerDispatch
from ..core.health import HealthResolver
from ..core.invocation import Gateway
from ..core.lifecycle import LifecycleController
from ..core.policy import supports_public_read_only, tool_allowed
from ..core.ports import (
    AdmissionLease,
    PublicWebProofValidator,
    SubscriptionGateBinding,
    SubscriptionGateState,
)
from ..core.public_errors import public_boundary
from ..core.registry import RegisteredModule, Registry
from ..extensions.discovery import DiscoveredPackage
from ..extensions.loader import ExtensionCandidate
from ..extensions.source_snapshot import PackageProvenance
from ..infrastructure.files import LocalSafeFileStore
from ..infrastructure.key_provider import SecretKeyUnavailable
from ..infrastructure.managed_key_file import ManagedKeyFileError
from ..infrastructure.managed_key_manager import ManagedKeyConflict, ManagedKeyManager
from ..infrastructure.secret_store import SecretCodec, SQLiteSecretStore
from ..infrastructure.sqlite.database import SQLiteDatabase
from ..infrastructure.sqlite.repositories import SQLiteRepositories
from ..infrastructure.sqlite.repositories_admin_credentials import (
    SQLiteAdminCredentialRepository,
)
from ..infrastructure.sqlite.repositories_config import SQLiteConfigRepository
from ..infrastructure.sqlite.repositories_output import SQLiteRootOutputRepository
from ..infrastructure.sqlite.repositories_runtime import SQLiteModuleRuntimeRepository
from ..infrastructure.sync_diagnostics import SyncDiagnostics
from ..presentation.bitmap_worker import render_bitmap
from ..yomihime_game_link_sdk.contexts import (
    InvocationConversationKind,
    InvocationOrigin,
    InvocationView,
    MessageContext,
)
from ..yomihime_game_link_sdk.declarations import (
    CapabilityEffect,
    CommandDescriptor,
    ModuleManifest,
    PrivacyFloor,
    ToolDescriptor,
)
from ..yomihime_game_link_sdk.display import DisplayLimits, DisplayRenderer, Privacy
from ..yomihime_game_link_sdk.errors import AccessDenied, InvalidInvocation
from ..yomihime_game_link_sdk.results import CapabilityResult, ResultStatus
from ..yomihime_game_link_sdk.services import CapabilityHealth, ConfigTarget
from ..yomihime_game_link_sdk.storage import GrantReference, OwnershipKind
from ..yomihime_game_link_sdk.subscriptions import (
    ConversationKind,
    ConversationRef,
    ScheduleTrigger,
)
from .admin_authorization import AdminAuthorizationService, ContextValidator
from .admin_facade import AdminFacade
from .admin_operations import (
    AdminOperationsService,
    AdminStartupFailure,
)
from .b04_runtime import B04Repositories, SQLiteResourceVisibilityProbe
from .configuration.defaults import ThemeSettingsView
from .delivery import DeliveryService
from .diagnostics import DiagnosticStore
from .extension_runtime import (
    ExtensionRestoreFailure,
    ExtensionRuntime,
    FactorySourcePort,
)
from .identity import (
    InvocationPrincipalResolver,
    TrustedIngressPrincipalProvisioner,
    TrustedRoutePublisher,
)
from .module_catalog import project_module_catalog
from .module_services import (
    ModuleServicesFactory,
    RegistryRegistrationLookup,
    _freeze_host_config_snapshots,
)
from .module_storage import ModuleStorageRouter
from .nightly_gc import MaintenanceFailureLog, NightlyGC
from .output import (
    CommandHeadingProjector,
    LifecycleApprovedSendScheduler,
    OutputResult,
    OutputService,
    OutputStatus,
    _require_public_fact_resources,
)
from .owner_authority import OwnerRouteProofAuthority
from .player_source import PlayerReadPolicy
from .runtime_effect_gate import EffectRejected
from .scheduler import (
    ExecutionClaimProofRegistry,
    RescheduleConfiguration,
    SchedulerQuotas,
    SharedCollectionScheduler,
)
from .source_credentials import SourceCredentialPolicy
from .subscriptions import SubscriptionOperationsService

_LOG = logging.getLogger(__name__)
_CACHE_MAINTENANCE_INTERVAL = 60

DEFAULT_CADENCE_CONFIGURATION = CadenceConfiguration(
    (60.0, 300.0, 900.0, 3600.0, 21600.0, 43200.0, 86400.0)
)
DEFAULT_CADENCE_REVISION = 1
DEFAULT_SCHEDULER_QUOTAS = SchedulerQuotas(4, 2, 2, 20, 10.0, 1.0, 30)
DEFAULT_RESCHEDULE_CONFIGURATION = RescheduleConfiguration(120.0, 0.05, 0.1, 0.0)
_MODULE_IDENTIFIER = re.compile(r"[a-z][a-z0-9_]*(?:[.-][a-z0-9_]+)*\Z")


class RuntimeStorageLease:
    """Internal own-runtime drain receipt; NOT an OfflineSourceLease."""

    def __init__(self, core, generation):
        self._core = core
        self._generation = generation
        self._active = True

    def assert_current(self):
        core = self._core
        if (
            not self._active
            or core._storage_lease is not self
            or core._storage_generation != self._generation
            or core._accepting
            or core._closed
        ):
            raise RuntimeError("storage quiesce lease is stale")

    def __reduce__(self):
        raise TypeError("runtime authority cannot be serialized")


class HostIngressValidator(Protocol):
    def __call__(
        self, origin: InvocationOrigin, ingress: "HostIngress"
    ) -> bool | Awaitable[bool]: ...


@dataclass(frozen=True, slots=True)
class TrustedSubscriptionGate:
    """Immutable host-composition declaration from one sealed bundle scan."""

    manifest: ModuleManifest
    field: str
    manifest_sha256: bytes


@dataclass(frozen=True, slots=True)
class HostIngress:
    """Explicit host request facts plus opaque evidence checked by the host."""

    adapter_id: str
    actor_id: str
    conversation_id: str
    delivery_route: str
    conversation_kind: ConversationKind
    evidence: object
    grant_reference: GrantReference | None = None
    message_text: str | None = field(default=None, repr=False)
    message_correlation: str | None = field(default=None, repr=False)
    bot_self_id: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        validate_contract(
            ConversationRef(
                self.adapter_id,
                self.conversation_kind,
                self.conversation_id,
                self.delivery_route,
            )
        )
        if type(self.actor_id) is not str or not self.actor_id.strip():
            raise ValueError("host actor identity is required")
        if self.evidence is None:
            raise ValueError("host ingress evidence is required")
        if self.bot_self_id is not None and not valid_bot_self_id(self.bot_self_id):
            raise ValueError("host receiver identity is invalid")
        if self.grant_reference is not None and not isinstance(
            self.grant_reference, GrantReference
        ):
            raise TypeError("grant_reference must be a GrantReference")


@dataclass(frozen=True, slots=True)
class _ValidatedHostIngress:
    authority: object
    ingress: HostIngress
    origin: InvocationOrigin
    facts: tuple = field(repr=False)


class _HostIngressAuthority:
    """Trusted composition's shared receiver, also used by CoreRuntime.

    No SDK service can validate/register ingress. The owned acceptance object
    binds one exact ingress to its receiving authority; message DTOs grant
    nothing, and every use still checks the live synchronous source predicate.
    """

    def __init__(self, validator, message_current_validator, require_accepting):
        self.__validator = validator
        self.__current = message_current_validator
        self.__accepting = require_accepting
        self.__seal = object()

    @staticmethod
    def _facts(ingress):
        if type(ingress) is not HostIngress:
            raise InvalidInvocation()
        # Re-run the receiving contract even for objects mutated after init.
        HostIngress.__post_init__(ingress)
        validate_contract(ingress.grant_reference)
        return (
            ingress.adapter_id,
            ingress.actor_id,
            ingress.conversation_id,
            ingress.delivery_route,
            ingress.conversation_kind,
            ingress.message_text,
            ingress.message_correlation,
            ingress.bot_self_id,
        )

    @public_boundary("proof")
    def _source_current(self, origin, ingress):
        self.__accepting()
        self._facts(ingress)
        predicate = self.__current
        if not callable(predicate) or inspect.iscoroutinefunction(predicate):
            raise InvalidInvocation()
        # Bound validators must belong to the same trusted composition. A
        # different Host cannot certify the receipt accepted by this receiver.
        owner = getattr(self.__validator, "__self__", None)
        if owner is not getattr(predicate, "__self__", None):
            raise InvalidInvocation()
        current = predicate(origin, ingress)
        if inspect.isawaitable(current):
            if inspect.iscoroutine(current):
                current.close()
            raise InvalidInvocation()
        if current is not True:
            raise AccessDenied("source_revoked")
        return True

    @public_boundary("proof")
    async def validate(self, origin, ingress):
        validate_contract(origin)
        self.__accepting()
        facts = self._facts(ingress)
        if origin is not InvocationOrigin.COMMAND and ingress.bot_self_id is not None:
            raise InvalidInvocation()
        if origin is InvocationOrigin.LLM_TOOL:
            if ingress.grant_reference is not None:
                raise InvalidInvocation()
            validate_contract(
                MessageContext(ingress.message_text, ingress.message_correlation)
            )
        elif (
            ingress.message_text is not None or ingress.message_correlation is not None
        ):
            raise InvalidInvocation()
        accepted = self.__validator(origin, ingress)
        if inspect.isawaitable(accepted):
            accepted = await accepted
        if accepted is not True:
            raise AccessDenied()
        self.__accepting()
        if self._facts(ingress) != facts:
            raise InvalidInvocation()
        if origin is InvocationOrigin.LLM_TOOL:
            self._source_current(origin, ingress)
        return _ValidatedHostIngress(self.__seal, ingress, origin, facts)

    @public_boundary("proof")
    def attach_message(self, issuer, view, accepted):
        self.__accepting()
        if (
            type(accepted) is not _ValidatedHostIngress
            or accepted.authority is not self.__seal
            or accepted.origin is not InvocationOrigin.LLM_TOOL
        ):
            raise InvalidInvocation()
        ingress = accepted.ingress
        if self._facts(ingress) != accepted.facts:
            raise InvalidInvocation()
        issuer.require(view)
        lease = issuer.lease_for(view)
        if (
            view.origin is not InvocationOrigin.LLM_TOOL
            or view.parent_id is not None
            or view.actor_id != ingress.actor_id
            or view.conversation_id != ingress.conversation_id
            or view.adapter_id != ingress.adapter_id
            or not isinstance(lease, AdmissionLease)
            or lease.invocation_id != view.invocation_id
            or lease.module_id != view.module_id
            or lease.module_epoch != view.module_epoch
            or lease.capability_id != view.capability_id
        ):
            raise InvalidInvocation()
        self._source_current(accepted.origin, ingress)

        async def source_check():
            self.__accepting()
            if self._facts(ingress) != accepted.facts:
                raise InvalidInvocation()
            result = self.__validator(accepted.origin, ingress)
            return await result if inspect.isawaitable(result) else result

        def source_current():
            if self._facts(ingress) != accepted.facts:
                raise InvalidInvocation()
            return self._source_current(accepted.origin, ingress)

        issuer._attach_message(
            view,
            text=ingress.message_text,
            correlation=ingress.message_correlation,
            source_check=source_check,
            source_current=source_current,
        )


@dataclass(frozen=True, slots=True)
class CoreInvocationOutcome:
    result: object
    output: object


class HostIngressUnavailable(RuntimeError):
    """Known capability refusal before any handler or output dispatch began.

    Only the admission call in trusted Host ingress creates this signal. It is
    not a failure classification for arbitrary exceptions after dispatch.
    """

    def __init__(self):
        super().__init__("module_unavailable")


@dataclass(frozen=True, slots=True)
class CoreRuntimeFailure:
    component: str
    key: str
    reason_code: str


@dataclass(frozen=True, slots=True)
class CoreStartupReport:
    migration_version: int
    expired_pending_logins: int
    recovered_root_outputs: int
    recovered_delivery_events: int
    recovered_digest_envelopes: int
    file_recovery_items: tuple[str, ...]
    config_failures: tuple[AdminStartupFailure, ...]
    module_statuses: tuple[object, ...]
    extension_failures: tuple[ExtensionRestoreFailure, ...]


class CoreRuntimeCleanupPending(RuntimeError):
    """Shutdown did not reach quiet; owner resources remain available to retry."""

    code = "cleanup_pending"

    def __init__(self, component: str) -> None:
        self.component = component
        super().__init__(f"CoreRuntime cleanup remains pending: {component}")


@dataclass(frozen=True, slots=True)
class DeploymentCadencePolicy:
    """Selected deployment cadence with a stable positive configuration revision."""

    configuration: CadenceConfiguration = DEFAULT_CADENCE_CONFIGURATION
    revision: int = DEFAULT_CADENCE_REVISION

    def __post_init__(self) -> None:
        if not isinstance(self.configuration, CadenceConfiguration):
            raise TypeError("configuration must be CadenceConfiguration")
        if type(self.revision) is not int or self.revision < 1:
            raise ValueError("cadence revision must be positive")

    def resolve(self, module_id: str, schedule) -> tuple[float, int]:
        del module_id
        minimum = float(schedule.minimum_interval_seconds)
        requested = float(
            schedule.default_interval_seconds
            if schedule.default_interval_seconds is not None
            else minimum
        )
        target = max(minimum, requested)
        available = tuple(
            value for value in self.configuration.allowed_seconds if value >= target
        )
        if not available:
            raise ValueError("no configured cadence satisfies the module schedule")
        return self.configuration.validate_target(available[0]), self.revision


class _CoreConversationResolver:
    def __init__(self, issuer: ContextIssuer, conversations) -> None:
        self._issuer = issuer
        self._conversations = conversations

    async def resolve(self, invocation: InvocationView) -> ConversationRef | None:
        validate_contract(invocation)
        self._issuer.require(invocation)
        if invocation.adapter_id is None or invocation.conversation_id is None:
            return None
        current = await self._conversations.current(
            invocation.adapter_id, invocation.conversation_id
        )
        if (
            current is None
            or current.adapter_id != invocation.adapter_id
            or current.conversation_id != invocation.conversation_id
        ):
            return None
        return current


class _CorePersistedRouteResolver:
    def __init__(self, conversations) -> None:
        self._conversations = conversations

    async def resolve_current(
        self, owner_id: str, persisted_recipient: ConversationRef
    ) -> ConversationRef | None:
        validate_contract(persisted_recipient)
        del owner_id
        current = await self._conversations.current(
            persisted_recipient.adapter_id, persisted_recipient.conversation_id
        )
        return current if current == persisted_recipient else None

    async def resolve_private(
        self, owner_id: str, persisted_recipient: ConversationRef
    ) -> ConversationRef | None:
        validate_contract(persisted_recipient)
        current = await self.resolve_current(owner_id, persisted_recipient)
        if current is None or current.kind is not ConversationKind.DIRECT:
            return None
        return current


class CoreRuntime:
    """Compose and own every host-independent service for one runtime instance."""

    def __init__(
        self,
        *,
        database: SQLiteDatabase | str | Path,
        extension_root: str | Path,
        file_root: str | Path,
        secret_root: str | Path,
        secret_codec: SecretCodec | None,
        managed_key_manager: ManagedKeyManager | None = None,
        http_transport: object,
        renderer: DisplayRenderer,
        display_limits: DisplayLimits,
        message_port,
        admin_context_validator: ContextValidator,
        host_ingress_validator: HostIngressValidator,
        host_message_current_validator: Callable[[InvocationOrigin, HostIngress], bool]
        | None = None,
        command_heading_projector: CommandHeadingProjector | None = None,
        command_error_messages=None,
        command_card_renderer=None,
        command_card_resource_reader=None,
        config_principal_id: str,
        identity_namespace: str,
        trusted_bundled_defaults: Mapping[str, tuple[str, ...]] | None = None,
        trusted_bundled_manifests: Mapping[str, ModuleManifest] | None = None,
        trusted_external_timeout_manifests: Mapping[str, ModuleManifest] | None = None,
        trusted_subscription_gates: Mapping[str, TrustedSubscriptionGate] | None = None,
        configured_public_subscriptions=None,
        module_host_config_snapshots: Mapping[str, Mapping[str, object]] | None = None,
        public_web_validator: PublicWebProofValidator | None = None,
        public_web_capabilities: frozenset[tuple[str, str]] = frozenset(),
        capability_timeouts: Mapping[tuple[str, str], float] | None = None,
        collector_timeouts: Mapping[tuple[str, str], float] | None = None,
        source_credential_policies: Sequence[SourceCredentialPolicy] = (),
        player_read_policies: Sequence[PlayerReadPolicy] = (),
        player_issuers=(),
        managed_source_credentials=(),
        commentary_port=None,
        analysis_port=None,
        factory_source: FactorySourcePort | None = None,
        extension_scanner=None,
        source_health: Callable[[str, str], Awaitable[CapabilityHealth]] | None = None,
        utc_clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic_clock: Callable[[], float] = monotonic,
        cadence_configuration: CadenceConfiguration = DEFAULT_CADENCE_CONFIGURATION,
        cadence_revision: int = DEFAULT_CADENCE_REVISION,
        scheduler_quotas: SchedulerQuotas = DEFAULT_SCHEDULER_QUOTAS,
        reschedule_configuration: RescheduleConfiguration = DEFAULT_RESCHEDULE_CONFIGURATION,
        max_subscriptions_per_owner: int = 100,
        handler_timeout: float = 30.0,
        command_timeout: float = 90.0,
        send_timeout: float = 30.0,
        claim_lease: timedelta = timedelta(minutes=2),
        pump_interval: float = 5.0,
        cleanup_timeout: float = 5.0,
        module_config_validators: Mapping[str, Mapping[str, object]] | None = None,
        ordinary_config_resources=None,
        managed_module_owners=(),
        owner_cleanup=None,
        diagnostic_policies=None,
        diagnostics=None,
        sync_failure_sink=None,
        sync_trace_sink=None,
        sync_trace_enabled=None,
        pump_logger: logging.Logger | None = None,
        legacy_config_policies=(),
    ) -> None:
        validate_contract(renderer)
        validate_contract(display_limits)
        validate_contract(trusted_bundled_manifests)
        validate_contract(trusted_external_timeout_manifests)
        validate_contract(source_health)
        if not isinstance(database, SQLiteDatabase):
            database = SQLiteDatabase(database)
        if type(config_principal_id) is not str or not config_principal_id.strip():
            raise ValueError("config_principal_id is required")
        if type(identity_namespace) is not str or not identity_namespace.strip():
            raise ValueError("identity_namespace is required")
        bundled_defaults = _normalize_bundled_defaults(trusted_bundled_defaults)
        bundled_manifests = _normalize_bundled_manifests(trusted_bundled_manifests)
        # External declarations validate reviewed timeout targets only. They
        # never join bundled startup defaults, registration or web deployment.
        external_timeout_manifests = _normalize_bundled_manifests(
            trusted_external_timeout_manifests
        )
        if set(external_timeout_manifests).intersection(
            set(bundled_manifests) | set(bundled_defaults)
        ):
            raise ValueError("external timeout owners overlap trusted bundled owners")
        from ..core.invocation_budget import (
            InvocationBudgetPolicy,
            freeze_execution_timeouts,
        )

        capability_timeouts = freeze_execution_timeouts(
            capability_timeouts,
            targets={
                (owner, item.capability_id)
                for owner, manifest in bundled_manifests.items()
                for item in manifest.capabilities
            }
            | {
                (owner, item.capability_id)
                for owner, manifest in external_timeout_manifests.items()
                for item in manifest.capabilities
                if supports_public_read_only(item)
                and InvocationOrigin.WEB_PUBLIC in item.effective_origins
            },
        )
        collector_timeouts = freeze_execution_timeouts(
            collector_timeouts,
            targets={
                (owner, item.collector_id)
                for owner, manifest in bundled_manifests.items()
                for item in manifest.schedules
            },
        )
        self._budget_policy = InvocationBudgetPolicy(
            command_timeout, capability_timeouts
        )
        subscription_gates = _normalize_subscription_gates(
            trusted_subscription_gates, bundled_manifests
        )
        gate_fields = MappingProxyType(
            {
                validate_contract(ConfigTarget(config_principal_id, module_id)): (
                    gate.field,
                )
                for module_id, gate in subscription_gates.items()
            }
        )
        host_config_snapshots = _freeze_host_config_snapshots(
            module_host_config_snapshots
        )
        for name, callback in (
            ("admin_context_validator", admin_context_validator),
            ("host_ingress_validator", host_ingress_validator),
            ("utc_clock", utc_clock),
            ("monotonic_clock", monotonic_clock),
        ):
            if not callable(callback):
                raise TypeError(f"{name} must be callable")
        if source_health is not None and not callable(source_health):
            raise TypeError("source_health must be callable")
        if command_card_resource_reader is not None and not callable(
            command_card_resource_reader
        ):
            raise TypeError("command_card_resource_reader must be callable")
        self._command_card_resource_reader = command_card_resource_reader
        if not isinstance(display_limits, DisplayLimits):
            raise TypeError("display_limits must be DisplayLimits")
        if not callable(getattr(renderer, "render", None)):
            raise TypeError("renderer must implement DisplayRenderer")
        if not callable(getattr(message_port, "send", None)):
            raise TypeError("message_port must implement MessagePort")
        _positive_finite(handler_timeout, "handler_timeout")
        _positive_finite(send_timeout, "send_timeout")
        _positive_finite(pump_interval, "pump_interval")
        _positive_finite(cleanup_timeout, "cleanup_timeout")
        if not isinstance(claim_lease, timedelta) or claim_lease <= timedelta(0):
            raise ValueError("claim_lease must be positive")
        if (
            type(max_subscriptions_per_owner) is not int
            or max_subscriptions_per_owner < 1
        ):
            raise ValueError("max_subscriptions_per_owner must be positive")
        cadence_policy = DeploymentCadencePolicy(
            cadence_configuration, cadence_revision
        )

        self.database = database
        self.managed_keys = managed_key_manager
        self._legacy_config_policies = tuple(legacy_config_policies)
        self.module_host_config_snapshots = host_config_snapshots
        self.extension_root = Path(extension_root)
        self._trusted_bundled_defaults = bundled_defaults
        self._trusted_bundled_manifests = bundled_manifests
        self._trusted_subscription_gates = subscription_gates
        self._declared_subscription_gate_specs = {}
        self._config_principal_id = config_principal_id
        self.module_storage = ModuleStorageRouter(Path(file_root).parent / "modules")
        self.file_store = LocalSafeFileStore(
            Path(file_root).parent, legacy_root=file_root
        )
        self.secret_store = SQLiteSecretStore(
            database, secret_root, codec=secret_codec, key_manager=managed_key_manager
        )
        self.registry = Registry()
        self.issuer = ContextIssuer(
            clock=monotonic_clock,
            public_web_validator=public_web_validator,
            public_web_capabilities=public_web_capabilities,
        )
        self.execution_claim_proofs = ExecutionClaimProofRegistry(now=utc_clock)
        lookup = RegistryRegistrationLookup(self.registry)
        self.repositories = SQLiteRepositories(
            database,
            lookup,
            file_store=self.file_store,
            secret_store=self.secret_store,
            subscription_gate_fields=gate_fields,
            config_clock=utc_clock,
        )
        execution_gate_bindings = MappingProxyType(
            {
                module_id: SubscriptionGateBinding(
                    validate_contract(ConfigTarget(config_principal_id, module_id)),
                    gate.field,
                    *module_id.split("/", 1),
                )
                for module_id, gate in subscription_gates.items()
            }
        )
        self.b04_repositories = B04Repositories(
            database,
            utc_clock=utc_clock,
            subscription_gate_bindings=execution_gate_bindings,
        )
        from .configured_subscriptions import ConfiguredPublicSubscriptions

        self._configured_public_subscriptions = ConfiguredPublicSubscriptions(
            self, config_principal_id, configured_public_subscriptions or {}
        )
        self.config_repository: SQLiteConfigRepository = self.repositories.config
        self.runtime_repository = SQLiteModuleRuntimeRepository(database)
        self.admin_credential_repository = SQLiteAdminCredentialRepository(database)

        async def load_config(module_id: str):
            return await self.config_repository.current(
                validate_contract(ConfigTarget(config_principal_id, module_id))
            )

        self.health_resolver = HealthResolver(
            config_snapshot=load_config, source_health=source_health
        )
        self.lifecycle = LifecycleController(
            self.registry,
            issuer=self.issuer,
            clock=monotonic_clock,
            utc_clock=utc_clock,
            capability_health_query=self.health_resolver.query,
            execution_claim_prover=self.execution_claim_proofs,
        )
        self.health_resolver.bind_runtime(self.lifecycle, self.lifecycle.admission)
        self.principal_resolver = InvocationPrincipalResolver(
            self.issuer,
            self.repositories.identities,
            identity_namespace=identity_namespace,
            admission=self.lifecycle.admission,
        )
        self._ingress_principal_provisioner = TrustedIngressPrincipalProvisioner(
            self.repositories.identities,
            identity_namespace=identity_namespace,
        )
        self._conversation_resolver = _CoreConversationResolver(
            self.issuer, self.repositories.conversations
        )
        self.owner_authority = OwnerRouteProofAuthority(
            self.issuer,
            self.lifecycle.admission,
            self.principal_resolver,
            self._conversation_resolver,
        )
        self._persisted_routes = _CorePersistedRouteResolver(
            self.repositories.conversations
        )
        self.subscription_operations = SubscriptionOperationsService(
            issuer=self.issuer,
            admission=self.lifecycle.admission,
            registry=self.registry,
            resolver=self._conversation_resolver,
            cadence=cadence_policy,
            subscriptions=self.b04_repositories.subscriptions,
            lifecycle=self.b04_repositories.lifecycle,
            jobs=self.b04_repositories.jobs,
            scheduler=self.b04_repositories.scheduler,
            digest_windows=self.b04_repositories.windows,
            grants=self.repositories.authorization,
            principal_resolver=self.principal_resolver,
            owner_authority=self.owner_authority,
            now=utc_clock,
            max_subscriptions_per_owner=max_subscriptions_per_owner,
        )
        # Build exactly one ModuleServicesFactory with the shared B04 service.
        self.theme_settings = ThemeSettingsView(
            self.config_repository,
            self.lifecycle.admission,
            principal_id=config_principal_id,
        )
        self.sync_diagnostics = SyncDiagnostics(
            warning_sink=sync_failure_sink,
            trace_sink=sync_trace_sink,
            trace_enabled=sync_trace_enabled,
        )
        self.diagnostics = diagnostics if diagnostics is not None else DiagnosticStore()
        self.module_services = ModuleServicesFactory(
            self.registry,
            self.issuer,
            self.lifecycle,
            self.repositories,
            http_transport,
            config_principal_id=config_principal_id,
            identity_namespace=identity_namespace,
            subscriptions=self.subscription_operations,
            principal_resolver=self.principal_resolver,
            owner_authority=self.owner_authority,
            source_credential_policies=source_credential_policies,
            player_read_policies=player_read_policies,
            player_issuers=player_issuers,
            clock=monotonic_clock,
            utc_clock=utc_clock,
            module_host_config_snapshots=host_config_snapshots,
            diagnostic_policies=diagnostic_policies,
            diagnostics=self.diagnostics,
            legacy_config_policies=legacy_config_policies,
            module_config_validators=module_config_validators,
            storage_router=self.module_storage,
        )
        self.send_scheduler = LifecycleApprovedSendScheduler(self.lifecycle)
        self.root_output_repository = SQLiteRootOutputRepository(database)
        self.resource_visibility = SQLiteResourceVisibilityProbe(database)
        self._command_ingresses = {}
        self._command_message_port = message_port
        self.output = OutputService(
            analysis_port=analysis_port,
            issuer=self.issuer,
            admission=self.lifecycle.admission,
            send_scheduler=self.send_scheduler,
            registry=self.registry,
            renderer=renderer,
            command_heading_projector=command_heading_projector,
            command_error_messages=command_error_messages,
            command_card_renderer=command_card_renderer,
            command_theme_settings=self.theme_settings.current,
            command_card_logo=self._command_card_logo,
            command_sender=(
                self._send_command
                if callable(getattr(message_port, "send_command", None))
                else None
            ),
            command_preparer=(
                self._prepare_command_image
                if callable(getattr(message_port, "prepare_command", None))
                else None
            ),
            collage_scope_binder=lambda invocation: self.module_services.for_module(
                invocation.module_id
            ).scopes.bind(invocation),
            limits=display_limits,
            conversations=self._conversation_resolver,
            message_port=message_port,
            deliveries=self.b04_repositories.deliveries,
            grants=self.repositories.authorization,
            subscriptions=self.b04_repositories.subscriptions,
            root_outputs=self.root_output_repository,
            resource_visibility=self.resource_visibility,
            principal_resolver=self.principal_resolver,
            owner_authority=self.owner_authority,
            claim_lease=claim_lease,
            send_timeout=send_timeout,
            now=utc_clock,
        )
        from .jobs import JobsService

        handler_dispatch = HandlerDispatch()
        self.jobs = JobsService(
            dispatch=handler_dispatch,
            database=database,
            registry=self.registry,
            issuer=self.issuer,
            lifecycle=self.lifecycle,
            identities=self.repositories.identities,
            principal_resolver=self.principal_resolver,
            identity_namespace=identity_namespace,
            bind_services=lambda invocation: self.module_services.for_module(
                invocation.module_id
            ).scopes.bind(invocation),
            resource_repository=self.repositories.resources,
            render_document=self._render_job_document,
        )
        self.module_services.set_jobs(self.jobs)
        self._subscription_card_renderer = command_card_renderer
        self.delivery = DeliveryService(
            public_card_renderer=self._render_public_subscription_card,
            commentary_port=commentary_port,
            deliveries=self.b04_repositories.deliveries,
            subscriptions=self.b04_repositories.subscriptions,
            grants=self.repositories.authorization,
            windows=self.b04_repositories.windows,
            registry=self.registry,
            admission=self.lifecycle.admission,
            send_scheduler=self.send_scheduler,
            routes=self._persisted_routes,
            renderer=renderer,
            message_port=message_port,
            limits=display_limits,
            now=utc_clock,
            claim_lease=claim_lease,
            send_timeout=send_timeout,
            retry_at=lambda _event, completed: completed + timedelta(minutes=5),
        )

        async def background_config_for(module):
            target = ConfigTarget(config_principal_id, module.module_id)
            snapshot = await self.config_repository.current_initialized(target)
            return (
                snapshot
                if snapshot is not None
                else await self.config_repository.current(target)
            )

        self.scheduler = SharedCollectionScheduler(
            dispatch=handler_dispatch,
            diagnostics=self.sync_diagnostics,
            collector_timeouts=collector_timeouts,
            registry=self.registry,
            issuer=self.issuer,
            lifecycle=self.lifecycle,
            admission=self.lifecycle.admission,
            execution_claim_proofs=self.execution_claim_proofs,
            binder_for=lambda module_id: (
                self.module_services.for_module(module_id).scopes
            ),
            repository=self.b04_repositories.scheduler,
            subscriptions=self.b04_repositories.subscriptions,
            job_links=self.b04_repositories.jobs,
            digest_windows=self.b04_repositories.windows,
            grant_store=self.repositories.authorization,
            routes=self._persisted_routes,
            evaluation_preparer=self.subscription_operations,
            cadence=cadence_policy.configuration,
            reschedule=reschedule_configuration,
            quotas=scheduler_quotas,
            now=utc_clock,
            monotonic_clock=monotonic_clock,
            background_config_for=background_config_for,
        )
        self.admin_authorization = AdminAuthorizationService(
            self.admin_credential_repository,
            admission=self.lifecycle.admission,
            context_validator=admin_context_validator,
        )

        async def validate_set_enabled(grant) -> None:
            from ..core.contracts.administration import AdminOperation

            await self.admin_authorization.validate_generation(
                grant, operation=AdminOperation.SET_ENABLED
            )

        if factory_source is None:
            try:
                from ..extensions.factory_resolver import FilesystemFactorySource
            except ImportError:
                raise RuntimeError(
                    "E source resolver is not available; inject a FactorySourcePort"
                ) from None
            factory_source = FilesystemFactorySource()
        self.extension_runtime = ExtensionRuntime(
            self.extension_root,
            registry=self.registry,
            lifecycle=self.lifecycle,
            authorization=self.admin_authorization,
            validate_admin_grant=validate_set_enabled,
            runtime_repository=self.runtime_repository,
            module_services=self.module_services,
            health_resolver=self.health_resolver,
            factory_source=factory_source,
            **({"scanner": extension_scanner} if extension_scanner is not None else {}),
            cleanup_timeout=cleanup_timeout,
        )
        self.admin_operations = AdminOperationsService(
            authorization=self.admin_authorization,
            extension_runtime=self.extension_runtime,
            registry=self.registry,
            lifecycle=self.lifecycle,
            health_resolver=self.health_resolver,
            database=database,
            config_repository=self.config_repository,
            module_config_validators=module_config_validators,
            secret_store=self.secret_store,
            managed_key_manager=managed_key_manager,
            config_principal_id=config_principal_id,
            subscription_gate_fields=gate_fields,
            managed_source_credentials=managed_source_credentials,
            ordinary_config_resources=ordinary_config_resources,
            managed_module_owners=managed_module_owners,
            owner_cleanup=owner_cleanup,
            legacy_config_copy_policies=legacy_config_policies,
        )
        self.admin_facade = AdminFacade(self.admin_operations, self.admin_authorization)
        self.gateway = Gateway(
            self.registry,
            self.issuer,
            dispatch=handler_dispatch,
            diagnostics=self.sync_diagnostics,
            admission=self.lifecycle.admission,
            lifecycle=self.lifecycle,
            private_authorizer=self.module_services.authorize_private,
            owner_authority=self.owner_authority,
            handler_timeout=handler_timeout,
            budget_policy=self._budget_policy,
            clock=monotonic_clock,
            public_fact_guard=lambda facts: _require_public_fact_resources(
                facts, self.resource_visibility
            ),
        )
        self.trusted_route_publisher = TrustedRoutePublisher(
            self.repositories.conversations, self.lifecycle.admission
        )
        self._host_ingress_validator = host_ingress_validator
        self._host_ingress_authority = _HostIngressAuthority(
            host_ingress_validator,
            host_message_current_validator,
            self._require_accepting_ingress,
        )
        self._utc_clock = utc_clock
        self._monotonic_clock = monotonic_clock
        self._handler_timeout = float(handler_timeout)
        self._send_timeout = float(send_timeout)
        self._pump_interval = float(pump_interval)
        self._cleanup_timeout = float(cleanup_timeout)
        self._started = False
        self._management_ready = False
        self._configuration_blocked = False
        self._starting = False
        self._accepting = False
        self._closing = False
        self._closed = False
        self._cleanup_pending = False
        self._pump_task: asyncio.Task[None] | None = None
        self._jobs_cleanup_task: asyncio.Task[bool] | None = None
        self._host_flights: set[asyncio.Task[object]] = set()
        self._pump_failures: tuple[CoreRuntimeFailure, ...] = ()
        self._pump_stage = "idle"
        self._pump_logger = pump_logger if pump_logger is not None else _LOG
        self._pump_failure = None
        self._pump_last_success_at = None
        self._pump_last_scan = None
        self._startup_report: CoreStartupReport | None = None
        self._close_lock = asyncio.Lock()
        self._startup_done = asyncio.Event()
        self._startup_done.set()
        self._storage_runtime_id = uuid4().hex
        self._storage_generation = 1
        self._storage_lease = None
        self._storage_quiesce_lock = asyncio.Lock()

    @property
    def started(self) -> bool:
        return self._started

    @property
    def management_available(self):
        return self._management_ready and not (
            self._closed or self._closing or self._cleanup_pending
        )

    @property
    def configuration_blocked(self):
        return self.management_available and self._configuration_blocked

    @property
    def accepting(self) -> bool:
        return self._accepting

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def cleanup_pending(self) -> bool:
        return self._cleanup_pending

    @property
    def startup_report(self) -> CoreStartupReport | None:
        return self._startup_report

    @property
    def restore_failures(self) -> tuple[ExtensionRestoreFailure, ...]:
        return self.extension_runtime.restore_failures

    @property
    def pump_failures(self) -> tuple[CoreRuntimeFailure, ...]:
        return self._pump_failures + tuple(
            CoreRuntimeFailure("configured_subscriptions", module_id, reason)
            for module_id, reason in self._configured_public_subscriptions.failures
        )

    async def scheduler_diagnostics(self, module_id: str) -> dict:
        """Read a fixed public scheduler summary for one authorized module."""
        if not self._started or self._closed:
            raise RuntimeError("scheduler diagnostics unavailable")
        module = self.registry.snapshot().modules.get(module_id)
        schedules = (
            tuple(
                schedule
                for schedule in module.manifest.schedules
                if schedule.shared_scope is OwnershipKind.PUBLIC
                and schedule.trigger
                in (ScheduleTrigger.BACKGROUND, ScheduleTrigger.PERIODIC)
            )
            if module is not None
            else ()
        )
        # The declaration budget is intentionally separate from SQL work.
        if len(schedules) > 32:
            raise ValueError("scheduler diagnostics declaration budget exceeded")
        activity = await self.b04_repositories.scheduler.public_activity(
            module_id, schedules, now=_require_utc(self._utc_clock())
        )
        gate = await self.subscription_gate_state(module_id)
        if (
            self._closed
            or self.registry.snapshot().modules.get(module_id) is not module
        ):
            raise RuntimeError("scheduler diagnostics unavailable")
        task = self._pump_task
        if self._pump_failure is not None:
            state = "failed"
        elif task is None or task.done():
            state = "stopped"
        else:
            state = "running"
        return {
            "schema_version": 1,
            "module_id": module_id,
            "pump": {
                "state": state,
                "stage": self._pump_stage,
                "failure": (
                    dict(self._pump_failure) if self._pump_failure is not None else None
                ),
                "last_success_at": self._pump_last_success_at,
                "last_scan": (
                    dict(self._pump_last_scan)
                    if self._pump_last_scan is not None
                    else None
                ),
            },
            "gate": {
                **asdict(gate),
                "persisted_admitted": activity["persisted_gate_admitted"],
            },
            "configured_subscription_failed": any(
                owner == module_id
                for owner, _ in self._configured_public_subscriptions.failures
            ),
            "collectors": activity["collectors"],
        }

    def public_module_catalog(self) -> dict:
        """Read registered modules through the fixed metadata-only projection."""
        snapshot = self.registry.snapshot()
        states = {
            module_id: self.lifecycle.state(module_id) for module_id in snapshot.modules
        }
        identities = {
            module_id: self.lifecycle.current_identity(module_id)
            for module_id in snapshot.modules
        }
        runtime_state = (
            "closed"
            if self._closed
            else "closing"
            if self._closing
            else "ready"
            if self._started and self._accepting and not self._cleanup_pending
            else "not_ready"
        )
        return project_module_catalog(
            snapshot,
            states,
            identities,
            runtime_state=runtime_state,
            legacy_config_policies=self._legacy_config_policies,
            source_metadata=self._module_catalog_source_metadata(snapshot),
        )

    def _module_catalog_source_metadata(
        self, snapshot
    ) -> dict[str, tuple[str, str | None, tuple[str, ...]]]:
        """Read exact owned declarations for display, without granting authority."""
        # Read only packages already built by the existing local extension runtime.
        # Discovery alone is not provenance. This is display, not authorization.
        built_packages = dict(self.extension_runtime._built)
        result = {}
        for module_id, module in snapshot.modules.items():
            package_id, local_id = module_id.split("/", 1)
            expected = self._trusted_bundled_manifests.get(module_id)
            builtin = expected is not None and _matches_trusted_bundled_manifest(
                module.manifest, expected
            )
            built = built_packages.get(package_id)
            external = built.manifest if built is not None and built.complete else None
            extension = (
                external is not None
                and external.package_id == package_id
                and tuple(
                    item for item in external.modules if item.module_id == local_id
                )
                == (module.manifest,)
            )
            # Built-in packages also use this local build path. Exact bundled
            # declarations take precedence; discovery alone proves no source.
            kind = "builtin" if builtin else "extension" if extension else "unknown"
            result[module_id] = (
                kind,
                external.display_name if kind == "extension" else None,
                external.module_order if kind == "extension" else (),
            )
        return result

    def require_help_source_current(self, source) -> None:
        """Fence retained help facts against live, coherent module availability."""
        from ..presentation.command_card import HelpCardSource

        if type(source) is not HelpCardSource:
            raise InvalidInvocation()
        self._require_accepting_ingress()
        snapshot = self.registry.snapshot()
        if snapshot.revision != source.registry_revision:
            raise InvalidInvocation()
        for item in source.modules:
            module = snapshot.modules.get(item.module_id)
            if (
                module is None
                or module.epoch != item.epoch
                or module.manifest != item.manifest
                or not self.registry.is_active(module)
            ):
                raise InvalidInvocation()

    async def prepare_help_card(self, source):
        """Bind declared local logo resources and Core theme without new authority.

        Resources are read only through the same bounded, hash-pinned package
        capture used for installed static assets. No route, module identifier,
        arbitrary file path, network fetch or public download API is introduced.
        An unavailable optional presentation dependency chooses complete text.
        """
        from ..presentation.command_card import build_help_card

        self.require_help_source_current(source)
        settings = await self.theme_settings.current()
        logos = {}
        card = None
        try:
            for item in source.modules:
                logo = await self._command_card_logo(item.module_id)
                if logo is not None:
                    logos[item.module_id] = logo
            card = build_help_card(source, logos=logos)
        except Exception:
            # A missing/corrupt image must not suppress usable catalog text.
            card = None
        self.require_help_source_current(source)
        return card, settings.core_theme

    async def _render_public_subscription_card(self, module_id, document):
        """Use the shared local painter for one public aggregate, before send checks."""
        from dataclasses import replace

        from ..presentation.official_webpage import (
            OfficialWebpageRenderer,
            requested_url,
        )
        from ..presentation.png_validation import PngValidationLimits, validate_png
        from ..yomihime_game_link_sdk.display import DisplayAudience, Privacy

        if document.privacy is not Privacy.PUBLIC:
            return None
        before = self.registry.snapshot().module(module_id)
        if requested_url(document) is not None:
            if (
                module_id != "ff14/ff14"
                or not before.enabled
                or self._closing
                or self._trusted_bundled_manifests.get(module_id) is None
                or not _matches_trusted_bundled_manifest(
                    before.manifest,
                    self._trusted_bundled_manifests[module_id],
                )
            ):
                return None
            validators = tuple(
                callback
                for collector in before.handlers.collectors.values()
                if callable(
                    callback := getattr(collector, "validate_screenshot_detail", None)
                )
            )
            if len(validators) != 1:
                return None
            renderer = getattr(self, "_official_webpage_renderer", None)
            if renderer is None:
                renderer = self._official_webpage_renderer = OfficialWebpageRenderer()
            content = await renderer.render(
                document,
                validate_detail=validators[0],
                cache_scope=(module_id, before.epoch),
            )
            after = self.registry.snapshot().module(module_id)
            if not after.enabled or after.epoch != before.epoch or self._closing:
                raise InvalidInvocation()
            return content
        if document.card is None:
            return None
        if (
            not before.enabled
            or self._closing
            or self._subscription_card_renderer is None
        ):
            return None
        settings = await self.theme_settings.current(module_id)
        logo = await self._command_card_logo(module_id)
        if document.card.logo is None and logo is not None:
            document = replace(document, card=replace(document.card, logo=logo))
        presentation = await render_bitmap(
            self._subscription_card_renderer,
            document,
            audience=DisplayAudience.PUBLIC,
            core_theme=settings.core_theme,
            module_theme=settings.module_theme,
        )
        after = self.registry.snapshot().module(module_id)
        if not after.enabled or after.epoch != before.epoch or self._closing:
            raise InvalidInvocation()
        bitmap = presentation.bitmap
        if bitmap is None:
            return None
        validate_png(bitmap, limits=PngValidationLimits())
        return bitmap.content

    async def _render_job_document(self, invocation, document):
        async def current():
            self.issuer.require(invocation)
            if self._closing or not self._started:
                raise InvalidInvocation()
            self.lifecycle.admission.check(self.issuer.lease_for(invocation))

        return await self.output.render_job_document(
            invocation, document, current=current
        )

    async def _command_card_logo(self, module_id):
        """Bind only the current manifest's declared, hash-verified static logo."""
        from ..extensions.page_resources import capture_page_resources
        from ..yomihime_game_link_sdk.cards import Asset

        module = self.registry.snapshot().module(module_id)
        display = module.manifest.display
        path = display.logo_resource if display is not None else None
        if path is None:
            return None
        package_id, local_id = module_id.split("/", 1)
        candidate = self.extension_runtime.candidate(package_id)
        package = candidate.package if candidate is not None else None
        if (
            package is None
            or package.manifest is None
            or next(
                (m for m in package.manifest.modules if m.module_id == local_id), None
            )
            != module.manifest
            or not self.registry.is_active(module)
        ):
            raise ValueError("command logo package is unavailable")
        if package._provenance is None:
            reader = self._command_card_resource_reader
            if reader is None:
                raise ValueError("command logo package is unavailable")
            content = await reader(module_id, module.manifest, path)
            declaration = next(
                (item for item in module.manifest.resources if item.path == path), None
            )
            if (
                declaration is None
                or type(content) is not bytes
                or hashlib.sha256(content).hexdigest() != declaration.sha256
            ):
                raise ValueError("command logo resource is unavailable")
        else:
            resources = await asyncio.to_thread(
                capture_page_resources, package._provenance, package.manifest
            )
            content = resources[path]
        if not self.registry.is_active(module):
            raise InvalidInvocation()
        kind = {".svg": "svg", ".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg"}[
            Path(path).suffix.lower()
        ]
        return Asset(kind, content, alt=display.default_name)

    async def subscription_gate_state(self, module_id: str) -> SubscriptionGateState:
        """Read exact persistent eligibility and live state under the original gate."""
        if (
            module_id not in self._trusted_subscription_gates
            and module_id not in self._declared_subscription_gate_specs
        ):
            return SubscriptionGateState(False, None, None, "unsupported")
        try:
            async with self.lifecycle.admission.mutation("subscription-gate-read"):
                # run_read lazily initializes a fresh executor. Page reads must
                # never become a startup/migration authority.
                if not self._started:
                    return SubscriptionGateState(True, None, None, "state_unknown")
                persisted = (
                    await self.b04_repositories.lifecycle.read_subscription_gate_state(
                        module_id
                    )
                )
                if persisted.reason is not None:
                    return SubscriptionGateState(
                        persisted.supported, None, False, persisted.reason
                    )
                if persisted.enabled is False:
                    return SubscriptionGateState(True, False, False, "gate_disabled")
                if persisted.intent_enabled is False:
                    return SubscriptionGateState(True, True, False, "module_disabled")
                module = self.registry.snapshot().modules.get(module_id)
                state = self.lifecycle.state(module_id) if module is not None else None
                if (
                    not self._started
                    or not self._accepting
                    or self._closing
                    or self._closed
                    or module is None
                    or not module.enabled
                    or state is None
                    or state.lifecycle.value != "active"
                    or state.identity is None
                    or state.identity.module_epoch != module.epoch
                ):
                    return SubscriptionGateState(True, True, False, "runtime_not_ready")
                return SubscriptionGateState(True, True, True, None)
        except Exception:
            return SubscriptionGateState(True, None, None, "state_unknown")

    async def recover_management(
        self, expected_revisions, *, authorization
    ) -> ManagementRecoveryProjection:
        if not self.configuration_blocked or self._starting:
            raise AdminAuthorizationDenied
        expected_revisions = MappingProxyType(dict(expected_revisions))
        resources = self.admin_operations.ordinary_resources()
        grant = await self.admin_authorization.authorize(
            AdminOperation.RECOVER_CONFIG,
            invocation=None,
            context=authorization,
            resources=resources,
        )
        self.admin_operations.require_ordinary_validators()
        async with self.lifecycle.admission.mutation("admin-ordinary-recovery"):

            def check(unit):
                self._check_recovery_revisions(unit, grant, expected_revisions)

            await self.database.executor.run_transaction(check, begin_mode="IMMEDIATE")
            await self.admin_authorization.validate_generation(
                grant, operation=AdminOperation.RECOVER_CONFIG
            )
        await self.start(recovery_grant=grant, recovery_revisions=expected_revisions)
        await self.admin_authorization.validate_generation(
            grant, operation=AdminOperation.RECOVER_CONFIG
        )
        return {"recovered": True}

    def _check_recovery_revisions(self, unit, grant, revisions):
        self.admin_authorization.assert_generation_current(
            unit, grant, AdminOperation.RECOVER_CONFIG
        )
        if set(revisions) != set(self.admin_operations.ordinary_resources()):
            raise ValueError("recovery requires all target revisions")
        for target, revision in revisions.items():
            if type(revision) is not int or revision < 1:
                raise ValueError("recovery revision is invalid")
            self.config_repository._ensure_state(unit, target)
            actual = unit.execute(
                "SELECT revision FROM config_state WHERE principal_id=? AND module_id=?",
                (target.principal_id, target.module_id),
            ).fetchone()[0]
            if actual != revision:
                from ..core.ports import RevisionConflict

                raise RevisionConflict("config", revision, actual)

    def _check_recovery(self, grant):
        if grant is not None:
            effect = self.admin_authorization._owned(grant)
            effect.check_lifetime()
            if effect.source is not None:
                effect.source.check(
                    effect.context, AdminOperation.RECOVER_CONFIG, effect.resources
                )

    async def start(
        self, *, recovery_grant=None, recovery_revisions=None
    ) -> CoreStartupReport:
        if self._closed or self._closing:
            raise RuntimeError("CoreRuntime is closing or closed")
        if self._started:
            assert self._startup_report is not None
            return self._startup_report
        if self._starting:
            raise RuntimeError("CoreRuntime startup is already in progress")
        self._starting = True
        self._startup_done.clear()
        try:
            self._check_recovery(recovery_grant)
            try:
                migration_version = await self.database.executor.initialize()
                self._check_recovery(recovery_grant)
                if self._closing:
                    raise asyncio.CancelledError
                if self.managed_keys is not None:
                    try:
                        await self.managed_keys.startup()
                    except (
                        ManagedKeyConflict,
                        ManagedKeyFileError,
                        SecretKeyUnavailable,
                    ):
                        # Key readiness is independent of Core's ordinary
                        # lifecycle; unavailable credentials stay fail closed.
                        _LOG.warning("managed_key_startup_unavailable")
                    except Exception:
                        _LOG.warning("managed_key_startup_unexpected")
                    self._check_recovery(recovery_grant)
                    if self._closing:
                        raise asyncio.CancelledError
                candidates = self.extension_runtime.scan(self.extension_root)
            except BaseException:
                self._management_ready = False
                self._configuration_blocked = False
                raise
            self._management_ready = True
            self._configuration_blocked = False
            try:
                async with self.lifecycle.admission.mutation(
                    "ordinary-config-startup-validation"
                ):
                    if recovery_grant is not None:
                        # The caller releases its mutation lease before start; recheck
                        # the confirmed revisions atomically with current validation.
                        await self.database.executor.run_transaction(
                            lambda unit: self._check_recovery_revisions(
                                unit, recovery_grant, recovery_revisions
                            ),
                            begin_mode="IMMEDIATE",
                        )
                    await (
                        self.admin_operations.validate_current_ordinary_configuration()
                    )
                    self._check_recovery(recovery_grant)
            except Exception:
                self._configuration_blocked = True
                raise
            expired_logins = (
                await self.repositories.authorization.expire_pending_on_restart()
            )
            self._check_recovery(recovery_grant)
            if self._closing:
                raise asyncio.CancelledError
            declared_manifests = {}
            package_counts = {}
            for candidate in candidates:
                package_counts[candidate.package.package_id] = (
                    package_counts.get(candidate.package.package_id, 0) + 1
                )
            for candidate in candidates:
                package = candidate.package
                if (
                    isinstance(package, DiscoveredPackage)
                    and package.valid
                    and package.manifest is not None
                    and package_counts[package.package_id] == 1
                ):
                    declared_manifests.update(
                        {
                            f"{package.package_id}/{module.module_id}": module
                            for module in package.manifest.modules
                        }
                    )
            await self._register_declared_subscription_gates(declared_manifests)
            if self._subscription_gate_candidates_match(candidates):
                await self.config_repository.initialize_subscription_gates()
            self._check_recovery(recovery_grant)
            if self._closing:
                raise asyncio.CancelledError
            if self._trusted_bundled_manifests:
                await self._seed_trusted_bundled_manifests(candidates)
            self._check_recovery(recovery_grant)
            if self._closing:
                raise asyncio.CancelledError
            if self._trusted_bundled_defaults:
                await self._seed_trusted_bundled_defaults(candidates)
            self._check_recovery(recovery_grant)
            if self._closing:
                raise asyncio.CancelledError
            config_failures = (
                await self.admin_operations.recover_discovered_configuration()
            )
            self._check_recovery(recovery_grant)
            if self._closing:
                raise asyncio.CancelledError
            file_items = await self.file_store.recover_orphans()
            self._check_recovery(recovery_grant)
            if self._closing:
                raise asyncio.CancelledError
            now = _require_utc(self._utc_clock())
            recovered_outputs = await self.root_output_repository.recover_expired(
                before=now, recovered_at=now
            )
            self._check_recovery(recovery_grant)
            if self._closing:
                raise asyncio.CancelledError
            (
                recovered_events,
                recovered_envelopes,
            ) = await self.delivery.recover_startup()
            self._check_recovery(recovery_grant)
            if self._closing:
                raise asyncio.CancelledError
            module_statuses = await self.extension_runtime.restore_startup()
            self._check_recovery(recovery_grant)
            report = CoreStartupReport(
                migration_version,
                expired_logins,
                len(recovered_outputs),
                len(recovered_events),
                len(recovered_envelopes),
                file_items,
                config_failures,
                module_statuses,
                self.extension_runtime.restore_failures,
            )
            self._startup_report = report
            self._started = True
            await self.jobs.start()
            if not self._closing:
                self._accepting = True
                self._pump_task = asyncio.get_running_loop().create_task(
                    self._pump_loop(), name="yomihime-core-runtime-pump"
                )
            return report
        finally:
            self._starting = False
            self._startup_done.set()

    async def _register_declared_subscription_gates(self, manifests) -> None:
        """Bind validated self-pause declarations without granting module intent.

        Independent once-only markers preserve original bootstrap and deleted-row
        fail-closed behavior. Persisted desired_enabled is still required by every
        collection/delivery fence; a declaration cannot activate its module.
        """
        for module_id, manifest in manifests.items():
            if module_id in self._trusted_subscription_gates:
                continue
            keys = {
                item.enabled_config_key
                for item in manifest.subscriptions
                if item.enabled_config_key is not None
            }
            if not keys:
                continue
            if len(keys) != 1 or any(
                item.enabled_config_key is None for item in manifest.subscriptions
            ):
                continue
            field = next(iter(keys))
            if not _is_subscription_gate_field(manifest, field):
                continue
            if self._declared_subscription_gate_specs.get(module_id) == field:
                continue
            target = validate_contract(
                ConfigTarget(self._config_principal_id, module_id)
            )
            async with self.lifecycle.admission.mutation(
                "declared-subscription-gate-register"
            ):
                await self.config_repository.register_declared_subscription_gate(
                    target, field
                )
                binding = SubscriptionGateBinding(
                    target, field, *module_id.split("/", 1), declared=True
                )
                for repository in (
                    self.b04_repositories.subscriptions,
                    self.b04_repositories.jobs,
                    self.b04_repositories.lifecycle,
                    self.b04_repositories.scheduler,
                    self.b04_repositories.windows,
                    self.b04_repositories.deliveries,
                ):
                    bindings = dict(repository._subscription_gate_bindings)
                    bindings[module_id] = binding
                    repository._subscription_gate_bindings = MappingProxyType(bindings)
                fields = dict(self.admin_operations._subscription_gate_fields)
                fields[target] = (field,)
                self.admin_operations._subscription_gate_fields = MappingProxyType(
                    fields
                )
                self._declared_subscription_gate_specs[module_id] = field

    def _subscription_gate_candidates_match(
        self, candidates: tuple[ExtensionCandidate, ...]
    ) -> bool:
        """Validate every requested binding before any bootstrap mutation."""
        if not self._trusted_subscription_gates:
            return False
        for module_id, gate in self._trusted_subscription_gates.items():
            package_id, local_module_id = module_id.split("/", 1)
            matches = tuple(
                item for item in candidates if item.package.package_id == package_id
            )
            if len(matches) != 1:
                return False
            package = matches[0].package
            if not isinstance(package, DiscoveredPackage) or not package.valid:
                return False
            manifest = package.manifest
            if manifest is None or manifest.package_id != package_id:
                return False
            modules = tuple(
                item for item in manifest.modules if item.module_id == local_module_id
            )
            provenance = package._provenance
            if (
                len(modules) != 1
                or not _matches_trusted_bundled_manifest(modules[0], gate.manifest)
                or not _is_subscription_gate_field(modules[0], gate.field)
                or type(provenance) is not PackageProvenance
                or not provenance.trusted
                or provenance.package_id != package_id
                or type(provenance.manifest_sha256) is not bytes
                or provenance.manifest_sha256 != gate.manifest_sha256
            ):
                return False
        return True

    async def _seed_trusted_bundled_defaults(
        self, candidates: tuple[ExtensionCandidate, ...]
    ) -> None:
        """Seed requested safe modules without replacing persisted user intent."""
        for (
            global_module_id,
            expected_capabilities,
        ) in self._trusted_bundled_defaults.items():
            package_id, local_module_id = global_module_id.split("/", 1)
            matches = tuple(
                candidate
                for candidate in candidates
                if candidate.package.package_id == package_id
            )
            if len(matches) != 1:
                continue
            package = matches[0].package
            manifest = package.manifest
            if not package.valid or manifest is None:
                continue
            modules = tuple(
                module
                for module in manifest.modules
                if module.module_id == local_module_id
            )
            if len(modules) != 1 or not _is_safe_bundled_default(
                modules[0], expected_capabilities
            ):
                continue
            await self.runtime_repository.seed_default_enabled_if_absent(
                package_id,
                local_module_id,
                expected_registry_revision=self.registry.snapshot().revision,
            )

    async def _seed_trusted_bundled_manifests(
        self, candidates: tuple[ExtensionCandidate, ...]
    ) -> None:
        """Seed exact host-reviewed module declarations without replacing intent.

        The mapping is a host-composition input built only from a byte-exact
        bundled installation. Candidate manifests are inertly parsed by the
        extension scanner. Equality covers every descriptor, including
        capabilities, privacy/effects, sources, config, schedules and
        subscriptions; Core additionally refuses raw disk credential aliases.
        """
        for module_id, expected in self._trusted_bundled_manifests.items():
            package_id, local_module_id = module_id.split("/", 1)
            matches = tuple(
                item for item in candidates if item.package.package_id == package_id
            )
            if len(matches) != 1:
                continue
            package = matches[0].package
            if not package.valid or package.manifest is None:
                continue
            modules = tuple(
                item
                for item in package.manifest.modules
                if item.module_id == local_module_id
            )
            if len(modules) != 1 or not _matches_trusted_bundled_manifest(
                modules[0], expected
            ):
                continue
            await self.runtime_repository.seed_default_enabled_if_absent(
                package_id,
                local_module_id,
                expected_registry_revision=self.registry.snapshot().revision,
            )

    async def _pump_loop(self) -> None:
        ready = asyncio.Event()
        tasks = (
            asyncio.create_task(self._maintain_caches(), name="ygl-cache-maintenance"),
            asyncio.create_task(
                self._dispatch_pages(ready, self.delivery.dispatch_due_events),
                name="ygl-event-delivery",
            ),
            asyncio.create_task(
                self._dispatch_pages(ready, self.delivery.dispatch_due_digests),
                name="ygl-digest-delivery",
            ),
        )
        try:
            await self._pump_collections(ready)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _dispatch_pages(self, ready, dispatch) -> None:
        await ready.wait()
        while self._accepting:
            try:
                await dispatch(one_page=True)
            except (PermissionError, EffectRejected):
                return
            except Exception:
                self._pump_logger.warning("delivery page failed code=operation_failed")
                await asyncio.sleep(max(1, self._pump_interval))
                continue
            await asyncio.sleep(self._pump_interval)

    async def _maintain_caches(self) -> None:
        nightly = NightlyGC(self)
        budget_log = MaintenanceFailureLog(self._pump_logger, "缓存容量清理")
        budget_stage = "回收超出预算的查询缓存"
        budget_pending = False
        next_budget = 0.0
        reason = "插件停止或重载"
        try:
            while self._accepting:
                tick = self._monotonic_clock()
                if tick >= next_budget:
                    try:
                        budget_pending = await self.repositories.cache.maintain_budget()
                    except (PermissionError, EffectRejected) as exc:
                        budget_log.failed(budget_stage, exc)
                        reason = "缓存容量清理权限已失效"
                        return
                    except Exception as exc:
                        budget_pending = True
                        budget_log.failed(budget_stage, exc)
                        next_budget = tick + _CACHE_MAINTENANCE_INTERVAL
                    else:
                        budget_log.recovered(budget_stage)
                        next_budget = tick + (
                            0.25 if budget_pending else _CACHE_MAINTENANCE_INTERVAL
                        )
                try:
                    more = await nightly.step(budget_pending=budget_pending)
                except (PermissionError, EffectRejected):
                    reason = "夜间清理权限已失效"
                    return
                delay = 0.25 if more else _CACHE_MAINTENANCE_INTERVAL
                await asyncio.sleep(
                    min(delay, max(0, next_budget - self._monotonic_clock()))
                )
        finally:
            nightly.interrupt(reason)

    async def _pump_collections(self, ready) -> None:
        collection_cursor = None
        digest_cursor = None
        while self._accepting:
            try:
                self._pump_stage = "gate_registration"
                await self._register_declared_subscription_gates(
                    {
                        module.module_id: module.manifest
                        for module in self.registry.snapshot().modules.values()
                        if module.enabled
                    }
                )
                self._pump_stage = "configured_subscriptions"
                await self._configured_public_subscriptions.reconcile()
                ready.set()
                self._pump_stage = "collection_scan"
                page = await self.scheduler.run_due_page(after_cursor=collection_cursor)
                collection_cursor = None if page.exhausted else page.next_cursor
                self._pump_last_scan = {
                    "processed": page.processed,
                    "without_result": page.without_result,
                    "exhausted": page.exhausted,
                }
                self._pump_stage = "digest_windows"
                windows = await self.scheduler.create_digest_windows_page(
                    after_subscription_id=digest_cursor
                )
                digest_cursor = None if windows.exhausted else windows.next_cursor
                self._pump_last_success_at = _require_utc(self._utc_clock()).isoformat()
                self._pump_failure = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                reason = (
                    "authority_rejected"
                    if isinstance(exc, (PermissionError, EffectRejected))
                    else "operation_failed"
                )
                self._pump_failure = {"stage": self._pump_stage, "code": reason}
                if reason != "authority_rejected":
                    getattr(self, "_pump_logger", _LOG).warning(
                        "scheduler pump retry stage=%s code=%s",
                        self._pump_stage,
                        reason,
                    )
                    await asyncio.sleep(max(1, self._pump_interval))
                    continue
                self._pump_failures = (
                    *self._pump_failures,
                    CoreRuntimeFailure(
                        "scheduler_pump", "owned_pump", "operation_failed"
                    ),
                )
                getattr(self, "_pump_logger", _LOG).error(
                    "scheduler pump stopped stage=%s code=%s", self._pump_stage, reason
                )
                return
            self._pump_stage = "idle"
            await asyncio.sleep(self._pump_interval)

    def stop_accepting_host_ingress(self) -> None:
        """Synchronous shutdown fence before Host tool cleanup awaits."""
        self._accepting = False

    def stop_accepting_admin_operations(self) -> None:
        self.admin_operations.stop_accepting()
        self.admin_authorization.close()

    async def _host_ingress(
        self, origin: InvocationOrigin, ingress: HostIngress
    ) -> _ValidatedHostIngress:
        return await self._host_ingress_authority.validate(origin, ingress)

    def _require_accepting_ingress(self) -> None:
        if not self._started or not self._accepting or self._closing or self._closed:
            raise RuntimeError("CoreRuntime is not accepting host ingress")

    def _active_module(
        self,
        module_id: str,
        *,
        origin: InvocationOrigin,
        target: str,
        tool_action: str | None = None,
        tool_parent_name: str | None = None,
    ) -> tuple[RegisteredModule, str]:
        validate_contract(origin)
        module = self.registry.snapshot().module(module_id)
        if not module.enabled:
            raise PermissionError("module is disabled")
        state = self.lifecycle.state(module_id)
        if state.lifecycle.value != "active" or state.identity is None:
            raise PermissionError("module is not active")
        if state.identity.module_epoch != module.epoch:
            raise PermissionError("module epoch is stale")
        if origin is InvocationOrigin.COMMAND:
            descriptor = next(
                (
                    item
                    for item in module.manifest.commands
                    if item.operation_path == target
                ),
                None,
            )
            if not isinstance(descriptor, CommandDescriptor):
                raise PermissionError("command is not declared")
            capability_id = descriptor.capability_id
        elif origin is InvocationOrigin.LLM_TOOL:
            descriptor = next(
                (item for item in module.manifest.tools if item.name == target), None
            )
            if not isinstance(descriptor, ToolDescriptor):
                raise PermissionError("Tool is not declared")
            if module.manifest.model_tool_name is None:
                if tool_action is not None or tool_parent_name not in (
                    None,
                    descriptor.name,
                ):
                    raise PermissionError("legacy Tool binding is invalid")
            elif (
                descriptor.action != tool_action
                or module.manifest.model_tool_name != tool_parent_name
            ):
                raise PermissionError("model Tool action binding is invalid")
            capability_id = descriptor.capability_id
            capability = next(
                (
                    item
                    for item in module.manifest.capabilities
                    if item.capability_id == capability_id
                ),
                None,
            )
            if capability is None or not tool_allowed(capability):
                raise PermissionError("capability cannot be invoked as a Tool")
        else:
            raise PermissionError("unsupported host invocation origin")
        return module, capability_id

    async def invoke_command(
        self,
        module_id: str,
        operation_path: str,
        parameters: object,
        *,
        ingress: HostIngress,
    ) -> CoreInvocationOutcome:
        return await self._invoke_host(
            InvocationOrigin.COMMAND,
            module_id,
            operation_path,
            parameters,
            ingress=ingress,
        )

    async def invoke_public_web(
        self, module_id: str, capability_id: str, parameters: object, *, proof: object
    ) -> CapabilityResult:
        """Standalone data ingress: no principal, trusted route or OutputService."""
        self._require_accepting_ingress()
        return await self.gateway.invoke_public_web(
            proof, module_id, capability_id, parameters
        )

    async def preview_public_web(
        self, module_id: str, capability_id: str, parameters: object, *, proof: object
    ):
        """Render public data while its original web invocation is still live."""
        self._require_accepting_ingress()
        pages = ()

        async def consume(invocation, result, current):
            nonlocal pages
            if result.document is not None and result.document.card is not None:
                pages = await self.output.render_public_preview(
                    invocation, result, current=current
                )
            else:
                # Empty and explanatory business documents are valid results.
                # They still remain inside the original invocation fence.
                await current()

        result = await self.gateway.invoke_public_web(
            proof, module_id, capability_id, parameters, _consume=consume
        )
        if result.status not in (ResultStatus.SUCCESS, ResultStatus.PARTIAL_SUCCESS):
            pages = ()
        return result, pages

    async def invoke_tool(
        self,
        module_id: str,
        tool_name: str,
        parameters: object,
        *,
        ingress: HostIngress,
        tool_action: str | None = None,
        tool_parent_name: str | None = None,
    ) -> CoreInvocationOutcome:
        return await self._invoke_host(
            InvocationOrigin.LLM_TOOL,
            module_id,
            tool_name,
            parameters,
            ingress=ingress,
            tool_action=tool_action,
            tool_parent_name=tool_parent_name,
        )

    async def _invoke_host(
        self,
        origin: InvocationOrigin,
        module_id: str,
        target: str,
        parameters: object,
        *,
        ingress: HostIngress,
        tool_action: str | None = None,
        tool_parent_name: str | None = None,
    ) -> CoreInvocationOutcome:
        validate_contract(origin)
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("host ingress requires an asyncio task")
        self._host_flights.add(task)
        try:
            self._require_accepting_ingress()
            accepted_ingress = await self._host_ingress(origin, ingress)
            bot_self_id = ingress.bot_self_id
            module, capability_id = self._active_module(
                module_id,
                origin=origin,
                target=target,
                tool_action=tool_action,
                tool_parent_name=tool_parent_name,
            )
            if origin is InvocationOrigin.COMMAND:
                # The ingress validator above is the authority boundary. Keep
                # principal creation after it and after command declaration
                # validation so forged or unsupported events never persist an
                # actor mapping.
                await self._ingress_principal_provisioner.ensure(ingress.actor_id)
            if (
                origin is InvocationOrigin.LLM_TOOL
                and ingress.grant_reference is not None
            ):
                raise PermissionError("Tool ingress cannot carry a private grant")
            await self.trusted_route_publisher.publish(
                validate_contract(
                    ConversationRef(
                        ingress.adapter_id,
                        ingress.conversation_kind,
                        ingress.conversation_id,
                        ingress.delivery_route,
                    )
                )
            )
            self._require_accepting_ingress()
            snapshot = self.registry.snapshot()
            current = snapshot.module(module_id)
            state = self.lifecycle.state(module_id)
            if (
                current is not module
                or not current.enabled
                or current.epoch != module.epoch
                or state.lifecycle.value != "active"
                or state.identity is None
                or state.identity.module_epoch != module.epoch
            ):
                raise PermissionError("module changed while ingress was being prepared")
            deadline = self._budget_policy.deadline(
                origin,
                self._monotonic_clock(),
                self._handler_timeout,
                module_id=module_id,
                capability_id=capability_id,
            )
            view = self.issuer.issue(
                origin=origin,
                module_id=module_id,
                module_epoch=module.epoch,
                registry_revision=snapshot.revision,
                actor_id=ingress.actor_id,
                conversation_id=ingress.conversation_id,
                adapter_id=ingress.adapter_id,
                bot_self_id=bot_self_id,
                conversation_kind=(
                    InvocationConversationKind(ingress.conversation_kind.value)
                    if origin is InvocationOrigin.COMMAND
                    else None
                ),
                capability_id=capability_id,
                deadline=deadline,
                grant_id=(
                    ingress.grant_reference.grant_id
                    if ingress.grant_reference is not None
                    else None
                ),
                grant_revision=(
                    ingress.grant_reference.revision
                    if ingress.grant_reference is not None
                    else None
                ),
            )
            try:
                try:
                    self.lifecycle.admission.admit(view, capability_id)
                except CapabilityUnavailable:
                    raise HostIngressUnavailable() from None
                if origin is InvocationOrigin.LLM_TOOL:
                    self._host_ingress_authority.attach_message(
                        self.issuer, view, accepted_ingress
                    )
                if origin is InvocationOrigin.COMMAND:
                    if len(self._command_ingresses) >= 128:
                        raise PermissionError("command ingress capacity exceeded")
                    self._command_ingresses[view.invocation_id] = (view, ingress)
                    result = await self.gateway.invoke_command(view, target, parameters)
                else:
                    result = await self.gateway.invoke_tool(
                        view,
                        target,
                        parameters,
                        tool_action=tool_action,
                        tool_parent_name=tool_parent_name,
                    )
                if origin is InvocationOrigin.LLM_TOOL:
                    self.issuer._require_message_current(view)
                with self.sync_diagnostics.command_output(view.invocation_id):
                    routed = await self.output.route(view, result)
                if origin is InvocationOrigin.LLM_TOOL:
                    self._require_accepting_ingress()
                    self.issuer._require_message_current(view)
                exposed_result = result
                if (
                    isinstance(result, CapabilityResult)
                    and result.privacy is Privacy.PRIVATE
                    and routed.status is not OutputStatus.SENT
                ):
                    # A failed or stale root route is not a second channel for
                    # private documents or facts. Keep the safe routing result
                    # and hide both raw copies from the Core-facing outcome.
                    exposed_result = None
                    routed = OutputResult(
                        routed.status,
                        receipt=routed.receipt,
                        error_code=routed.error_code,
                    )
                return CoreInvocationOutcome(exposed_result, routed)
            finally:
                self._command_ingresses.pop(view.invocation_id, None)
                self.owner_authority.release(view)
                try:
                    self.issuer.release(view)
                except InvalidInvocation:
                    # Revocation may already have retired this exact Host view.
                    # Cleanup must preserve the controlled no-send outcome.
                    pass
        finally:
            self._host_flights.discard(task)

    async def _send_command(
        self, invocation, result, target, payload, *, image_current=None
    ):
        """Resolve only an exact, still-owned invocation to its accepted ingress."""
        from ..core.ports import MessageReceipt, MessageStatus

        if (
            target.authorized
            or result.privacy is not Privacy.PUBLIC
            or invocation.grant_id is not None
            or invocation.grant_revision is not None
        ):
            # Private authority keeps the existing gate-approved sender;
            # this preparation path is only for ordinary public commands.
            return MessageReceipt(MessageStatus.FAILED)
        owned = self._command_ingresses.get(invocation.invocation_id)
        if owned is None or owned[0] is not invocation:
            return MessageReceipt(MessageStatus.FAILED)
        self._require_accepting_ingress()
        self.issuer.require(invocation)
        self.lifecycle.admission.check(self.output._root_lease(invocation))
        # Revalidate Host identity after every preparation await. The adapter
        # checks again synchronously immediately before event.send.
        await self._host_ingress(InvocationOrigin.COMMAND, owned[1])
        await self.output._validate_command_current(invocation, result, target)
        self._require_accepting_ingress()
        self.issuer.require(invocation)
        self.lifecycle.admission.check(self.output._root_lease(invocation))
        if image_current is not None:
            # Last synchronous resource fence, after every preparation await.
            image_current()
        return await self._command_message_port.send_command(
            owned[1], target, payload, image_current=image_current
        )

    async def _prepare_command_image(
        self, invocation, result, target, payload, *, image_current
    ):
        """Prepare one exact Host chain while async authority checks are allowed."""
        from .prepared_command import PreparedCommand

        owned = self._command_ingresses.get(invocation.invocation_id)
        if owned is None or owned[0] is not invocation:
            raise PermissionError("command ingress is unavailable")
        ingress = owned[1]
        self._require_accepting_ingress()
        self.issuer.require(invocation)
        self.lifecycle.admission.check(self.output._root_lease(invocation))
        await self._host_ingress(InvocationOrigin.COMMAND, ingress)
        await self.output._validate_command_current(invocation, result, target)
        self._require_accepting_ingress()
        self.issuer.require(invocation)
        self.lifecycle.admission.check(self.output._root_lease(invocation))
        image_current()
        if self._command_ingresses.get(invocation.invocation_id) is not owned:
            raise PermissionError("command ingress changed")
        host_prepared = self._command_message_port.prepare_command(
            ingress, target, payload, image_current=image_current
        )

        def current() -> None:
            if self._command_ingresses.get(invocation.invocation_id) is not owned:
                raise PermissionError("command ingress changed")
            self._require_accepting_ingress()
            self.issuer.require(invocation)
            self.lifecycle.admission.check(self.output._root_lease(invocation))
            image_current()
            host_prepared.check_current()

        current()
        return PreparedCommand(
            invocation, result, target, current, host_prepared.dispatch
        )

    @property
    def storage_migration_identity(self):
        return self._storage_runtime_id, self._storage_generation

    @asynccontextmanager
    async def quiesce_storage_migration(
        self, expected_runtime_id, expected_generation, *, timeout=None
    ):
        """Drain only our runtime, excluding the exact requesting admin task.

        The runtime remains parked for cold restart after this context, even
        on failure. This method cannot prove any external old writer stopped.
        """
        bound = self._cleanup_timeout if timeout is None else timeout
        _positive_finite(bound, "timeout")
        async with self._storage_quiesce_lock:
            if (
                (expected_runtime_id, expected_generation)
                != self.storage_migration_identity
                or self._closed
                or self._closing
                or not self._started
                or self._storage_lease is not None
            ):
                raise RuntimeError("storage quiesce identity changed")
            deadline = asyncio.get_running_loop().time() + float(bound)
            self._accepting = False
            self.jobs.stop_accepting()
            self.gateway.fence_public_web()
            self.extension_runtime.stop_accepting()
            current = asyncio.current_task()
            flights = self.admin_operations.stop_accepting(cancel_inflight=False)
            others = {
                task
                for task in (*flights, *self._host_flights)
                if task is not current and not task.done()
            }
            pump = self._pump_task
            if pump is not None and pump is not current and not pump.done():
                others.add(pump)
            for task in others:
                task.cancel()

            async def drain():
                if not await self.gateway.drain_public_web(float(bound)):
                    raise CoreRuntimeCleanupPending("public_web")
                if others:
                    await asyncio.gather(*others, return_exceptions=True)
                await self._quiesce_admission_gates()
                await self._drain_durable_jobs(deadline)
                await self.extension_runtime.close(timeout=float(bound))
                await self.module_services.close_credentials()
                await self.database.executor.quiesce_storage(timeout=float(bound))

            try:
                await asyncio.wait_for(drain(), float(bound))
                self._storage_generation += 1
                lease = RuntimeStorageLease(self, self._storage_generation)
                self._storage_lease = lease
                lease.assert_current()
            except BaseException:
                self._cleanup_pending = True
                self._storage_generation += 1
                raise
            try:
                yield lease
            finally:
                lease._active = False
                self._storage_lease = None
                self._storage_generation += 1

    async def _drain_durable_jobs(self, deadline: float) -> None:
        """Observe one owned cleanup before either path fences the executor."""
        remaining = max(0.0, deadline - asyncio.get_running_loop().time())
        if remaining <= 0:
            self._cleanup_pending = True
            raise CoreRuntimeCleanupPending("durable_jobs")
        cleanup = self._jobs_cleanup_task
        if cleanup is None:
            cleanup = asyncio.create_task(self.jobs.close(), name="ygl:jobs-cleanup")
            self._jobs_cleanup_task = cleanup

            def completed(work):
                if not work.cancelled():
                    work.exception()

            cleanup.add_done_callback(completed)
        try:
            _done, pending = await asyncio.wait({cleanup}, timeout=remaining)
        except asyncio.CancelledError:
            self._cleanup_pending = True
            raise
        if pending:
            self._cleanup_pending = True
            raise CoreRuntimeCleanupPending("durable_jobs")
        try:
            jobs_closed = cleanup.result()
        except (Exception, asyncio.CancelledError) as exc:
            self._jobs_cleanup_task = None
            self._cleanup_pending = True
            raise CoreRuntimeCleanupPending("durable_jobs") from exc
        if not jobs_closed:
            self._jobs_cleanup_task = None
            self._cleanup_pending = True
            raise CoreRuntimeCleanupPending("durable_jobs")

    async def close(self, *, timeout: float | None = None) -> bool:
        self._storage_generation += 1
        bound = self._cleanup_timeout if timeout is None else timeout
        _positive_finite(bound, "timeout")
        self.gateway.fence_public_web()  # Web-only synchronous fence before first await.
        self.admin_authorization.close()
        self.jobs.stop_accepting()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + float(bound)
        try:
            await asyncio.wait_for(self._close_lock.acquire(), timeout=float(bound))
        except TimeoutError as exc:
            self._cleanup_pending = True
            raise CoreRuntimeCleanupPending("close_lock") from exc
        try:
            return await self._close_with_lock(deadline)
        finally:
            self._close_lock.release()

    async def _close_with_lock(self, deadline: float) -> bool:
        if self._closed:
            return True
        self._closing = True
        self._accepting = False
        if self.output._generated_png is not None:
            self.output._generated_png.close()
        if self.output._collage_png is not None:
            self.output._collage_png.close()
        # Fence pending durable activation before close can suspend on the
        # shared Admission mutation gate.
        self.extension_runtime.stop_accepting()
        admin_flights = self.admin_operations.stop_accepting(cancel_inflight=True)
        loop = asyncio.get_running_loop()
        if not await self.gateway.drain_public_web(max(0.0, deadline - loop.time())):
            self._cleanup_pending = True
            raise CoreRuntimeCleanupPending("public_web")
        if self._starting:
            try:
                await asyncio.wait_for(
                    self._startup_done.wait(),
                    timeout=max(0.0, deadline - loop.time()),
                )
            except TimeoutError as exc:
                self._cleanup_pending = True
                raise CoreRuntimeCleanupPending("startup") from exc
        pump = self._pump_task
        host_flights = tuple(
            task
            for task in self._host_flights
            if task is not asyncio.current_task() and not task.done()
        )
        for task in host_flights:
            task.cancel()
        if pump is not None and not pump.done():
            pump.cancel()
        remaining = max(0.0, deadline - loop.time())
        if remaining <= 0:
            self._cleanup_pending = True
            raise CoreRuntimeCleanupPending("module_quiesce")
        try:
            await asyncio.wait_for(self._quiesce_admission_gates(), timeout=remaining)
        except TimeoutError as exc:
            self._cleanup_pending = True
            raise CoreRuntimeCleanupPending("module_quiesce") from exc
        except Exception as exc:
            self._cleanup_pending = True
            raise CoreRuntimeCleanupPending("module_quiesce") from exc

        if pump is not None and not pump.done():
            done, pending = await asyncio.wait(
                {pump}, timeout=max(0.0, deadline - loop.time())
            )
            if pending:
                self._cleanup_pending = True
                raise CoreRuntimeCleanupPending("scheduler_pump")
            del done
        if pump is not None and pump.done():
            try:
                pump.result()
            except asyncio.CancelledError:
                pass
            except Exception:
                self._pump_failures = (
                    *self._pump_failures,
                    CoreRuntimeFailure(
                        "scheduler_pump", "owned_pump", "operation_failed"
                    ),
                )
            self._pump_task = None

        if host_flights:
            _done, pending = await asyncio.wait(
                host_flights,
                timeout=max(0.0, deadline - loop.time()),
            )
            if pending:
                self._cleanup_pending = True
                raise CoreRuntimeCleanupPending("host_ingress")
            for task in _done:
                try:
                    task.result()
                except BaseException:
                    pass

        remaining = max(0.0, deadline - loop.time())
        if not await self.admin_operations.wait_for_quiet(
            admin_flights, timeout=remaining
        ):
            self._cleanup_pending = True
            raise CoreRuntimeCleanupPending("admin_operations")

        # Physical job cleanup can wait on resistant work/SQLite. Existing
        # ingress, pump and Admission fences must already be closed first.
        await self._drain_durable_jobs(deadline)

        remaining = max(0.0, deadline - loop.time())
        if remaining <= 0:
            self._cleanup_pending = True
            raise CoreRuntimeCleanupPending("module_cleanup")
        try:
            await self.extension_runtime.close(timeout=remaining)
        except Exception as exc:
            self._cleanup_pending = True
            raise CoreRuntimeCleanupPending("extension_lifecycle") from exc

        remaining = max(0.0, deadline - loop.time())
        if remaining <= 0:
            self._cleanup_pending = True
            raise CoreRuntimeCleanupPending("credential_services")
        try:
            await self.module_services.close_credentials()
        except Exception as exc:
            self._cleanup_pending = True
            raise CoreRuntimeCleanupPending("credential_services") from exc

        remaining = max(0.0, deadline - loop.time())
        if remaining <= 0:
            self._cleanup_pending = True
            raise CoreRuntimeCleanupPending("sqlite_executor")
        try:
            await self.database.executor.close(timeout=remaining)
        except Exception as exc:
            self._cleanup_pending = True
            raise CoreRuntimeCleanupPending("sqlite_executor") from exc

        self._cleanup_pending = False
        self._closed = True
        self.sync_diagnostics.close()
        self.diagnostics.close()
        self._started = False
        return True

    async def _quiesce_admission_gates(self) -> None:
        async with self.lifecycle.admission.mutation("core-runtime-quiesce"):
            for module_id, _module in tuple(self.registry.snapshot().modules.items()):
                try:
                    state = self.lifecycle.state(module_id)
                except Exception:
                    continue
                if state.lifecycle.value == "active" and state.identity is not None:
                    # Close the shared gate and cancel its owned scope now.
                    # ExtensionRuntime remains the sole Lifecycle operation
                    # owner and performs the durable stop after ingress/pump
                    # work has drained.
                    self.lifecycle.admission.close(
                        state.identity, "core_runtime_shutdown"
                    )
                    if state.scope is not None:
                        state.scope.cancel()


def _normalize_bundled_defaults(
    requested: Mapping[str, tuple[str, ...]] | None,
) -> Mapping[str, frozenset[str]]:
    if requested is None:
        return {}
    if not isinstance(requested, Mapping):
        raise TypeError("trusted_bundled_defaults must be a mapping")
    normalized: dict[str, frozenset[str]] = {}
    for module_id, capability_ids in requested.items():
        if (
            type(module_id) is not str
            or module_id.count("/") != 1
            or any(
                _MODULE_IDENTIFIER.fullmatch(part) is None
                for part in module_id.split("/")
            )
        ):
            raise ValueError("trusted bundled module id is invalid")
        if not isinstance(capability_ids, tuple) or not capability_ids:
            raise ValueError("trusted bundled capabilities must be a non-empty tuple")
        if any(
            type(capability_id) is not str
            or _MODULE_IDENTIFIER.fullmatch(capability_id) is None
            for capability_id in capability_ids
        ):
            raise ValueError("trusted bundled capability id is invalid")
        frozen = frozenset(capability_ids)
        if len(frozen) != len(capability_ids):
            raise ValueError("trusted bundled capabilities contain duplicates")
        normalized[module_id] = frozen
    return normalized


def _normalize_bundled_manifests(
    requested: Mapping[str, ModuleManifest] | None,
) -> Mapping[str, ModuleManifest]:
    """Copy exact expected declarations supplied by trusted host composition."""
    validate_contract(requested)
    if requested is None:
        return MappingProxyType({})
    if not isinstance(requested, Mapping):
        raise TypeError("trusted_bundled_manifests must be a mapping")
    normalized: dict[str, ModuleManifest] = {}
    for module_id, manifest in requested.items():
        if (
            type(module_id) is not str
            or module_id.count("/") != 1
            or any(
                _MODULE_IDENTIFIER.fullmatch(part) is None
                for part in module_id.split("/")
            )
        ):
            raise ValueError("trusted bundled module id is invalid")
        if not isinstance(manifest, ModuleManifest):
            raise TypeError("trusted bundled declarations must be ModuleManifest")
        if module_id.split("/", 1)[1] != manifest.module_id:
            raise ValueError("trusted bundled manifest id does not match its key")
        normalized[module_id] = manifest
    return MappingProxyType(normalized)


def _is_subscription_gate_field(manifest: ModuleManifest, field: str) -> bool:
    validate_contract(manifest)
    declarations = tuple(item for item in manifest.config_fields if item.name == field)
    return (
        len(declarations) == 1
        and not declarations[0].sensitive
        and declarations[0].default is True
    )


def _normalize_subscription_gates(
    requested: Mapping[str, TrustedSubscriptionGate] | None,
    manifests: Mapping[str, ModuleManifest],
) -> Mapping[str, TrustedSubscriptionGate]:
    validate_contract(manifests)
    if requested is None:
        return MappingProxyType({})
    if not isinstance(requested, Mapping):
        raise TypeError("trusted subscription gates must be a mapping")
    normalized = dict(requested)
    if normalized and set(normalized) != set(manifests):
        raise ValueError("trusted subscription gates require the complete manifest map")
    for module_id, gate in normalized.items():
        if (
            type(gate) is not TrustedSubscriptionGate
            or gate.manifest != manifests[module_id]
            or type(gate.field) is not str
            or not _is_subscription_gate_field(gate.manifest, gate.field)
            or type(gate.manifest_sha256) is not bytes
            or len(gate.manifest_sha256) != 32
        ):
            raise ValueError("trusted subscription gate declaration is invalid")
    return MappingProxyType(normalized)


def _matches_trusted_bundled_manifest(
    candidate: object, expected: ModuleManifest
) -> bool:
    """Match the complete host-reviewed declaration and reject disk aliases."""
    validate_contract(expected)
    try:
        return (
            isinstance(candidate, ModuleManifest)
            and candidate == expected
            and all(source.credential_ref is None for source in candidate.sources)
        )
    except (AttributeError, TypeError, ValueError):
        return False


def _is_safe_bundled_default(
    module: object, expected_capabilities: frozenset[str]
) -> bool:
    """Require a side-effect-free module with exactly allowlisted capabilities."""
    try:
        if (
            not module.capabilities
            or frozenset(item.capability_id for item in module.capabilities)
            != expected_capabilities
            or module.tools
            or module.schedules
            or module.subscriptions
            or module.config_fields
            or module.collections
        ):
            return False
        # Source declarations are read-only transport policy. Bundled trust is
        # granted by the host only for a byte-exact reviewed package; Core
        # still rejects credentials and leaves undeclared/missing required
        # sources in HealthResolver's capability-level UNKNOWN state.
        if any(source.credential_ref is not None for source in module.sources):
            return False
        if not module.commands:
            return False
        if any(
            command.capability_id not in expected_capabilities
            for command in module.commands
        ):
            return False
        for capability in module.capabilities:
            schema = capability.input_schema
            if (
                capability.effective_origins != (InvocationOrigin.COMMAND,)
                or capability.effect is not CapabilityEffect.READ_ONLY
                or capability.privacy_floor is not PrivacyFloor.PUBLIC
                or capability.required_config
                or capability.required_capabilities
                or schema["type"] != "object"
                or schema["additionalProperties"] is not False
            ):
                return False
        return True
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return False


def _positive_finite(value: object, field: str) -> None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not isfinite(float(value))
        or value <= 0
    ):
        raise ValueError(f"{field} must be finite and positive")


def _require_utc(value: datetime) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
        or value.utcoffset().total_seconds() != 0
    ):
        raise ValueError("UTC clock must return an aware UTC datetime")
    return value.astimezone(UTC)


__all__ = [
    "CoreInvocationOutcome",
    "CoreRuntime",
    "CoreRuntimeCleanupPending",
    "CoreRuntimeFailure",
    "CoreStartupReport",
    "DeploymentCadencePolicy",
    "HostIngress",
]
