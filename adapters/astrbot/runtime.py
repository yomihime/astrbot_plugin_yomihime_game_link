"""One AstrBot-owned CoreRuntime and trusted command ingress per plugin instance."""

from __future__ import annotations

import asyncio
import json
import sys
import weakref
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial, wraps
from pathlib import Path
from secrets import token_urlsafe
from threading import RLock
from time import monotonic, time
from types import MappingProxyType
from typing import Callable

from ...core.contracts.administration import (
    AdminAuthorizationDenied,
    AdminOperation,
    ManagementRecoveryProjection,
)
from ...core.contracts.contexts import valid_bot_self_id
from ...core.contracts.validation_boundary import validate_contract
from ...core.help_catalog import HelpCatalog
from ...core.ports import MessageTarget, RenderedMessage
from ...core.public_errors import public_boundary
from ...extensions.factory_resolver import (
    FilesystemFactorySource,
    PackageFactorySources,
    ReviewedInventoryFactorySource,
    ReviewedSupportLease,
)
from ...extensions.static_page_projection import StaticPageProjection
from ...infrastructure.key_provider import EnvironmentKeyProvider
from ...infrastructure.managed_key_manager import ManagedKeyManager
from ...infrastructure.private_storage import resolve_private_storage
from ...infrastructure.secret_codec import AESGCMSecretCodec
from ...infrastructure.sqlite.database import SQLiteDatabase
from ...infrastructure.sync_diagnostics import measure_stage
from ...presentation.bitmap_worker import render_bitmap
from ...presentation.command_card import CommandCardRenderer
from ...presentation.command_text import project_command_heading
from ...presentation.rendering import GenericDisplayRenderer, RenderingBounds
from ...services.admin_authorization import AdminAuthorizationService
from ...services.authorization_management import AuthorizationManagement
from ...services.configuration.defaults import (
    CORE_CONFIG_FIELDS,
    core_config_target,
    presentation_choices,
)
from ...services.configuration.operations import ConfigurationValueError
from ...services.core_runtime import (
    CoreRuntime,
    CoreRuntimeCleanupPending,
    HostIngress,
    HostIngressUnavailable,
)
from ...services.diagnostics import DiagnosticStore
from ...services.external_installations import ExternalInstallationTrust
from ...services.external_packages import ExternalPackageHost
from ...services.external_source_policies import ExternalSourcePolicies
from ...services.managed_font import ManagedFont
from ...services.source_authorizations import AuthorizationBinding
from ...services.source_credentials import SourceCredentialPolicy
from ...services.trusted_assembly import assemble_reviewed
from ...yomihime_game_link_sdk.contexts import InvocationOrigin
from ...yomihime_game_link_sdk.declarations import PrivacyFloor
from ...yomihime_game_link_sdk.display import DisplayLimits
from ...yomihime_game_link_sdk.errors import (
    AccessDenied,
    InvalidInvocation,
    OperationTimeout,
    ParameterError,
    ServiceUnavailable,
)
from ...yomihime_game_link_sdk.results import ResultStatus
from ...yomihime_game_link_sdk.services import (
    CapabilityHealth,
    ConfigTarget,
    HealthStatus,
)
from ...yomihime_game_link_sdk.subscriptions import ConversationKind, ConversationRef
from .analysis import AstrBotCommandAnalysis
from .bundled import (
    DEFAULT_BUNDLE_SELECTION,
    BundledExtensionError,
    ReviewedBundleSelection,
    install_bundled_package,
    open_installed_builtin,
)
from .command_bridge import AstrBotCommandBridge, CommandHelp, CommandInvocation
from .diagnostics import (
    forward_diagnostic,
    forward_sync_failure,
    forward_sync_trace,
    plugin_diagnostic_logger,
    sync_trace_enabled,
)
from .message_port import (
    AstrBotMessagePort,
    ImageFactory,
    MessageChainFactory,
    PlainFactory,
)
from .page_sessions import HostModulePageSessions
from .subscription_commentary import AstrBotSubscriptionCommentary
from .web_public import (
    HostPublicWebValidator,
    WebPublicRejected,
    origin_configuration,
    project_result,
    validated_bearer,
)

PLUGIN_NAME = "astrbot_plugin_yomihime_game_link"


def _merge_resources(*policies):
    """Union only trusted server-selected resource maps."""
    merged = {}
    for policy in policies:
        for target, names in policy.items():
            merged[target] = frozenset(merged.get(target, ())) | frozenset(names)
    return merged


_INITIALIZING = "服务正在初始化，请稍后重试。"
_UNTRUSTED_EVENT = "无法确认消息来源，命令未执行。"
_OWNER_DIRECT_HINT = "该本人管理命令仅支持私聊，请前往私聊继续。"
_BUNDLE_FAILURE_DIAGNOSTICS = {
    "existing_manifest_mismatch": (
        "现有内置模块清单与发行包不一致。请由管理员核对发行包和受信内容，"
        "恢复完整模块后重载插件。"
    ),
    "unsupported_environment": (
        "内置模块安全扫描需要兼容的 Win32 文件接口、结构布局和本地 NTFS 目录。"
        "请检查文件系统、模块目录路径及宿主运行环境后重载插件。"
    ),
    "volume_query_failed": (
        "内置模块安全扫描无法通过文件句柄读取卷信息。请检查模块目录所在卷是否可用，"
        "以及宿主进程是否具有读取权限。"
    ),
    "package_permission_denied": "插件数据目录访问被拒绝。请由管理员检查目录权限后重载插件。",
    "extension_root_permission_denied": "内置模块目录访问被拒绝。请由管理员检查目录权限后重载插件。",
    "package_root_unavailable": (
        "无法创建内置模块暂存目录。请检查 Windows 长路径支持、目录可用性和磁盘空间后重载插件。"
    ),
    "extension_root_unavailable": (
        "无法创建内置模块目录。请检查目录可用性和磁盘空间后重载插件。"
    ),
    "package_write_failed": (
        "内置模块写入或完整性检查失败。请由管理员核对发行包和目录状态后重载插件。"
    ),
    "bundle_unavailable": "安装原因未能安全确认。请由管理员检查宿主安装日志和发行包后重载插件。",
}


@dataclass(slots=True)
class _MessageReceipt:
    event: weakref.ReferenceType = field(repr=False)
    facts: tuple | None = field(repr=False)
    text: str | None = field(repr=False)
    correlation: str | None = field(repr=False)
    expires: float
    closed: bool = False
    closed_reason: str | None = field(default=None, repr=False)


class _MessageReceipts:
    """Host-private exact-object receipts, bounded including live tombstones."""

    def __init__(self):
        self._clock = monotonic
        self._records = {}
        self._lock = RLock()
        self._closed = False

    @staticmethod
    def _close(receipt, reason):
        if not receipt.closed:
            receipt.closed_reason = reason
        receipt.closed = True
        receipt.text = receipt.facts = receipt.correlation = None

    @staticmethod
    def _closed_failure(receipt):
        if receipt.closed_reason == "expired":
            raise OperationTimeout()
        if receipt.closed_reason == "unavailable":
            raise ServiceUnavailable()
        if receipt.closed_reason == "invalid":
            raise ParameterError("parameters are invalid")

    def _prune(self):
        now = self._clock()
        for key, receipt in self._records.copy().items():
            if receipt.event() is None:
                self._close(receipt, "collected")
                if self._records.get(key) is receipt:
                    del self._records[key]
            elif receipt.expires <= now:
                self._close(receipt, "expired")

    @staticmethod
    @public_boundary("proof")
    def _text(event):
        failed = False
        try:
            value = event.get_message_str()
        except Exception:
            failed = True
        if failed:
            raise ServiceUnavailable()
        if type(value) is not str or len(value) > 16384:
            raise ParameterError("parameters are invalid")
        try:
            valid = len(value.encode("utf-8")) <= 65536
        except UnicodeError:
            valid = False
        if not valid:
            raise ParameterError("parameters are invalid")
        return value

    def invalidate_event(self, event, reason):
        with self._lock:
            self._prune()
            receipt = self._records.get(id(event))
            if receipt is not None and receipt.event() is event:
                self._close(receipt, reason)

    def invalidate(self, receipt, reason):
        with self._lock:
            self._prune()
            event = receipt.event()
            if event is not None and self._records.get(id(event)) is receipt:
                self._close(receipt, reason)

    @public_boundary("proof")
    def live(self, receipt):
        with self._lock:
            self._prune()
            if not isinstance(receipt, _MessageReceipt):
                return False
            event = receipt.event()
            if event is None or self._records.get(id(event)) is not receipt:
                return False
            if receipt.closed:
                self._closed_failure(receipt)
                return False
            return not self._closed

    def check_event(self, event):
        with self._lock:
            self._prune()
            receipt = self._records.get(id(event))
            if receipt is not None and receipt.event() is event:
                if not self.live(receipt):
                    raise AccessDenied("source_revoked")

    @public_boundary("proof")
    def capture(self, event, facts):
        with self._lock:
            self._prune()
            if self._closed:
                raise AccessDenied("source_revoked")
            key = id(event)
            receipt = self._records.get(key)
            if receipt is not None and receipt.event() is event:
                if receipt.closed:
                    self._closed_failure(receipt)
                    raise AccessDenied("source_revoked")
                if receipt.facts != facts:
                    self._close(receipt, "revoked")
                    raise AccessDenied("source_revoked")
                try:
                    text = self._text(event)
                except ParameterError:
                    self._prune()
                    self._close(receipt, "invalid")
                    raise
                except Exception:
                    self._prune()
                    self._close(receipt, "unavailable")
                    raise
                if receipt.text != text:
                    self._close(receipt, "revoked")
                    raise AccessDenied("source_revoked")
                if not self.live(receipt):
                    raise AccessDenied("source_revoked")
                return receipt
            if len(self._records) >= 128:
                raise ServiceUnavailable()
            text = self._text(event)

            def collected(reference):
                with self._lock:
                    current = self._records.get(key)
                    if current is not None and current.event is reference:
                        self._close(current, "collected")
                        del self._records[key]

            failed = False
            try:
                reference = weakref.ref(event, collected)
            except TypeError:
                failed = True
            if failed:
                raise ServiceUnavailable()
            receipt = _MessageReceipt(
                reference, facts, text, token_urlsafe(32), self._clock() + 300
            )
            self._records[key] = receipt
            return receipt

    @public_boundary("proof")
    def current(self, receipt, facts, text, correlation):
        with self._lock:
            if not self.live(receipt):
                return False
            event = receipt.event()
            try:
                valid = (
                    receipt.facts == facts
                    and receipt.text == text
                    and receipt.correlation == correlation
                    and self._text(event) == text
                    and _AstrBotMessageIngress._read_event_facts(event) == facts
                )
            except ParameterError:
                self._prune()
                self._close(receipt, "invalid")
                raise
            except Exception:
                self._prune()
                self._close(receipt, "unavailable")
                raise ServiceUnavailable()
            if not valid:
                self._close(receipt, "revoked")
            return self.live(receipt) and valid

    def close(self):
        with self._lock:
            self._closed = True
            for receipt in self._records.values():
                self._close(receipt, "closed")
            self._records.clear()


@dataclass(frozen=True, slots=True)
class _IngressEvidence:
    seal: object
    event: object = field(repr=False)
    adapter_id: str
    sender_id: str
    conversation_id: str
    conversation_kind: ConversationKind
    origin: InvocationOrigin = InvocationOrigin.COMMAND
    receipt: _MessageReceipt | None = field(default=None, repr=False)
    tool_handle: object | None = field(default=None, repr=False)
    command_text: str | None = field(default=None, repr=False)
    bot_self_id: str | None = field(default=None, repr=False)


class _AstrBotMessageIngress:
    """Private production receiver shared by controlled offline composition.

    Readiness and published tool ownership come only from its trusted owner.
    """

    def __init__(self, seal, receipts, owner_current):
        self._evidence_seal, self._message_receipts = seal, receipts
        self._owner_current = owner_current

    @public_boundary("proof")
    def make(
        self, event: object, *, origin=InvocationOrigin.COMMAND, tool_handle=None
    ) -> HostIngress:
        receipt = None
        if origin is InvocationOrigin.LLM_TOOL:
            from astrbot.core.platform.astr_message_event import AstrMessageEvent

            if not isinstance(event, AstrMessageEvent):
                raise InvalidInvocation()
            self._message_receipts.check_event(event)
            failed = False
            try:
                facts = self._read_event_facts(event)
            except Exception:
                failed = True
            if failed:
                self._message_receipts.invalidate_event(event, "unavailable")
                raise ServiceUnavailable()
            receipt = self._message_receipts.capture(event, facts)
            facts = receipt.facts
        else:
            facts = self._read_event_facts(event)
        adapter, sender, conversation, kind = facts
        bot_self_id = (
            self._receiver(event) if origin is InvocationOrigin.COMMAND else None
        )
        evidence = _IngressEvidence(
            self._evidence_seal,
            receipt.event if receipt else event,
            adapter,
            sender,
            conversation,
            kind,
            origin,
            receipt,
            tool_handle,
            self._message_receipts._text(event)
            if origin is InvocationOrigin.COMMAND
            else None,
            bot_self_id,
        )
        return HostIngress(
            adapter_id=adapter,
            actor_id=f"{adapter}:{sender}",
            conversation_id=conversation,
            delivery_route=adapter,
            conversation_kind=kind,
            evidence=evidence,
            message_text=receipt.text if receipt else None,
            message_correlation=receipt.correlation if receipt else None,
            bot_self_id=bot_self_id,
        )

    def validate(self, origin: InvocationOrigin, ingress: HostIngress) -> bool:
        validate_contract(origin)
        if (
            origin not in (InvocationOrigin.COMMAND, InvocationOrigin.LLM_TOOL)
            or not isinstance(ingress, HostIngress)
            or ingress.grant_reference is not None
            or not isinstance(ingress.evidence, _IngressEvidence)
        ):
            return False
        evidence = ingress.evidence
        if evidence.seal is not self._evidence_seal or evidence.origin is not origin:
            return False
        if origin is InvocationOrigin.LLM_TOOL:
            return self.current(origin, ingress)
        if ingress.message_text is not None or ingress.message_correlation is not None:
            return False
        try:
            facts = self._read_event_facts(evidence.event)
            if self._message_receipts._text(evidence.event) != evidence.command_text:
                return False
            if self._receiver(evidence.event) != evidence.bot_self_id:
                return False
        except Exception:
            return False
        return self._identity_current(ingress, evidence, facts)

    @staticmethod
    def _identity_current(ingress, evidence, facts):
        adapter, sender, conversation, kind = facts
        return (
            facts
            == (
                evidence.adapter_id,
                evidence.sender_id,
                evidence.conversation_id,
                evidence.conversation_kind,
            )
            and ingress.adapter_id == adapter
            and ingress.actor_id == f"{adapter}:{sender}"
            and ingress.conversation_id == conversation
            and ingress.delivery_route == adapter
            and ingress.conversation_kind is kind
            and ingress.bot_self_id == evidence.bot_self_id
        )

    @staticmethod
    def _receiver(event):
        # Only an adapter accessor on the very same event may supply this
        # optional fact. Old adapters and unavailable identities remain usable.
        try:
            getter = getattr(event, "get_self_id", None)
            value = getter() if callable(getter) else None
        except Exception:
            return None
        return value if valid_bot_self_id(value) else None

    def _owned(self, receipt, handle):
        failed = False
        try:
            owned = self._owner_current(handle) is True
        except Exception:
            failed = True
        if failed:
            self._message_receipts.invalidate(receipt, "unavailable")
            raise ServiceUnavailable()
        if not owned:
            self._message_receipts.invalidate(receipt, "revoked")
        return owned

    @public_boundary("proof")
    def current(self, origin, ingress):
        if (
            origin is not InvocationOrigin.LLM_TOOL
            or not isinstance(ingress, HostIngress)
            or ingress.grant_reference is not None
            or not isinstance(ingress.evidence, _IngressEvidence)
        ):
            return False
        evidence = ingress.evidence
        receipt = evidence.receipt
        if (
            evidence.seal is not self._evidence_seal
            or evidence.origin is not origin
            or not isinstance(receipt, _MessageReceipt)
            or evidence.event is not receipt.event
        ):
            return False
        if not self._message_receipts.live(receipt):
            return False
        if not self._owned(receipt, evidence.tool_handle):
            return False
        event = receipt.event()
        from astrbot.core.platform.astr_message_event import AstrMessageEvent

        if not isinstance(event, AstrMessageEvent):
            self._message_receipts.invalidate(receipt, "revoked")
            return False
        failed = False
        try:
            facts = self._read_event_facts(event)
        except Exception:
            failed = True
        if failed:
            self._message_receipts.invalidate(receipt, "unavailable")
            raise ServiceUnavailable()
        if not self._identity_current(ingress, evidence, facts):
            self._message_receipts.invalidate(receipt, "revoked")
            return False
        valid = self._message_receipts.current(
            receipt, facts, ingress.message_text, ingress.message_correlation
        )
        if not self._owned(receipt, evidence.tool_handle):
            return False
        return self._message_receipts.live(receipt) and valid

    @staticmethod
    def _read_event_facts(
        event: object,
    ) -> tuple[str, str, str, ConversationKind]:
        adapter = _event_text(event, "get_platform_id")
        sender = _event_text(event, "get_sender_id")
        conversation = _event_text(event, "get_session_id")
        getter = getattr(event, "get_message_type", None)
        if not callable(getter):
            raise TypeError("event message type is unavailable")
        message_type = getter()
        message_type = getattr(message_type, "value", message_type)
        if message_type == "GroupMessage":
            kind = ConversationKind.GROUP
        elif message_type == "FriendMessage":
            kind = ConversationKind.DIRECT
        else:
            raise ValueError("event message type is unsupported")
        if ":" in adapter:
            raise ValueError("platform id is not a valid AstrBot session component")
        return adapter, sender, conversation, kind


def _owned_core_invocation(method):
    @wraps(method)
    async def invoke(self, *args, **kwargs):
        from contextlib import nullcontext

        from ...services.runtime_effect_gate import invocation_guard

        gate = getattr(self, "_hot_gate", None)
        with invocation_guard(gate) if gate is not None else nullcontext():
            if gate is not None:
                gate.check()
            return await method(self, *args, **kwargs)

    return invoke


class AstrBotRuntime:
    """Own a single Core runtime, its module pump and the AstrBot output port."""

    def __init__(
        self,
        context: object,
        *,
        plugin_root: str | Path,
        data_dir: str | Path,
        installed_release=None,
        config: Mapping[str, object] | None = None,
        plain_factory: PlainFactory | None = None,
        chain_factory: MessageChainFactory | None = None,
        image_factory: ImageFactory | None = None,
        core_factory: Callable[..., CoreRuntime] = CoreRuntime,
        http_transport_factory: Callable[[], object] | None = None,
        player_issuers=(),
        font_manager_factory=ManagedFont,
        bundled_selection: ReviewedBundleSelection | None = DEFAULT_BUNDLE_SELECTION,
    ) -> None:
        if context is None:
            raise TypeError("AstrBot Context is required")
        self._context = context
        self._diagnostic_logger = plugin_diagnostic_logger(PLUGIN_NAME)
        if (
            bundled_selection is not None
            and type(bundled_selection) is not ReviewedBundleSelection
        ):
            raise TypeError("trusted reviewed bundle selection required")
        self._bundled_selection = bundled_selection
        self._web_state, self._web_origin = origin_configuration(config)
        self._web_validator: HostPublicWebValidator | None = None
        self._config_snapshot = None
        self._config_error: str | None = None
        # Injected Host config is hydrated and cannot establish raw key presence.
        self._plugin_root = Path(plugin_root)
        # Credential authority has its own reviewed release input. Malformed
        # policy aborts initialization; UI fallback cannot grant credentials.
        self._external_source_policies = ExternalSourcePolicies.load(
            self._plugin_root, installed_release
        )
        self._source_authorizations = AuthorizationManagement(
            self._external_source_policies
        )
        try:
            self._static_page_projection = StaticPageProjection.load(
                self._plugin_root, installed_release
            )
        except (OSError, ValueError, TypeError):
            # A malformed optional UI composition cannot grant external pages.
            self._static_page_projection = StaticPageProjection()
        self._data_dir = Path(data_dir)
        self._plain_factory = plain_factory
        self._chain_factory = chain_factory
        self._image_factory = image_factory
        self._managed_font = font_manager_factory(
            self._data_dir / "resources" / "fonts"
        )
        self._command_cards = CommandCardRenderer(
            font_provider_factory=self._managed_font.provider,
            bitmap_timing=lambda: measure_stage("bitmap_render"),
        )
        self._message_port = None
        self._help_image_count = 0
        self._help_tasks = set()
        self._core_factory = core_factory
        if http_transport_factory is not None and not callable(http_transport_factory):
            raise TypeError("http_transport_factory must be callable")
        self._player_issuers = tuple(player_issuers)
        self._http_transport_factory = http_transport_factory
        self._lock = asyncio.Lock()
        self._evidence_seal = object()
        self._message_receipts = _MessageReceipts()
        self._message_ingress = _AstrBotMessageIngress(
            self._evidence_seal, self._message_receipts, self._tool_owner_current
        )
        self._core: CoreRuntime | None = None
        self._bridge: AstrBotCommandBridge | None = None
        self._tool_publisher = None
        self._private_storage_guard = None
        self._page_sessions = HostModulePageSessions()
        self._http_transport: object | None = None
        self._transport_closed = False
        self._trusted_bundle = False
        self._assembly = None
        self._assembly_lease = None
        self._bundle_failure_reason: str | None = None
        self._source_credential_policies: tuple[SourceCredentialPolicy, ...] = ()
        self._ready = False
        self._generation = 0
        self._closing = False
        self._admin_source = None
        self._credential_admin_source = None
        self._key_admin_source = None
        self._module_admin_source = None
        self._extension_host = None
        self._installation_trust = None

    @property
    def extension_host(self):
        """Public outer-plugin bridge; unavailable until this Core is ready."""
        return self._extension_host if self.ready else None

    def _external_packages_changed(self):
        """Reissue exact management policies after Host-selected owners change."""
        core = self._core
        if core is None or self._closing:
            return
        self._refresh_external_public_web_bindings()
        if getattr(core, "jobs", None) is not None:
            core.jobs.notify_changed()
        for source in (
            self._admin_source,
            self._module_admin_source,
            self._credential_admin_source,
        ):
            if source is not None:
                core.admin_authorization.unregister_source(source)
        self._admin_source = core.admin_authorization.register_source(
            "astrbot-dashboard",
            resources=_merge_resources(
                core.admin_operations.ordinary_resources(),
                core.admin_operations.legacy_config_resources(),
            ),
            operations={
                AdminOperation.READ_CONFIG,
                AdminOperation.UPDATE_CONFIG,
                AdminOperation.RECOVER_CONFIG,
            },
        )
        try:
            resources = core.admin_operations.module_resources()
        except AdminAuthorizationDenied:
            self._module_admin_source = None
        else:
            self._module_admin_source = core.admin_authorization.register_source(
                "astrbot-dashboard-modules",
                resources=resources,
                operations={
                    AdminOperation.LIST_MODULES,
                    AdminOperation.SET_ENABLED,
                    AdminOperation.UNLOAD_MODULE,
                },
            )
        credential_resources = core.admin_operations.credential_resources()
        self._credential_admin_source = (
            core.admin_authorization.register_source(
                "astrbot-dashboard-source-credentials",
                resources=credential_resources,
                operations={AdminOperation.READ_CONFIG, AdminOperation.UPDATE_CONFIG},
            )
            if credential_resources
            else None
        )
        if self._tool_publisher is not None:
            self._tool_publisher.publish()

    def management_current(self, core, source):
        return (
            core is self._core
            and source is not None
            and (
                source is self._admin_source
                or source is self._credential_admin_source
                or source is self._key_admin_source
                or source is self._module_admin_source
            )
            and not self._closing
            and self._installation_current()
            and getattr(core, "management_available", False) is True
        )

    def _external_page_bindings(self):
        host = getattr(self, "_independent_packages", None) or getattr(
            self, "_extension_host", None
        )
        return host.page_manifest_bindings() if host is not None else {}

    def _external_projection(self):
        host = getattr(self, "_independent_packages", None) or getattr(
            self, "_extension_host", None
        )
        return host.page_projection() if host is not None else StaticPageProjection()

    def _refresh_external_public_web_bindings(self):
        """One synchronous, fail-closed publication from captured live owners."""
        validator = self._web_validator
        core = self._core
        if validator is None or core is None:
            return
        try:
            host = getattr(self, "_independent_packages", None) or self._extension_host
            bindings = {}
            if host is not None:
                manifests = host.page_manifest_bindings()
                projection = self._external_projection()
                for endpoint, page in host.public_web_page_bindings().items():
                    owner = page.target[0]
                    package_id = owner.partition("/")[0]
                    if (
                        manifests.get(package_id) is not None
                        and projection.permits(owner, manifests, page.manifest)
                        and page.current() is True
                    ):
                        bindings[endpoint] = (page.target, page.lease, page.current)
            deployment = frozenset(value[0] for value in bindings.values())
            # Only declared read-only dependencies of an exact deployed parent
            # can derive web contexts. They gain no independently routable page.
            from ...core.policy import supports_public_read_only

            dependencies = set(deployment)
            pending = list(deployment)
            while pending:
                owner, capability_id = pending.pop()
                module = core.registry.snapshot().modules.get(owner)
                if module is None or not core.registry.is_active(module):
                    continue
                capability = next(
                    (
                        item
                        for item in module.manifest.capabilities
                        if item.capability_id == capability_id
                    ),
                    None,
                )
                if capability is None:
                    continue
                for reference in capability.required_capabilities:
                    target = (reference.module_id, reference.capability_id)
                    if target in dependencies:
                        continue
                    child = core.registry.snapshot().modules.get(reference.module_id)
                    if child is None or not core.registry.is_active(child):
                        continue
                    if reference.module_id.partition("/")[
                        0
                    ] in manifests and not projection.permits(
                        reference.module_id, manifests, child.manifest
                    ):
                        continue
                    declared = next(
                        (
                            item
                            for item in child.manifest.capabilities
                            if item.capability_id == reference.capability_id
                        ),
                        None,
                    )
                    if (
                        supports_public_read_only(declared)
                        and InvocationOrigin.WEB_PUBLIC in declared.effective_origins
                    ):
                        dependencies.add(target)
                        pending.append(target)
                        if len(dependencies) > 128:
                            raise ValueError(
                                "public dependency deployment exceeds budget"
                            )
            deployment = frozenset(dependencies)
            # Neither operation awaits or invokes owner callbacks. If either
            # rejects the fully constructed snapshot, withdraw external access.
            core.issuer._replace_external_public_web_capabilities(deployment)
            selected_timeouts = getattr(
                getattr(self, "_external_source_policies", None),
                "capability_timeouts",
                {},
            )
            route_targets = {value[0] for value in bindings.values()}
            validator.replace_external_bindings(
                bindings,
                **(
                    {
                        "capability_timeouts": {
                            target: seconds
                            for target, seconds in selected_timeouts.items()
                            if target in route_targets
                        }
                    }
                    if selected_timeouts
                    else {}
                ),
            )
        except BaseException:
            core.issuer._replace_external_public_web_capabilities(frozenset())
            validator.replace_external_bindings({})
            raise

    def _external_page_permitted(self, owner, manifest=None):
        projection = self._external_projection()
        bindings = self._external_page_bindings()
        return (projection or StaticPageProjection()).permits(owner, bindings, manifest)

    def management_entry(self, *, credentials=False, modules=False, master_key=False):
        source = (
            self._module_admin_source
            if modules
            else self._key_admin_source
            if master_key
            else self._credential_admin_source
            if credentials
            else self._admin_source
        )
        if not self.management_current(self._core, source) or source is None:
            raise AdminAuthorizationDenied
        return self._core, source

    @_owned_core_invocation
    async def installation_operation(self, action, data, context):
        core, source = self.management_entry(modules=True)
        resources = core.admin_operations.module_resources()
        controller = getattr(self, "_hot_update_admin", None)
        if action == "bootstrap":
            if data != {}:
                return {"ok": False, "error": {"code": "invalid_request"}}
            if controller is None:
                return {"ok": False, "error": {"code": "hot_update_unavailable"}}
            source.check(context, AdminOperation.LIST_MODULES, resources)
            # Only this authenticated read learns the epoch. Mutations retain
            # the exact browser epoch and are checked by the controller.
            grant = await core.admin_authorization.authorize(
                AdminOperation.LIST_MODULES,
                invocation=None,
                context=context,
                resources=resources,
            )
            return await controller.request(
                "status", {"core_epoch": controller._epoch()}, grant=grant
            )
        if controller is not None and action in {
            "status",
            "inspect",
            "retry",
            "package-approve",
            "package-revoke",
            "artifact-approve",
            "artifact-revoke",
            "publisher-enroll",
            "publisher-revoke",
        }:
            operation = (
                AdminOperation.LIST_MODULES
                if action in {"status", "inspect"}
                else AdminOperation.SET_ENABLED
            )
            if not self.management_current(core, source):
                raise AdminAuthorizationDenied
            source.check(context, operation, resources)
            grant = await core.admin_authorization.authorize(
                operation, invocation=None, context=context, resources=resources
            )
            return await controller.request(action, data, grant=grant)
        if action not in {"module-install-plan", "module-install-approve"}:
            return {"ok": False, "error": {"code": "hot_update_unavailable"}}
        operation = (
            AdminOperation.LIST_MODULES
            if action == "module-install-plan"
            else AdminOperation.SET_ENABLED
        )

        def guard():
            if not self.management_current(core, source):
                raise AdminAuthorizationDenied
            source.check(context, operation, resources)

        @contextmanager
        def commit_fence():
            with source.fence(context, operation, resources):
                guard()
                yield

        guard()
        trust = self._installation_trust
        if trust is None:
            raise AdminAuthorizationDenied
        required = {"plugin_name", "package_id"}
        if action == "module-install-plan":
            if set(data) != required:
                raise ValueError("invalid installation plan")
            result = await trust.plan(data["plugin_name"], data["package_id"])
        else:
            if set(data) != required | {"plan_id", "expected_revision"}:
                raise ValueError("invalid installation approval")
            result = await trust.approve(
                data["plugin_name"],
                data["package_id"],
                plan_id=data["plan_id"],
                expected_revision=data["expected_revision"],
                actor=context.adapter_id + ":" + context.session_id,
                current=guard,
                commit_fence=commit_fence,
            )
        guard()
        return result

    async def _module_job_operation(
        self, action, data, *, core, binding, subject, current, check
    ):
        import base64

        from ...services.extension_permissions import plain
        from ...yomihime_game_link_sdk.jobs import JobRequest

        identity = {"owner", "page", "runtime_id", "module_epoch", "page_session"}

        def guard():
            if (
                not current()
                or core is not self._core
                or not core.registry.is_active(
                    core.registry.snapshot().module(binding.owner)
                )
            ):
                return False
            identity_now = core.lifecycle.current_identity(binding.owner)
            return (
                identity_now is not None
                and identity_now.runtime_id == binding.runtime_id
                and identity_now.module_epoch == binding.module_epoch
                and self._external_page_permitted(
                    binding.owner,
                    core.registry.snapshot().module(binding.owner).manifest,
                )
            )

        bound = await core.jobs.for_dashboard(
            subject=subject, module_id=binding.owner, current=guard
        )
        if action == "module-job-submit":
            if (
                set(data) - identity - {"request"}
                or type(data.get("request")) is not dict
                or set(data["request"])
                - {"handler_id", "parameters", "idempotency_key"}
            ):
                raise ValueError("invalid job request")
            result = await bound.submit(JobRequest(**data["request"]))
        elif action in {"module-job-status", "module-job-resource"}:
            required = (
                {"job_id", "asset_id"} if action.endswith("resource") else {"job_id"}
            )
            if set(data) != identity | required:
                raise ValueError("invalid job selector")
            if action.endswith("resource"):
                mime, content = await bound.read_result_asset(
                    data["job_id"], data["asset_id"]
                )
                result = {
                    "media_type": mime,
                    "base64": base64.b64encode(content).decode("ascii"),
                }
            else:
                result = await bound.status(data["job_id"])
        elif action == "module-job-result":
            if (
                set(data) - identity - {"job_id", "cursor", "page_size"}
                or "job_id" not in data
            ):
                raise ValueError("invalid job result selector")
            result = await bound.result(
                data["job_id"],
                cursor=data.get("cursor"),
                page_size=data.get("page_size", 20),
            )
        elif action in {"module-job-cancel", "module-job-retry"}:
            if set(data) != identity | {"job_id", "expected_revision"}:
                raise ValueError("invalid job mutation")
            method = bound.cancel if action.endswith("cancel") else bound.retry
            result = await method(
                data["job_id"], expected_revision=data["expected_revision"]
            )
        else:
            raise ValueError("unknown job operation")
        await check(binding.owner, binding.page, binding.module_epoch, action)
        return plain(result)

    async def _module_invoke_operation(
        self, action, data, *, core, binding, raw, expiry, bearer, current, check
    ):
        """A Dashboard page grant, never the optional external-origin ingress."""
        from .web_public import invocation_envelope

        identity = {"owner", "page", "runtime_id", "module_epoch", "page_session"}
        if set(data) != identity | {"capability_id", "parameters"}:
            raise ValueError("invalid module query")
        try:
            owner, page, capability, parameters = invocation_envelope(
                json.dumps(
                    {
                        key: data[key]
                        for key in ("owner", "page", "capability_id", "parameters")
                    }
                ).encode("utf-8")
            )
        except WebPublicRejected:
            raise ValueError("invalid module query") from None
        declared = next(
            item
            for item in core.registry.snapshot().module(binding.owner).manifest.pages
            if item.route_id == binding.page
        )
        if capability != declared.capability_id or not current():
            raise AdminAuthorizationDenied
        validator = self._web_validator
        if validator is None:
            raise AdminAuthorizationDenied
        connected = True

        def live():
            return connected and current()

        endpoint = (owner, page, capability)
        try:
            ticket = validator.begin(endpoint, bearer, expiry, current=live)
        except WebPublicRejected:
            if not live():
                raise AdminAuthorizationDenied from None
            raise RuntimeError("module query unavailable") from None
        try:
            facts = validator.deadline_facts(ticket)
            route = validator.route_for(ticket, endpoint)
            state = (validator, ticket, core, self._generation, facts)
            task = asyncio.current_task()
            watcher_stop = False

            async def disconnect():
                nonlocal connected
                while not watcher_stop:
                    disconnected = await raw.is_disconnected()
                    if watcher_stop:
                        return
                    if disconnected:
                        connected = False
                        task.cancel()
                        return
                    await asyncio.sleep(0.02)

            def fence():
                if (
                    not live()
                    or validator is not self._web_validator
                    or facts[0] <= monotonic()
                    or facts[1] <= time()
                ):
                    raise AdminAuthorizationDenied
                try:
                    validator.require_route_current(endpoint, route)
                except WebPublicRejected:
                    raise AdminAuthorizationDenied from None

            watcher = asyncio.create_task(
                disconnect(), name="ygl:module-invoke-disconnect"
            )
            try:
                result = await asyncio.wait_for(
                    self.invoke_public_web(
                        state, endpoint, parameters, images=action == "module-preview"
                    ),
                    timeout=max(0, validator.remaining(ticket)),
                )
                await check(binding.owner, binding.page, binding.module_epoch, action)
                fence()
                return result
            except WebPublicRejected as error:
                fence()
                if error.args == ("request_rejected",):
                    raise ValueError("invalid module query") from None
                raise RuntimeError("module query unavailable") from None
            finally:
                primary_error = sys.exception()
                watcher_stop = True
                cancellation_pending = False
                watcher_error = None
                try:
                    watcher.cancel()
                    try:
                        await watcher
                    except asyncio.CancelledError:
                        cancellation_pending = task.cancelling() > 0
                    except Exception as error:
                        watcher_error = error
                    cancellation_pending = cancellation_pending or task.cancelling() > 0
                    if not cancellation_pending and not isinstance(
                        primary_error, asyncio.CancelledError
                    ):
                        fence()
                        if primary_error is None and watcher_error is not None:
                            raise watcher_error
                finally:
                    validator.revoke(ticket)
                if cancellation_pending and not isinstance(
                    primary_error, asyncio.CancelledError
                ):
                    raise asyncio.CancelledError
        except WebPublicRejected:
            if not live():
                raise AdminAuthorizationDenied from None
            raise RuntimeError("module query unavailable") from None
        finally:
            validator.revoke(ticket)

    @_owned_core_invocation
    async def module_page_operation(self, action, data, *, request):
        """Bind a real Dashboard session to a current, selected module page.

        AstrBot's parent bridge sends an ordinary Dashboard JWT, not a signed
        originating-DOM claim. The server selects its sole published root;
        body owner/page are selectors intersected with current trusted policy.
        No asset token, client pageName, Referer, or API key grants authority.
        """
        from ...services.module_pages import ModulePageGrant, module_page_operation
        from ...yomihime_game_link_sdk import ConfigTarget
        from .admin_pages import _DashboardRequestFence
        from .web_admin import verified_dashboard_request

        actions = {
            "module-config-current",
            "module-config-save",
            "module-config-clear",
            "module-credential-status",
            "module-credential-replace",
            "module-credential-clear",
            "module-credential-authorize",
            "module-page-session",
            "module-page-session-close",
            "module-page-assets",
            "module-invoke",
            "module-preview",
            "module-job-submit",
            "module-job-status",
            "module-job-result",
            "module-job-cancel",
            "module-job-retry",
            "module-job-resource",
        }
        if action not in actions or type(data) is not dict:
            raise AdminAuthorizationDenied
        path = f"/api/plug/{PLUGIN_NAME}/admin/{action}"
        raw, subject, expiry = verified_dashboard_request(request, path)
        dashboard_fence = _DashboardRequestFence(request, path, raw, subject, expiry)
        bearer_digest = self._page_sessions.bearer_digest(
            request.headers.getlist("authorization")[0].split(" ", 1)[1]
        )
        credential = action.startswith("module-credential-")
        core, source = self.management_entry(credentials=credential)
        generation = self._generation
        alive = True

        def request_current():
            return (
                alive
                and generation == self._generation
                and self.ready
                and self.management_current(core, source)
                and dashboard_fence.current(raw)
            )

        bootstrap = action in {"module-page-session", "module-page-assets"}
        if action == "module-page-session-close":
            if set(data) != {"page_session"}:
                raise ValueError("invalid page session close")
            lineage = self._page_sessions.revoke(
                data["page_session"], subject=subject, bearer_digest=bearer_digest
            )
            if lineage is not None:
                self._source_authorizations.invalidate(page_session_id=lineage)
            if not request_current():
                raise AdminAuthorizationDenied
            return {"closed": True}
        if bootstrap:
            required = {"owner", "page", "runtime_id", "module_epoch"}
            optional = {"previous_session"}
            if action == "module-page-session":
                optional.add("relative_expiry")
            if (
                not required <= data.keys()
                or data.keys() - required - optional
                or data.get("relative_expiry", True) is not True
            ):
                raise ValueError("invalid page session request")
        elif type(data.get("page_session")) is not str:
            raise AdminAuthorizationDenied
        operation = (
            AdminOperation.READ_CONFIG
            if action in {"module-config-current", "module-credential-status"}
            else AdminOperation.UPDATE_CONFIG
        )

        def binding_now(owner, page, epoch):
            if (
                type(owner) is not str
                or type(page) is not str
                or type(epoch) is not int
            ):
                raise AdminAuthorizationDenied
            module = core.registry.snapshot().modules.get(owner)
            if (
                module is None
                or not self._external_page_permitted(owner, module.manifest)
                or not module.enabled
                or module.epoch != epoch
                or not core.registry.is_active(module)
            ):
                raise AdminAuthorizationDenied
            state = core.lifecycle.state(owner)
            identity = core.lifecycle.current_identity(owner)
            declared = next(
                (item for item in module.manifest.pages if item.route_id == page), None
            )
            if (
                identity is None
                or identity is not state.identity
                or identity.module_epoch != epoch
                or state.lifecycle.value != "active"
                or declared is None
                or declared.access != "public_web"
            ):
                raise AdminAuthorizationDenied
            target = ConfigTarget(core.admin_operations.config_principal_id, owner)
            ordinary = core.admin_operations.ordinary_resources().get(target, ())
            credentials = core.admin_operations.credential_resources(active=True).get(
                target, ()
            )
            return ModulePageGrant(
                owner,
                page,
                identity.runtime_id,
                epoch,
                frozenset(declared.config_fields) & frozenset(ordinary),
                frozenset(declared.credential_fields) & frozenset(credentials),
            )

        async def check_page_binding(owner, page, epoch, actual_action):
            if actual_action != action or not request_current():
                raise AdminAuthorizationDenied
            if await raw.is_disconnected() or not request_current():
                raise AdminAuthorizationDenied
            binding = binding_now(owner, page, epoch)
            if not bootstrap:
                self._page_sessions.require(
                    data["page_session"],
                    subject=subject,
                    bearer_digest=bearer_digest,
                    binding=binding,
                    generation=generation,
                )
            return binding

        binding = await check_page_binding(
            data.get("owner"), data.get("page"), data.get("module_epoch"), action
        )
        if data.get("runtime_id") != binding.runtime_id:
            raise AdminAuthorizationDenied
        if action == "module-page-assets":
            host = getattr(self, "_independent_packages", None) or self._extension_host
            if host is None:
                raise AdminAuthorizationDenied
            result = host.page_assets(binding.owner, binding.page)
            await check_page_binding(
                binding.owner, binding.page, binding.module_epoch, action
            )
            return result
        if action in {"module-invoke", "module-preview"}:

            def query_current():
                if not request_current():
                    return False
                try:
                    current_binding = binding_now(
                        binding.owner, binding.page, binding.module_epoch
                    )
                    self._page_sessions.require(
                        data["page_session"],
                        subject=subject,
                        bearer_digest=bearer_digest,
                        binding=current_binding,
                        generation=generation,
                    )
                    return (
                        current_binding == binding
                        and data.get("runtime_id") == binding.runtime_id
                        and any(
                            page.route_id == binding.page
                            and page.capability_id == data.get("capability_id")
                            for page in core.registry.snapshot()
                            .module(binding.owner)
                            .manifest.pages
                        )
                    )
                except Exception:
                    return False

            return await self._module_invoke_operation(
                action,
                data,
                core=core,
                binding=binding,
                raw=raw,
                expiry=expiry,
                bearer=request.headers.getlist("authorization")[0].split(" ", 1)[1],
                current=query_current,
                check=check_page_binding,
            )
        if action.startswith("module-job-"):
            return await self._module_job_operation(
                action,
                data,
                core=core,
                binding=binding,
                subject=subject,
                current=request_current,
                check=check_page_binding,
            )
        target = ConfigTarget(core.admin_operations.config_principal_id, binding.owner)
        if bootstrap:
            # Authentication alone does not establish field rights. Mint only
            # after ordinary and credential resources independently authorize.
            for fields, source_credentials in (
                (binding.config_fields, False),
                (binding.credential_fields, True),
            ):
                if not fields:
                    continue
                current_core, field_source = self.management_entry(
                    credentials=source_credentials
                )
                if current_core is not core:
                    raise AdminAuthorizationDenied
                context = field_source.issue(
                    subject=subject,
                    request=raw,
                    expiry=expiry,
                    operations={
                        AdminOperation.READ_CONFIG,
                        AdminOperation.UPDATE_CONFIG,
                    },
                    resources={target: fields},
                    live=lambda actual: (
                        actual is raw
                        and alive
                        and generation == self._generation
                        and self.ready
                        and self.management_current(core, field_source)
                    ),
                )
                try:
                    for granted_operation in (
                        AdminOperation.READ_CONFIG,
                        AdminOperation.UPDATE_CONFIG,
                    ):
                        await core.admin_authorization.authorize(
                            granted_operation,
                            invocation=None,
                            context=context,
                            resources={target: fields},
                        )
                    current_binding = await check_page_binding(
                        binding.owner, binding.page, binding.module_epoch, action
                    )
                    if current_binding != binding:
                        raise AdminAuthorizationDenied
                finally:
                    field_source.end(context)
            result = self._page_sessions.issue(
                subject=subject,
                bearer_digest=bearer_digest,
                binding=binding,
                generation=generation,
                expiry=expiry,
                previous_session=data.get("previous_session"),
                relative_expiry=data.get("relative_expiry", False),
            )
            try:
                if (
                    not request_current()
                    or binding_now(binding.owner, binding.page, binding.module_epoch)
                    != binding
                ):
                    raise AdminAuthorizationDenied
                self._page_sessions.require(
                    result["page_session"],
                    subject=subject,
                    bearer_digest=bearer_digest,
                    binding=binding,
                    generation=generation,
                )
            except BaseException:
                self._page_sessions.revoke(
                    result["page_session"], subject=subject, bearer_digest=bearer_digest
                )
                raise
            return result

        resources = {
            target: binding.credential_fields if credential else binding.config_fields
        }

        def still_current(actual):
            if actual is not raw or not request_current():
                return False
            try:
                current = binding_now(binding.owner, binding.page, binding.module_epoch)
                self._page_sessions.require(
                    data["page_session"],
                    subject=subject,
                    bearer_digest=bearer_digest,
                    binding=current,
                    generation=generation,
                )
                return current == binding
            except Exception:
                return False

        authorization = source.issue(
            subject=subject,
            request=raw,
            expiry=expiry,
            # Authorization flows read the selected credential revision before
            # any exchange, then retain separate UPDATE authority for commit.
            operations={operation, AdminOperation.READ_CONFIG}
            if action == "module-credential-authorize"
            else {operation},
            resources=resources,
            live=still_current,
        )
        task = asyncio.current_task()
        watcher_stop = False

        async def disconnect():
            nonlocal alive
            while alive and not watcher_stop:
                disconnected = await raw.is_disconnected()
                if watcher_stop:
                    return
                if disconnected:
                    alive = False
                    source.end(authorization)
                    task.cancel()
                    return
                await asyncio.sleep(0.02)

        watcher = asyncio.create_task(disconnect(), name="ygl:module-page-disconnect")
        try:
            if action == "module-credential-authorize":
                result = await self._module_source_authorization(
                    core,
                    data,
                    binding=binding,
                    subject=subject,
                    bearer_digest=bearer_digest,
                    authorization=authorization,
                    source=source,
                    current=still_current,
                    raw=raw,
                )
            else:
                result = await module_page_operation(
                    core.admin_operations,
                    action,
                    {
                        key: value
                        for key, value in data.items()
                        if key != "page_session"
                    },
                    authorization=authorization,
                    runtime_id=binding.runtime_id,
                    check_page_binding=check_page_binding,
                    descriptor_choices=presentation_choices,
                )
            await check_page_binding(
                binding.owner, binding.page, binding.module_epoch, action
            )
            source.check(authorization, operation, resources)
            return result
        except Exception:
            # A coordinator may wrap a rejected SQLite CAS as a configuration
            # failure after rolling it back. Recheck the same Host proof on the
            # error path as well; its commit fence remains the write authority.
            if not still_current(raw):
                raise AdminAuthorizationDenied from None
            raise
        finally:
            # Joining can await after a result or a primary failure. Keep its
            # proof live until the final synchronous check, while stopping the
            # monitor independently when AnyIO consumes its cancellation.
            primary_error = sys.exception()
            watcher_stop = True
            cancellation_pending = False
            watcher_error = None
            try:
                watcher.cancel()
                try:
                    await watcher
                except asyncio.CancelledError:
                    cancellation_pending = task is not None and task.cancelling() > 0
                except Exception as error:
                    watcher_error = error
                cancellation_pending = cancellation_pending or (
                    task is not None and task.cancelling() > 0
                )
                if not cancellation_pending and not isinstance(
                    primary_error, asyncio.CancelledError
                ):
                    if not still_current(raw):
                        raise AdminAuthorizationDenied from None
                    source.check(authorization, operation, resources)
                    if primary_error is None and watcher_error is not None:
                        raise watcher_error
            finally:
                try:
                    alive = False
                    source.end(authorization)
                finally:
                    if cancellation_pending:
                        raise asyncio.CancelledError

    async def _module_source_authorization(
        self,
        core,
        data,
        *,
        binding,
        subject,
        bearer_digest,
        authorization,
        source,
        current,
        raw,
    ):
        expected = {
            "owner",
            "page",
            "runtime_id",
            "module_epoch",
            "page_session",
            "flow_id",
            "step",
            "session_id",
            "expected_revision",
        }
        if (
            set(data) != expected
            or type(data["expected_revision"]) is not int
            or data["expected_revision"] < 1
        ):
            raise ValueError("invalid authorization request")
        definitions = self._external_source_policies.authorizations.get(
            binding.owner, {}
        )
        flow = definitions.get(data["flow_id"])
        if flow is None or flow["credential_field"] not in binding.credential_fields:
            raise AdminAuthorizationDenied
        page = self._page_sessions.require(
            data["page_session"],
            subject=subject,
            bearer_digest=bearer_digest,
            binding=binding,
            generation=self._generation,
        )
        target = ConfigTarget(core.admin_operations.config_principal_id, binding.owner)
        material_binding = AuthorizationBinding(
            binding.owner,
            subject + ":" + bearer_digest.hex(),
            page.lineage_id,
            binding.runtime_id,
            binding.module_epoch,
            data["expected_revision"],
        )

        manager = getattr(self, "_independent_packages", None)
        effect_guard = (
            manager.guard_for_owner(binding.owner)
            if manager is not None and not binding.owner.startswith("ygl_core/")
            else getattr(self, "_hot_gate", None)
        )

        async def guard():
            if effect_guard is not None:
                effect_guard.check()
            if not current(raw):
                raise AdminAuthorizationDenied
            source.check(
                authorization,
                AdminOperation.UPDATE_CONFIG,
                {target: binding.credential_fields},
            )
            grant = await core.admin_authorization.authorize(
                AdminOperation.READ_CONFIG,
                invocation=None,
                context=authorization,
                resources={target: binding.credential_fields},
            )
            snapshot = await core.admin_operations._config_repository.current(
                target,
                grant=grant,
                operation=AdminOperation.READ_CONFIG,
            )
            if snapshot.revision != material_binding.expected_revision:
                from ...core.ports import RevisionConflict

                raise RevisionConflict(
                    "source.authorization",
                    material_binding.expected_revision,
                    snapshot.revision,
                )
            if not current(raw):
                raise AdminAuthorizationDenied

        async def commit(material):
            await guard()
            update = {
                "field": flow["credential_field"],
                "mode": "replace" if material else "clear",
            }
            if material:
                update["value"] = material
            return await core.admin_operations.credential_update(
                {
                    "module_id": binding.owner,
                    "expected_revision": material_binding.expected_revision,
                    "updates": [update],
                },
                authorization=authorization,
            )

        cached = core.module_services._http_by_module.get(binding.owner)
        if cached is None:
            raise AdminAuthorizationDenied
        from contextlib import nullcontext

        from ...services.runtime_effect_gate import invocation_guard

        with (
            invocation_guard(effect_guard)
            if effect_guard is not None
            else nullcontext()
        ):
            return await self._source_authorizations.execute(
                binding=material_binding,
                flow_id=data["flow_id"],
                step=data["step"],
                session_id=data["session_id"],
                guard=guard,
                commit=commit,
                http=cached[1],
            )

    @_owned_core_invocation
    async def recover_management(
        self, core, revisions, *, authorization
    ) -> ManagementRecoveryProjection:
        async with self._lock:
            current, source = self.management_entry()
            if current is not core or not core.configuration_blocked:
                # Reject a recovery request against an already-running Core before
                # entering startup-failure cleanup; rejection must not stop it.
                raise AdminAuthorizationDenied
            try:
                result = await core.recover_management(
                    revisions,
                    authorization=authorization,
                )
            except BaseException:
                # A preparatory failure retains only a healthy foundation;
                # failures after business startup require complete cleanup.
                if not core.configuration_blocked:
                    source.close()
                    await self._close_owned_runtime()
                raise
            if not self.management_current(core, source):
                raise AdminAuthorizationDenied
            self._config_error = None
            self._bridge = AstrBotCommandBridge(
                core.registry,
                catalog=HelpCatalog(
                    health_query=core.health_resolver.current,
                    active_query=core.registry.is_active,
                ),
            )
            self._ready = True
            await self._publish_tools_or_close(core)
            return result

    @property
    def core_runtime(self) -> CoreRuntime | None:
        """Expose the owned instance for lifecycle diagnostics and host tests."""
        return self._core

    @property
    def ready(self) -> bool:
        return self._ready and self._installation_current()

    def _installation_current(self):
        generation = getattr(self, "_hot_generation", None)
        guard = getattr(generation, "installation_guard", None)
        return guard is None or guard()

    def public_web_status(self) -> dict:
        return {
            "schema_version": 1,
            "configuration": self._web_state,
            "origin": self._web_origin,
            "entry_ready": self._web_origin is not None
            and self._web_current(self._core, self._generation),
        }

    def _web_current(self, core: object, generation: int) -> bool:
        return (
            core is not None
            and core is self._core
            and generation == self._generation
            and self.ready
            and not self._closing
        )

    def begin_public_web(
        self, request: object, endpoint, legacy_path: str, *, started_at=None
    ):
        started_at = monotonic() if started_at is None else started_at
        validator = self._web_validator
        if validator is None or not self.public_web_status()["entry_ready"]:
            raise WebPublicRejected("entry_unavailable")
        token, expiry = validated_bearer(request, self._web_origin, legacy_path)
        ticket = validator.begin(endpoint, token, expiry, started_at=started_at)
        return (
            validator,
            ticket,
            self._core,
            self._generation,
            validator.deadline_facts(ticket),
        )

    def public_web_remaining(self, request_state) -> float:
        validator, ticket, core, generation, _facts = request_state
        if validator is not self._web_validator or not self._web_current(
            core, generation
        ):
            raise WebPublicRejected("entry_unavailable")
        return validator.remaining(ticket)

    @_owned_core_invocation
    async def invoke_public_web(
        self,
        request_state,
        endpoint: str | tuple[str, str, str],
        parameters: dict,
        *,
        images=False,
    ) -> dict:
        validator, ticket, core, generation, facts = request_state
        self.public_web_remaining(request_state)
        route = validator.route_for(ticket, endpoint)
        proof = validator.mint(ticket)
        pages = ()
        if images:
            result, pages = await core.preview_public_web(
                *route.target, parameters, proof=proof
            )
        else:
            result = await core.invoke_public_web(
                *route.target, parameters, proof=proof
            )
        # Core deliberately revokes proof after result publication. Keep the
        # independent Host request deadline/generation facts for this final hop.
        if validator is not self._web_validator or not self._web_current(
            core, generation
        ):
            raise WebPublicRejected("entry_unavailable")
        if facts[0] <= monotonic() or facts[1] <= time():
            raise WebPublicRejected("session_expired")
        validator.require_route_current(endpoint, route)
        data = project_result(result)
        if images:
            import base64

            if len(pages) > 8 or sum(len(page) for page in pages) > 16 * 1024 * 1024:
                raise WebPublicRejected("result_rejected")
            has_card = (
                result.status in (ResultStatus.SUCCESS, ResultStatus.PARTIAL_SUCCESS)
                and result.document is not None
                and result.document.card is not None
            )
            if has_card != bool(pages):
                raise WebPublicRejected("result_rejected")
            data["image_state"] = "ready" if has_card else "none"
            data["images"] = [
                {
                    "media_type": "image/png",
                    "base64": base64.b64encode(page).decode("ascii"),
                }
                for page in pages
            ]
        validator.require_route_current(endpoint, route)
        if (
            not self._web_current(core, generation)
            or facts[0] <= monotonic()
            or facts[1] <= time()
        ):
            raise WebPublicRejected("entry_unavailable")
        return data

    def finish_public_web(self, request_state) -> None:
        request_state[0].revoke(request_state[1])

    @property
    def bundle_failure_reason(self) -> str | None:
        """Return the installer's bounded reason, without paths or payloads."""
        return self._bundle_failure_reason

    def public_module_catalog(self) -> dict:
        """Expose Core's metadata directory without reading module configuration."""
        generation, core, was_ready = self._generation, self._core, self.ready
        if self._closing:
            raise RuntimeError("page state generation changed")
        if core is None or self._config_error is not None and not was_ready:
            return {
                "schema_version": 1,
                "catalog_revision": None,
                "runtime": {
                    "state": "invalid_config" if self._config_error else "not_ready"
                },
                "modules": None,
            }
        data = core.public_module_catalog()
        if (
            self._closing
            or generation != self._generation
            or core is not self._core
            or was_ready != self.ready
        ):
            raise RuntimeError("page state generation changed")
        if not was_ready:
            data["runtime"] = {"state": "not_ready"}
            for module in data["modules"]:
                if module["state"] == "loaded":
                    module["state"] = "unavailable"
                    module["reason"] = "runtime_not_ready"
        projection = self._external_projection()
        return (projection or StaticPageProjection()).catalog(
            data, self._external_page_bindings()
        )

    async def public_ff14_page_state(self, *, include_values: bool = False) -> dict:
        """Deprecated locator only; no module defaults, gates or credential state."""
        return {
            "schema_version": 1,
            "state": "retired",
            "reopen_required": True,
            "host_path": "/#/extension/plugins",
        }

    def public_page_bindings(self):
        if self._assembly is None:
            return {}
        bindings = dict(self._assembly.public_bindings)
        for owner, manifest in self._assembly.manifests.items():
            for page in manifest.pages:
                target = (owner, page.capability_id)
                if target in self._assembly.public_capabilities:
                    bindings[(owner, page.route_id, page.capability_id)] = target
        return bindings

    def compatibility_query_routes(self):
        return tuple(self._assembly.public_bindings) if self._assembly else ()

    def _cleanup_module_owner(self, owner):
        self._page_sessions.revoke_owner(owner)
        manager = getattr(self, "_source_authorizations", None)
        if manager is not None:
            manager.invalidate(owner_id=owner)
        if self._web_validator is not None:
            self._web_validator.revoke_owner(owner)
        if self._tool_publisher is not None:
            self._tool_publisher.retire_owner(owner)

    def public_query_parameters(self, endpoint, body):
        if self._assembly is None or endpoint not in self._assembly.public_bindings:
            raise WebPublicRejected("entry_unavailable")
        try:
            return self._assembly.support.query_parameters(endpoint, body)
        except (ValueError, TypeError, KeyError):
            raise WebPublicRejected("request_rejected") from None

    async def initialize(self) -> None:
        """Install the exact bundled module, then start the one CoreRuntime."""
        retained = getattr(self, "_retained_cleanup", None)
        if retained is not None and not retained.done():
            raise CoreRuntimeCleanupPending("retained_orchestration")
        generation = self._generation
        async with self._lock:
            if generation != self._generation:
                return
            current_cleanup = getattr(self, "_retained_cleanup", None)
            if current_cleanup is not None:
                if not current_cleanup.done():
                    raise CoreRuntimeCleanupPending("retained_orchestration")
                # Done is not sufficient: preserve failed/canceled cleanup.
                current_cleanup.result()
                if (
                    self._core is not None
                    or self._http_transport is not None
                    or self._tool_publisher is not None
                    or self._closing
                ):
                    raise CoreRuntimeCleanupPending("retained_orchestration")
                self._retained_cleanup = None
            if self._closing:
                await self._close_owned_runtime()
                self._closing = False
            if self._config_error is not None:
                # No install, transport, Core, secret service or pump may start.
                return
            if self._ready and self._core is not None:
                return
            self._generation += 1
            self._page_sessions.close()
            self._page_sessions = HostModulePageSessions()
            if self._web_validator is not None:
                self._web_validator.close()
            generation = self._generation
            if self._core is not None or self._http_transport is not None:
                await self._close_owned_runtime()

            self._message_receipts.close()
            self._message_receipts = _MessageReceipts()
            self._evidence_seal = object()
            self._message_ingress = _AstrBotMessageIngress(
                self._evidence_seal, self._message_receipts, self._tool_owner_current
            )
            self._trusted_bundle = False
            self._bundle_failure_reason = None
            try:
                release = getattr(
                    getattr(self, "_hot_generation", None), "bundle", None
                )
                installed_namespace = None
                if hasattr(release, "inventory"):
                    installation = open_installed_builtin(
                        release, self._bundled_selection
                    )
                    if installation.trusted:
                        relative = installation.package_dir.relative_to(
                            self._plugin_root
                        )
                        installed_namespace = ".".join(
                            (release.namespace, *relative.parts)
                        )
                else:
                    installation = await asyncio.to_thread(
                        install_bundled_package,
                        self._plugin_root,
                        self._data_dir,
                        selection=self._bundled_selection,
                    )
            except BundledExtensionError as exc:
                self._bundle_failure_reason = self._safe_bundle_reason(exc.code)
                raise RuntimeError(self._bundle_failure_diagnostic()) from None
            self._trusted_bundle = installation.trusted
            self._bundle_failure_reason = (
                None
                if installation.trusted or not installation.selected
                else self._safe_bundle_reason(installation.reason)
            )
            if installation.trusted:
                extension_root = installation.extension_root
                self._assembly_lease = ReviewedSupportLease(
                    installation.inventory.files,
                    selected=True,
                    installed_namespace=installed_namespace,
                )
                support = self._assembly_lease.support
                try:
                    self._assembly = assemble_reviewed(
                        installation.inventory,
                        principal_id=PLUGIN_NAME,
                        support=support,
                        selected=True,
                    )
                except BaseException as exc:
                    if self._assembly_lease is not None:
                        self._assembly_lease.release()
                        self._assembly_lease = None
                    if isinstance(exc, ValueError):
                        raise RuntimeError(
                            "trusted assembly credential declaration or reference is invalid"
                        ) from None
                    raise
                defaults, subscription_gates = (
                    self._assembly.manifests,
                    self._assembly.gates,
                )
                self._source_credential_policies = (
                    self._assembly.credential_policies
                    + self._external_source_policies.credential_policies
                )
            else:
                extension_root = self._plugin_root
                defaults = {}
                subscription_gates = MappingProxyType({})
                self._source_credential_policies = (
                    self._external_source_policies.credential_policies
                )
                self._assembly = None
            message_port = AstrBotMessagePort(
                self._context,
                plain_factory=self._plain_factory,
                chain_factory=self._chain_factory,
                image_factory=self._image_factory,
                command_current=self._command_current,
            )
            self._message_port = message_port
            try:
                validator = HostPublicWebValidator(
                    self._generation,
                    self._web_current,
                    bindings=self.public_page_bindings(),
                    capability_timeouts=self._assembly.capability_timeouts
                    if self._assembly
                    else None,
                )
                self._http_transport = self._new_http_transport()
                self._transport_closed = False
                if not callable(getattr(self._http_transport, "request", None)):
                    raise TypeError("HTTP transport must implement request")
                if not callable(getattr(self._http_transport, "close", None)):
                    raise TypeError("owned HTTP transport must implement async close")
                rendering_bounds = RenderingBounds(
                    max_chars_per_page=3000,
                    max_lines_per_page=100,
                    max_fields_per_block=32,
                    max_rows_per_block=50,
                    max_asset_read_bytes=1,
                    max_image_dimension=1,
                    max_asset_reads=1,
                    max_blocks_per_document=32,
                    max_members_per_batch=8,
                )
                layout = resolve_private_storage(self._data_dir)
                storage_guard = layout.open_guard(isolate_credentials=True)
                storage_guard.__enter__()
                self._private_storage_guard = storage_guard
                from ...infrastructure.sqlite.migrations import installed_migrations

                database = SQLiteDatabase(
                    layout.database_path,
                    storage_layout=layout.security_status,
                    migration_commit_guard=self._migration_commit_guard(),
                    migration_source=(lambda: installed_migrations(release))
                    if hasattr(release, "inventory")
                    else None,
                )
                self._installation_trust = ExternalInstallationTrust(
                    database,
                    self._context,
                    self._external_source_policies,
                    config_principal_id=PLUGIN_NAME,
                )
                self._external_source_policies = await self._installation_trust.load()
                self._source_authorizations = AuthorizationManagement(
                    self._external_source_policies
                )
                self._source_credential_policies = (
                    self._assembly.credential_policies if self._assembly else ()
                ) + self._external_source_policies.credential_policies
                managed_keys = ManagedKeyManager(
                    database,
                    layout.key_data_root,
                    layout.secret_root,
                    environment=EnvironmentKeyProvider("YGL_SECRET_KEY"),
                    storage_security=layout.security_status,
                    storage_write_guard=layout.assert_credential_writable,
                    storage_read_guard=getattr(
                        storage_guard, "assert_credentials_readable", None
                    ),
                    storage_layout=layout,
                )
                core = self._core_factory(
                    database=database,
                    extension_root=extension_root,
                    extension_scanner=installation.scanner
                    or (None if installation.trusted else lambda _: ()),
                    file_root=self._data_dir / "files",
                    secret_root=layout.secret_root,
                    secret_codec=AESGCMSecretCodec(managed_keys),
                    managed_key_manager=managed_keys,
                    http_transport=self._http_transport,
                    renderer=GenericDisplayRenderer(rendering_bounds),
                    command_card_renderer=self._command_cards,
                    command_card_resource_reader=self._read_command_card_resource,
                    command_heading_projector=partial(
                        project_command_heading,
                        max_heading_chars=rendering_bounds.max_chars_per_page,
                    ),
                    display_limits=validate_contract(DisplayLimits(2, 4096)),
                    message_port=message_port,
                    admin_context_validator=lambda *_args: False,
                    host_ingress_validator=self._validate_ingress,
                    host_message_current_validator=self._message_current,
                    config_principal_id=PLUGIN_NAME,
                    identity_namespace=PLUGIN_NAME,
                    factory_source=PackageFactorySources(
                        ReviewedInventoryFactorySource(
                            installation.inventory,
                            selected=True,
                            installed_namespace=installed_namespace,
                            package_dir=installation.package_dir,
                        )
                    )
                    if installation.trusted
                    else PackageFactorySources(FilesystemFactorySource()),
                    trusted_bundled_manifests=defaults,
                    trusted_external_timeout_manifests=(
                        self._external_source_policies.timeout_manifests
                    ),
                    trusted_subscription_gates=subscription_gates,
                    configured_public_subscriptions=(
                        getattr(
                            self._assembly.support,
                            "configured_public_subscriptions",
                            {},
                        )
                        if self._assembly
                        else {}
                    ),
                    source_health=self._source_health,
                    commentary_port=AstrBotSubscriptionCommentary(self._context),
                    analysis_port=AstrBotCommandAnalysis(self._context),
                    source_credential_policies=self._source_credential_policies,
                    player_issuers=self._player_issuers,
                    player_read_policies=tuple(i.policy for i in self._player_issuers),
                    managed_source_credentials=(
                        (self._assembly.managed_credentials if self._assembly else ())
                        + self._external_source_policies.managed_credentials
                    ),
                    module_config_validators=self._assembly.validators
                    if self._assembly
                    else {},
                    ordinary_config_resources={
                        core_config_target(PLUGIN_NAME): frozenset(
                            field.name for field in CORE_CONFIG_FIELDS
                        ),
                        **(
                            self._assembly.ordinary_resources(PLUGIN_NAME)
                            if self._assembly
                            else {}
                        ),
                    },
                    managed_module_owners=tuple(self._assembly.manifests)
                    if self._assembly
                    else (),
                    owner_cleanup=self._cleanup_module_owner,
                    diagnostic_policies=self._assembly.diagnostic_policies
                    if self._assembly
                    else {},
                    diagnostics=DiagnosticStore(
                        warning_sink=partial(
                            forward_diagnostic,
                            logger=self._diagnostic_logger,
                            warning=True,
                        ),
                    ),
                    sync_failure_sink=partial(
                        forward_sync_failure, logger=self._diagnostic_logger
                    ),
                    sync_trace_sink=partial(
                        forward_sync_trace, logger=self._diagnostic_logger
                    ),
                    sync_trace_enabled=partial(
                        sync_trace_enabled, logger=self._diagnostic_logger
                    ),
                    pump_logger=self._diagnostic_logger,
                    command_error_messages=getattr(
                        self._assembly.support, "command_error_messages", None
                    )
                    if self._assembly is not None
                    else None,
                    legacy_config_policies=self._assembly.legacy_config_policies
                    if self._assembly
                    else (),
                    public_web_validator=validator,
                    public_web_capabilities=self._assembly.public_capabilities
                    if self._assembly
                    else (),
                    capability_timeouts={
                        **(
                            self._assembly.capability_timeouts if self._assembly else {}
                        ),
                        **self._external_source_policies.capability_timeouts,
                    },
                    collector_timeouts=self._assembly.collector_timeouts
                    if self._assembly
                    else None,
                )
            except BaseException:
                try:
                    await self._close_http_transport()
                finally:
                    if self._private_storage_guard is not None:
                        self._private_storage_guard.__exit__(None, None, None)
                        self._private_storage_guard = None
                    if self._assembly_lease is not None:
                        self._assembly_lease.release()
                        self._assembly_lease = None
                raise
            self._core = core
            if isinstance(
                getattr(core, "admin_authorization", None),
                AdminAuthorizationService,
            ):
                self._admin_source = core.admin_authorization.register_source(
                    "astrbot-dashboard",
                    resources=_merge_resources(
                        core.admin_operations.ordinary_resources(),
                        core.admin_operations.legacy_config_resources(),
                    ),
                    operations={
                        AdminOperation.READ_CONFIG,
                        AdminOperation.UPDATE_CONFIG,
                        AdminOperation.RECOVER_CONFIG,
                    },
                )
                self._key_admin_source = core.admin_authorization.register_source(
                    "astrbot-dashboard-master-key",
                    resources=core.admin_operations.master_key_resources(),
                    operations={
                        AdminOperation.READ_CONFIG,
                        AdminOperation.UPDATE_CONFIG,
                    },
                )
            if (
                isinstance(
                    getattr(core, "admin_authorization", None),
                    AdminAuthorizationService,
                )
                and self._assembly
            ):
                self._module_admin_source = core.admin_authorization.register_source(
                    "astrbot-dashboard-modules",
                    resources=core.admin_operations.module_resources(),
                    operations={
                        AdminOperation.LIST_MODULES,
                        AdminOperation.SET_ENABLED,
                        AdminOperation.UNLOAD_MODULE,
                    },
                )
            validator.attach(core)
            if (
                self._admin_source is not None
                and core.admin_operations.credential_resources()
            ):
                self._credential_admin_source = (
                    core.admin_authorization.register_source(
                        "astrbot-dashboard-source-credentials",
                        resources=core.admin_operations.credential_resources(),
                        operations={
                            AdminOperation.READ_CONFIG,
                            AdminOperation.UPDATE_CONFIG,
                        },
                    )
                )
            self._web_validator = validator
            self._managed_font.start()
            try:
                await self.activate_core_owner(core)
                from contextlib import nullcontext

                from ...services.runtime_effect_gate import invocation_guard

                gate = getattr(self, "_hot_gate", None)
                with invocation_guard(gate) if gate is not None else nullcontext():
                    await core.start()
            except BaseException as exc:
                self._ready = False
                hot = getattr(self, "_hot_generation", None)
                if hot is not None:
                    self.sync_fence()
                    from ...infrastructure.sqlite.runtime_ownership import (
                        RuntimeOwnership,
                    )

                    transition_id = getattr(self, "_hot_transition_id", None)
                    if transition_id is not None:
                        await core.database.executor.run_internal_transaction(
                            lambda unit: RuntimeOwnership.phase(
                                unit,
                                transition_id,
                                "ACTIVE",
                                "FAILED",
                                error_code="core_start_failed",
                            )
                        )
                    hot.sync_fence()
                    raise
                if isinstance(exc, ConfigurationValueError):
                    self._config_error = exc.field
                self._bridge = None
                if (
                    getattr(core, "configuration_blocked", False) is True
                    and not self._closing
                    and generation == self._generation
                ):
                    if self._config_error is None:
                        self._config_error = "ordinary_configuration"
                    return
                await self._managed_font.close()
                try:
                    closed = await core.close()
                except BaseException:
                    # Keep the owner reference so terminate() can retry cleanup.
                    raise
                if closed:
                    self._core = None
                    if self._private_storage_guard is not None:
                        self._private_storage_guard.__exit__(None, None, None)
                        self._private_storage_guard = None
                    if self._assembly_lease is not None:
                        self._assembly_lease.release()
                        self._assembly_lease = None
                    await self._close_http_transport()
                else:
                    raise CoreRuntimeCleanupPending("core_runtime_close")
                if isinstance(exc, ConfigurationValueError):
                    return
                raise
            if (
                self._closing
                or generation != self._generation
                or core is not self._core
            ):
                return
            self._bridge = AstrBotCommandBridge(
                core.registry,
                catalog=HelpCatalog(
                    health_query=core.health_resolver.current,
                    active_query=core.registry.is_active,
                ),
            )
            self._ready = True
            if isinstance(core, CoreRuntime):
                self._extension_host = ExternalPackageHost(
                    self._context,
                    core,
                    core.extension_runtime.factory_source,
                    source_policies=self._external_source_policies,
                    installation_trust=self._installation_trust,
                    generation=generation,
                    current=lambda: (
                        self.ready
                        and not self._closing
                        and self._core is core
                        and self._generation == generation
                    ),
                    changed=self._external_packages_changed,
                    registration_timeout=core._handler_timeout,
                )
            await self._publish_tools_or_close(core)
            hot = getattr(self, "_hot_generation", None)
            if hot is not None:
                from ...services.external_packages import IndependentPackageRuntime

                self._independent_packages = IndependentPackageRuntime(self, hot)
                from ...services.hot_update_admin import HotUpdateAdmin

                self._hot_update_admin = HotUpdateAdmin(
                    self._independent_packages,
                    core.admin_authorization,
                    management_source=lambda: self._module_admin_source,
                )
                self._control_endpoint = self._independent_packages.endpoint
                self.schedule_extension_reconcile()
                self._extension_tick = asyncio.create_task(
                    self._extension_reconcile_loop(), name="ygl-discovery-tick"
                )

    def schedule_extension_reconcile(self):
        manager = getattr(self, "_independent_packages", None)
        if manager is not None:
            manager.schedule_reconcile()

    async def _extension_reconcile_loop(self):
        while not self._closing:
            await asyncio.sleep(60)
            self.schedule_extension_reconcile()

    async def _publish_tools_or_close(self, core) -> None:
        if not callable(getattr(self._context, "add_llm_tools", None)):
            return
        from .tool_publisher import AstrBotToolPublisher

        try:
            if self._tool_publisher is None:
                self._tool_publisher = AstrBotToolPublisher(
                    self._context, core, self.invoke_tool
                )
            self._tool_publisher.publish()
        except BaseException:
            self._ready = False
            self._closing = True
            core.stop_accepting_host_ingress()
            if self._tool_publisher is not None:
                self._tool_publisher.revoke()
            await self._close_owned_runtime()
            self._closing = False
            raise

    def sync_fence(self):
        """Irreversibly stop every Host ingress and sink before any await."""
        self._page_sessions.close()
        if self._extension_host is not None:
            self._extension_host.stop_accepting()
        self._generation += 1
        self._message_receipts.close()
        if self._tool_publisher is not None:
            self._tool_publisher.revoke()
        if self._core is not None and callable(
            getattr(self._core, "stop_accepting_host_ingress", None)
        ):
            self._core.stop_accepting_host_ingress()
        if self._admin_source is not None:
            self._admin_source.close()
        if self._module_admin_source is not None:
            self._module_admin_source.close()
        if self._credential_admin_source is not None:
            self._credential_admin_source.close()
        if self._key_admin_source is not None:
            self._key_admin_source.close()
        if self._web_validator is not None:
            self._web_validator.close()
        self._closing = True
        self._ready = False
        self._bridge = None
        hot_gate = getattr(self, "_hot_gate", None)
        if hot_gate is not None:
            hot_gate.close()
        control = getattr(self, "_independent_packages", None)
        if control is not None:
            control.stop_accepting()
        tick = getattr(self, "_extension_tick", None)
        if tick is not None:
            tick.cancel()

    async def terminate(self) -> None:
        self.sync_fence()
        try:
            await asyncio.wait_for(self.cleanup_until_quiet(), 0.5)
        except asyncio.TimeoutError:
            raise CoreRuntimeCleanupPending("retained_orchestration") from None

    async def cleanup_until_quiet(self):
        # One overall task survives per-resource bounded close attempts. A
        # timeout does not replace or cancel the original orchestration task.
        task = getattr(self, "_retained_cleanup", None)
        if task is None:
            task = asyncio.create_task(self._cleanup_owned(), name="ygl-core-cleanup")
            self._retained_cleanup = task
        await asyncio.shield(task)
        if (
            task is getattr(self, "_retained_cleanup", None)
            and self._core is None
            and self._http_transport is None
            and self._tool_publisher is None
        ):
            # A repeated observer of this same successful quiet lifetime must
            # not leave it closing, or change a newer lifetime's state.
            self._closing = False

    async def _cleanup_owned(self):
        manager = getattr(self, "_source_authorizations", None)
        if manager is not None:
            await manager.close()
        control = getattr(self, "_independent_packages", None)
        if control is not None:
            await control.close()
        tick = getattr(self, "_extension_tick", None)
        if tick is not None:
            await asyncio.gather(tick, return_exceptions=True)
        async with self._lock:
            while True:
                try:
                    await self._close_owned_runtime()
                    self._closing = False
                    return
                except CoreRuntimeCleanupPending:
                    # Core retains each actual per-resource task. Retry its
                    # observation, never infer quiet from waiter completion.
                    await asyncio.sleep(0.1)

    def _migration_commit_guard(self):
        generation = getattr(self, "_hot_generation", None)
        if generation is None or generation.installation_guard is None:
            return None

        @contextmanager
        def guard():
            with generation.kernel.lock:
                generation.require_installation()
                yield

        return guard

    async def activate_core_owner(self, core):
        generation = getattr(self, "_hot_generation", None)
        if generation is None:
            return
        from uuid import uuid4

        from ...infrastructure.sqlite.runtime_ownership import RuntimeOwnership
        from ...services.runtime_effect_gate import EffectRejected, RuntimeEffectGate

        executor = core.database.executor
        await executor.initialize()
        self._hot_database = core.database
        receipt = generation.receipt
        token, epoch = receipt["owner_token"], receipt["core_epoch"]
        transition_id = str(uuid4())
        self._hot_transition_id = transition_id
        self._hot_gate = RuntimeEffectGate(
            generation.kernel,
            generation.scope,
            token,
            epoch,
            installation_guard=generation.installation_guard,
            initially_open=False,
        )

        def require_owner():
            record = generation.kernel._record(generation.scope)
            if (
                self._closing
                or not self._installation_current()
                or record.fenced
                or record.token != token
                or record.epoch != epoch
            ):
                raise EffectRejected()

        def owned_control(callback):
            def run(unit):
                @contextmanager
                def commit_fence():
                    with generation.kernel.lock:
                        require_owner()
                        yield

                require_owner()
                unit.add_commit_guard(commit_fence)
                return callback(unit)

            return run

        def closed_owner(unit):
            RuntimeOwnership.fence_previous_boot(unit, generation.kernel.boot_id)
            old = unit.connection.execute(
                "SELECT * FROM runtime_owners WHERE scope='core'"
            ).fetchone()
            RuntimeOwnership.prepare(
                unit,
                transition_id,
                "core",
                generation.bundle.digest,
                boot_id=generation.kernel.boot_id,
                from_boot_id=old["boot_id"] if old else None,
                from_digest=old["digest"] if old else None,
                from_epoch=old["core_epoch"] if old else 0,
                to_epoch=epoch,
            )
            if old is not None and old["accepting"]:
                raise RuntimeError("previous durable Core owner is not fenced")
            RuntimeOwnership.phase(unit, transition_id, "PREPARED", "OLD_FENCED")
            RuntimeOwnership.phase(unit, transition_id, "OLD_FENCED", "OLD_QUIET")
            return RuntimeOwnership.commit_closed(
                unit,
                transition_id,
                expected_token=old["token"] if old else None,
                expected_revision=old["revision"] if old else 0,
                core_epoch=epoch,
                boot_id=generation.kernel.boot_id,
                new_token=token,
            )

        closed = await executor.run_internal_transaction(owned_control(closed_owner))
        # self._core already publishes the Core service object with ready=False.
        await executor.run_internal_transaction(
            owned_control(
                lambda unit: RuntimeOwnership.phase(
                    unit, transition_id, "COMMITTED_CLOSED", "PUBLISHED"
                )
            )
        )
        await executor.run_internal_transaction(
            owned_control(
                lambda unit: RuntimeOwnership.open_active(
                    unit,
                    transition_id,
                    token,
                    closed["revision"],
                    boot_id=generation.kernel.boot_id,
                )
            )
        )
        self._hot_gate.open()
        executor.bind_effect_guard(self._hot_gate)
        core.delivery._effect_guard = self._hot_gate
        core.jobs._shutdown_gate = self._hot_gate
        core.file_store._effect_guard = self._hot_gate
        core.secret_store._effect_guard = self._hot_gate
        self._http_transport._effect_guard = self._hot_gate
        generation.state = "initializing"

    async def fence_durable_owner(self):
        generation = getattr(self, "_hot_generation", None)
        database = getattr(self, "_hot_database", None)
        if generation is None or database is None:
            return
        token = generation.receipt["owner_token"]
        # An exact-token control fence cannot affect the next Core owner.
        await database.executor.run_internal_transaction(
            lambda unit: (
                unit.connection.execute(
                    "UPDATE runtime_owners SET accepting=0,revision=revision+1 WHERE scope='core' AND token=?",
                    (token,),
                ).rowcount
            )
        )

    async def _close_owned_runtime(self) -> None:
        if self._extension_host is not None:
            await self._extension_host.close()
        await self._managed_font.close()
        self._message_receipts.close()
        pending = []
        help_tasks = {
            task
            for task in self._help_tasks
            if task is not asyncio.current_task() and not task.done()
        }
        for task in help_tasks:
            task.cancel()
        if help_tasks:
            _done, unfinished = await asyncio.wait(help_tasks, timeout=5.0)
            if unfinished:
                pending.append(
                    ("help_sends", RuntimeError("help send cleanup pending"))
                )
        self._ready = False
        self._bridge = None
        if self._tool_publisher is not None:
            self._tool_publisher.revoke()
            try:
                self._tool_publisher.cleanup()
            except BaseException as exc:
                pending.append(("tool_publication", exc))
            else:
                self._tool_publisher = None
        if self._admin_source is not None:
            try:
                self._admin_source.close()
            except BaseException as exc:
                pending.append(("admin_source", exc))
            else:
                self._admin_source = None
        if self._module_admin_source is not None:
            try:
                self._module_admin_source.close()
            except BaseException as exc:
                pending.append(("module_admin_source", exc))
            else:
                self._module_admin_source = None
        if self._credential_admin_source is not None:
            try:
                self._credential_admin_source.close()
            except BaseException as exc:
                pending.append(("credential_admin_source", exc))
            else:
                self._credential_admin_source = None
        if self._key_admin_source is not None:
            try:
                self._key_admin_source.close()
            except BaseException as exc:
                pending.append(("key_admin_source", exc))
            else:
                self._key_admin_source = None
        if self._web_validator is not None:
            try:
                self._web_validator.close()
            except BaseException as exc:
                pending.append(("web_validator", exc))
        core = self._core
        if core is not None:
            try:
                if not await core.close():
                    raise CoreRuntimeCleanupPending("core_runtime_close")
            except BaseException as exc:
                pending.append(("core_runtime_close", exc))
            else:
                self._core = None
                self._extension_host = None
        # A pending Core may still own workers using these resources. Preserve
        # its existing retry contract; failed tool removal alone does not block
        # transport/directory closure once Core is quiet.
        if self._core is None:
            if self._private_storage_guard is not None:
                try:
                    self._private_storage_guard.__exit__(None, None, None)
                except BaseException as exc:
                    pending.append(("private_storage_guard", exc))
                else:
                    self._private_storage_guard = None
            if self._assembly_lease is not None:
                self._assembly_lease.release()
                self._assembly_lease = None
            try:
                await self._close_http_transport()
            except BaseException as exc:
                pending.append(("http_transport_close", exc))
        if pending:
            if len(pending) == 1 and isinstance(
                pending[0][1], CoreRuntimeCleanupPending
            ):
                raise pending[0][1]
            raise CoreRuntimeCleanupPending(
                ",".join(component for component, _ in pending)
            ) from pending[0][1]

    def _new_http_transport(self) -> object:
        factory = self._http_transport_factory
        if factory is None:
            from ...infrastructure.http_transport import AioHttpTransport

            return AioHttpTransport(proxy_url=self._configured_http_proxy())
        return factory()

    def _configured_http_proxy(self) -> str | None:
        """Read only AstrBot's host config; chat input never selects a proxy."""
        getter = getattr(self._context, "get_config", None)
        if not callable(getter):
            return None
        try:
            config = getter()
        except Exception as exc:
            raise RuntimeError(
                "AstrBot HTTP proxy configuration is unavailable"
            ) from exc
        if not isinstance(config, Mapping):
            return None
        value = config.get("http_proxy")
        if value is None or value == "":
            return None
        if type(value) is not str:
            raise TypeError("AstrBot http_proxy must be a string")
        return value

    async def _close_http_transport(self) -> None:
        transport = self._http_transport
        if transport is None:
            return
        close = getattr(transport, "close", None)
        if not callable(close):
            raise CoreRuntimeCleanupPending("http_transport_close")
        try:
            await close()
        except BaseException as exc:
            raise CoreRuntimeCleanupPending("http_transport_close") from exc
        self._transport_closed = True
        self._http_transport = None

    async def _read_command_card_resource(self, module_id, manifest, path):
        manager = getattr(self, "_independent_packages", None)
        if manager is None:
            raise ValueError("command card package is unavailable")
        return manager.read_module_resource(module_id, manifest, path)

    async def _source_health(self, module_id: str, source_id: str) -> CapabilityHealth:
        """Report local wiring readiness only; never probe remote endpoints."""
        unavailable = validate_contract(
            CapabilityHealth(HealthStatus.UNAVAILABLE, "source_unavailable")
        )
        if (
            getattr(self, "_independent_packages", None) is not None
            and self._independent_packages.source_ready(module_id, source_id)
        ) or (
            self._extension_host is not None
            and self._extension_host.source_ready(module_id, source_id)
        ):
            transport = self._http_transport
            if (
                transport is not None
                and not self._transport_closed
                and not getattr(transport, "closed", False)
            ):
                return validate_contract(
                    CapabilityHealth(HealthStatus.AVAILABLE, "local_transport_ready")
                )
            return unavailable
        if (
            not self._trusted_bundle
            or self._assembly is None
            or module_id != self._assembly.module_id
        ):
            return unavailable
        transport = self._http_transport
        if transport is None or self._transport_closed:
            return unavailable
        try:
            if getattr(transport, "closed", False) is True:
                return unavailable
            module = self._core.registry.snapshot().module(module_id)
        except Exception:
            return unavailable
        declaration = next(
            (item for item in module.manifest.sources if item.source_id == source_id),
            None,
        )
        allowed_host = self._assembly.source_hosts.get(source_id)
        credential_alias = next(
            (
                p.credential_ref
                for p in self._assembly.credential_policies
                if p.source_id == source_id
            ),
            None,
        )
        credential_policy_ready = any(
            policy.module_id == module_id
            and policy.source_id == source_id
            and policy.credential_ref == credential_alias
            for policy in self._source_credential_policies
        )
        if (
            declaration is None
            or allowed_host is None
            or declaration.host != allowed_host
            or (credential_alias is None and declaration.credential_ref is not None)
            or (
                credential_alias is not None
                and (
                    declaration.credential_ref is not None
                    or not credential_policy_ready
                )
            )
        ):
            return unavailable
        # AVAILABLE means only that an exact bundled declaration is wired to
        # the open, owned transport. HealthResolver may normalize its reason;
        # this is deliberately not a claim about remote endpoint reachability.
        return validate_contract(
            CapabilityHealth(HealthStatus.AVAILABLE, "local_transport_ready")
        )

    @staticmethod
    def _safe_bundle_reason(reason: str | None) -> str:
        return (
            reason
            if type(reason) is str and reason in _BUNDLE_FAILURE_DIAGNOSTICS
            else "bundle_unavailable"
        )

    def _bundle_failure_diagnostic(self) -> str:
        reason = self._safe_bundle_reason(self._bundle_failure_reason)
        return (
            f"所选内置模块未能安全加载 [{reason}]。"
            + _BUNDLE_FAILURE_DIAGNOSTICS[reason]
        )

    @_owned_core_invocation
    async def handle_event(self, event: object) -> str | None:
        """Return host help/errors, or dispatch once through the Core output port."""
        if self._config_error is not None:
            return (
                f"插件普通配置无效 [{self._config_error}]，插件尚未启动。"
                "请在已登录的插件设置页修正对应字段，再到配置维护重新校验。"
                "已有订阅及其它数据保留；不会自动覆盖无效值。"
            )
        if not self._trusted_bundle and self._bundle_failure_reason is not None:
            return self._bundle_failure_diagnostic()
        if not self._ready or self._core is None or self._bridge is None:
            return _INITIALIZING
        try:
            action = self._bridge.parse(event)
        except Exception:
            return "命令暂时不可用。"
        if isinstance(action, str):
            return action
        if not isinstance(action, CommandInvocation):
            return "命令暂时不可用。"
        try:
            ingress = self._make_ingress(event)
        except Exception:
            return _UNTRUSTED_EVENT
        owner_group_command = (
            ingress.conversation_kind is ConversationKind.GROUP
            and self._is_owner_command(action)
        )
        if owner_group_command:
            if self._validate_ingress(InvocationOrigin.COMMAND, ingress):
                return _OWNER_DIRECT_HINT
            return _UNTRUSTED_EVENT
        try:
            await self._core.invoke_command(
                action.module_id,
                action.operation_path,
                action.parameters,
                ingress=ingress,
            )
        except HostIngressUnavailable:
            # This narrow signal is emitted before Gateway/OutputService ran.
            # Recheck the exact event; later/unknown failures still never cause
            # a speculative second reply.
            if self._command_current(ingress):
                return "模块或依赖服务暂时不可用。"
            return None
        except Exception:
            # Core output may have started before an unexpected exception.
            # Never create a second reply that could duplicate an UNKNOWN send.
            return None
        return None

    @_owned_core_invocation
    async def send_help(self, event, text):
        """Send public help with at most three live PNG/base64 reservations.

        A slot reserves 1 MiB PNG plus 4,194,312 conversion bytes,
        held through event.send. Excess help requests choose text before send.
        """
        task = asyncio.current_task()
        reserved = False
        if task is not None:
            self._help_tasks.add(task)
        try:
            ingress = self._make_ingress(event)
            if not self._command_current(ingress):
                return
            reserved = self._help_image_count < 3
            if reserved:
                self._help_image_count += 1
            source = text.source if isinstance(text, CommandHelp) else None
            card = None
            theme = "warm_paper"
            if source is not None:
                if reserved:
                    card, theme = await self._core.prepare_help_card(source)
                else:
                    # Text-only overflow has no asset or raster reservation.
                    # Fence retained catalog facts without loading logo bytes.
                    self._core.require_help_source_current(source)
            presentation = await render_bitmap(
                self._command_cards.help,
                str(text),
                image=reserved and (source is None or card is not None),
                card=card,
                core_theme=theme,
            )
            if source is not None:
                self._core.require_help_source_current(source)
            route = ConversationRef(
                ingress.adapter_id,
                ingress.conversation_kind,
                ingress.conversation_id,
                ingress.delivery_route,
            )
            target = MessageTarget(
                ingress.conversation_id,
                recipient_id=(
                    ingress.actor_id if route.kind is ConversationKind.DIRECT else None
                ),
                conversation=route,
            )
            await self._message_port.send_command(
                ingress,
                target,
                RenderedMessage(
                    presentation.text,
                    png_bytes=(
                        presentation.bitmap.content
                        if presentation.bitmap is not None
                        else None
                    ),
                ),
            )
        except Exception:
            # The exact-event adapter may already have begun dispatch.
            return
        finally:
            if reserved:
                self._help_image_count -= 1
            if task is not None:
                self._help_tasks.discard(task)

    def _is_owner_command(self, invocation: CommandInvocation) -> bool:
        core = self._core
        if core is None:
            return False
        try:
            module = core.registry.snapshot().module(invocation.module_id)
        except Exception:
            return False
        command = next(
            (
                item
                for item in module.manifest.commands
                if item.operation_path == invocation.operation_path
            ),
            None,
        )
        if command is None:
            return False
        capability = next(
            (
                item
                for item in module.manifest.capabilities
                if item.capability_id == command.capability_id
            ),
            None,
        )
        return capability is not None and capability.privacy_floor is PrivacyFloor.OWNER

    @_owned_core_invocation
    async def scope_model_tools(self, event, request):
        if not self._ready or self._closing or self._tool_publisher is None:
            return
        from astrbot.core.platform.astr_message_event import AstrMessageEvent

        if not isinstance(event, AstrMessageEvent):
            return
        await self._tool_publisher.scope_request(event, request)

    @_owned_core_invocation
    async def invoke_tool(
        self,
        module_id,
        tool_name,
        parameters,
        event,
        *,
        tool_handle=None,
        tool_descriptor=None,
        tool_action=None,
        final_policy_check=None,
    ):
        if not self._ready or self._closing or self._core is None:
            raise PermissionError("Host tool ingress unavailable")
        from astrbot.core.platform.astr_message_event import AstrMessageEvent

        if not isinstance(event, AstrMessageEvent):
            raise PermissionError("official Host event required")
        publisher = self._tool_publisher
        if tool_handle is None or tool_handle.module_id != module_id:
            raise PermissionError("Host tool ingress unavailable")
        if tool_handle.action_descriptors is None:
            if (
                tool_descriptor is not None
                or tool_action is not None
                or tool_handle.descriptor.name != tool_name
            ):
                raise PermissionError("Host tool ingress unavailable")
        elif (
            publisher is None
            or tool_descriptor is None
            or tool_descriptor.name != tool_name
            or not publisher.scoped_current(tool_handle, tool_action, tool_descriptor)
        ):
            raise PermissionError("Host model tool binding is invalid")
        ingress = self._make_ingress(
            event, origin=InvocationOrigin.LLM_TOOL, tool_handle=tool_handle
        )
        if not self._validate_ingress(InvocationOrigin.LLM_TOOL, ingress):
            raise PermissionError("validated Host event required")
        unavailable = False
        try:
            outcome = await self._core.invoke_tool(
                module_id,
                tool_name,
                parameters,
                ingress=ingress,
                tool_action=tool_action,
                tool_parent_name=tool_handle.published_name,
            )
        except HostIngressUnavailable:
            unavailable = True
        if final_policy_check is not None:
            # Keep every awaited publisher policy read inside the original
            # message proof. Never mint a fresh receipt to extend its deadline.
            await final_policy_check()
        if not self._message_current(InvocationOrigin.LLM_TOOL, ingress):
            raise PermissionError("Host message unavailable")
        if unavailable:
            raise HostIngressUnavailable()
        return outcome

    def _tool_owner_current(self, handle):
        publisher = self._tool_publisher
        return (
            self.ready
            and not self._closing
            and self._core is not None
            and publisher is not None
            and any(item is handle for item in publisher.handles)
            and publisher.exposed_current(handle)
        )

    def _command_current(self, ingress):
        return (
            self.ready
            and not self._closing
            and self._core is not None
            and self._core.accepting
            and self._validate_ingress(InvocationOrigin.COMMAND, ingress)
        )

    def _make_ingress(
        self, event, *, origin=InvocationOrigin.COMMAND, tool_handle=None
    ):
        return self._message_ingress.make(event, origin=origin, tool_handle=tool_handle)

    def _validate_ingress(self, origin, ingress):
        return self._message_ingress.validate(origin, ingress)

    def _message_current(self, origin, ingress):
        return self._message_ingress.current(origin, ingress)

    _read_event_facts = staticmethod(_AstrBotMessageIngress._read_event_facts)


def _event_text(event: object, method: str) -> str:
    getter = getattr(event, method, None)
    if not callable(getter):
        raise TypeError("event identity getter is unavailable")
    value = getter()
    if (
        type(value) is not str
        or not value
        or len(value) > 512
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise ValueError("event identity is invalid")
    return value


__all__ = ["AstrBotRuntime"]
