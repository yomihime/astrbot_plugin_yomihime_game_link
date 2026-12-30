"""One policy boundary for command, Tool, nested, and subscription results."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import Enum, StrEnum
from typing import Any, Protocol, TypeAlias
from uuid import uuid4

from ..core.admission import AdmissionError
from ..core.context_issuer import ContextIssuer
from ..core.contracts.services import (
    CommandOutput,
    GrantStatus,
    SubscriptionOutput,
    ToolOutput,
    TrustedConversationResolver,
)
from ..core.contracts.subscriptions import (
    DeliveryEvent,
    DeliveryState,
    SubscriptionStatus,
)
from ..core.contracts.validation_boundary import validate_contract
from ..core.policy import supports_public_read_only, tool_allowed
from ..core.ports import (
    AdmissionLease,
    AdmissionPort,
    ApprovedSendScheduler,
    DeliveryRepository,
    GrantStore,
    MessagePort,
    MessageReceipt,
    MessageStatus,
    MessageTarget,
    RenderedMessage,
    RootOutputClaim,
    RootOutputConflict,
    RootOutputOutcome,
    RootOutputRepository,
    RootOutputState,
    SendApproval,
    SendPermit,
    SubscriptionStore,
)
from ..core.registry import Registry
from ..infrastructure.sync_diagnostics import measure_stage, record_image_fallback
from ..presentation.bitmap_worker import render_bitmap
from ..yomihime_game_link_sdk.cards import DenseCollage, WeightedCollage
from ..yomihime_game_link_sdk.contexts import (
    InvocationConversationKind,
    InvocationOrigin,
    InvocationSubscriptionScope,
    InvocationView,
)
from ..yomihime_game_link_sdk.declarations import (
    CapabilityDescriptor,
    ModuleManifest,
    PrivacyFloor,
)
from ..yomihime_game_link_sdk.display import (
    DisplayAudience,
    DisplayDocument,
    DisplayLimits,
    DisplayRenderer,
    Privacy,
)
from ..yomihime_game_link_sdk.results import (
    CapabilityResult,
    ErrorCode,
    FactDocument,
    ResultStatus,
)
from ..yomihime_game_link_sdk.storage import OwnershipKind
from ..yomihime_game_link_sdk.subscriptions import ConversationKind, ConversationRef
from .analysis import CommandAnalysisService
from .identity import (
    InvocationPrincipalResolver,
    PrincipalResolutionDenied,
    PrincipalResolutionUnavailable,
)
from .owner_authority import OwnerRouteProofAuthority

OutputRequest: TypeAlias = (
    CommandOutput | CapabilityResult | ToolOutput | SubscriptionOutput
)
CommandHeadingProjector: TypeAlias = Callable[
    [ModuleManifest, CapabilityDescriptor, DisplayDocument], tuple[str, str]
]


class ResourceVisibilityProbe(Protocol):
    """Read-only containment probe over every registered non-public resource."""

    async def contains_non_public_resource_reference(self, text: str) -> bool: ...


class LifecycleApprovedSendScheduler(ApprovedSendScheduler):
    """Synchronously register only approved outbound work in the real module scope."""

    def __init__(self, lifecycle) -> None:
        if lifecycle is None or not callable(getattr(lifecycle, "scope", None)):
            raise TypeError("approved sends require the active Lifecycle controller")
        self._lifecycle = lifecycle
        self._completion_observers = {}
        self._observed_tasks = {}

    def observe_completion(self, name: str, observer) -> None:
        if not isinstance(name, str) or not name.strip() or not callable(observer):
            raise ValueError("completion observer requires a task name and callback")
        if name in self._completion_observers:
            raise RuntimeError("task completion observer name is already active")
        self._completion_observers[name] = observer

    def clear_completion_observer(self, name: str) -> None:
        self._completion_observers.pop(name, None)

    def has_owned_task(self, name: str) -> bool:
        task = self._observed_tasks.get(name)
        return task is not None and not task.done()

    def schedule(self, permit: SendPermit, task, *, name: str) -> None:
        if not isinstance(permit, SendPermit):
            _close_awaitable(task)
            raise TypeError("scheduler requires the exact send permit")
        observer = self._completion_observers.pop(name, None)
        try:
            scope = self._lifecycle.scope(permit.module_id)
            if scope.epoch != permit.module_epoch:
                raise RuntimeError("send permit belongs to an old Lifecycle epoch")
            owned = scope.create_task(task, name=name)
            if observer is not None:
                self._observed_tasks[name] = owned

                def finish(completed) -> None:
                    if self._observed_tasks.get(name) is completed:
                        self._observed_tasks.pop(name, None)
                    observer(completed)

                owned.add_done_callback(finish)
        except BaseException:
            _close_awaitable(task)
            if observer is not None:
                try:
                    observer(None)
                except Exception:
                    pass
            raise


class OutputStatus(StrEnum):
    SENT = "sent"
    NO_OUTPUT = "no_output"
    FAILED = "failed"
    UNKNOWN = "unknown"
    TOOL_RESULT = "tool_result"
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    SUBSCRIPTION_ENQUEUED = "subscription_enqueued"
    NESTED_RESULT = "nested_result"


@dataclass(frozen=True, slots=True)
class OutputResult:
    """Outcome of routing one structured result through the root outlet."""

    status: OutputStatus
    result: OutputRequest | None = None
    receipt: MessageReceipt | None = None
    error_code: str | None = None


@dataclass(slots=True)
class _InvocationLockEntry:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


class OutputService:
    """Route trusted root results without allowing modules to send messages.

    A durable root-output claim fences retries of one exact root invocation.
    A new root invocation remains a new output identity.
    """

    def __init__(
        self,
        *,
        issuer: ContextIssuer,
        admission: AdmissionPort,
        send_scheduler: ApprovedSendScheduler,
        registry: Registry,
        renderer: DisplayRenderer,
        limits: DisplayLimits,
        conversations: TrustedConversationResolver,
        message_port: MessagePort,
        deliveries: DeliveryRepository,
        grants: GrantStore,
        subscriptions: SubscriptionStore,
        root_outputs: RootOutputRepository,
        resource_visibility: ResourceVisibilityProbe,
        principal_resolver: InvocationPrincipalResolver,
        owner_authority: OwnerRouteProofAuthority | None = None,
        command_heading_projector: CommandHeadingProjector | None = None,
        command_error_messages=None,
        command_card_renderer=None,
        command_theme_settings=None,
        command_card_logo=None,
        command_sender=None,
        command_preparer=None,
        reply_preparer=None,
        collage_scope_binder=None,
        analysis_port=None,
        claim_lease: timedelta,
        send_timeout: float,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        validate_contract(renderer)
        validate_contract(limits)
        self._issuer = issuer
        self._admission = admission
        self._send_scheduler = send_scheduler
        self._registry = registry
        self._renderer = renderer
        if command_heading_projector is not None and not callable(
            command_heading_projector
        ):
            raise TypeError("command heading projector must be callable")
        self._command_heading_projector = command_heading_projector
        self._command_error_messages = {
            key: frozenset(messages)
            for key, messages in (command_error_messages or {}).items()
        }
        self._command_card_renderer = command_card_renderer
        self._command_theme_settings = command_theme_settings
        self._command_card_logo = command_card_logo
        if command_card_logo is not None and not callable(command_card_logo):
            raise TypeError("command card logo must be a trusted reader")
        if command_theme_settings is not None and not callable(command_theme_settings):
            raise TypeError("command theme settings must be a trusted reader")
        self._command_sender = command_sender
        self._command_preparer = command_preparer
        self._reply_preparer = reply_preparer
        self._collage_scope_binder = collage_scope_binder
        self._analysis = CommandAnalysisService(analysis_port)
        self._generated_png = None
        self._collage_png = None
        if command_card_renderer is not None:
            if not callable(command_card_renderer) or not callable(command_sender):
                raise TypeError("command images require a trusted command sender")
        if command_preparer is not None and not callable(command_preparer):
            raise TypeError("command preparer must be trusted")
        if reply_preparer is not None and not callable(reply_preparer):
            raise TypeError("command reply preparer must be trusted")
        if collage_scope_binder is not None and not callable(collage_scope_binder):
            raise TypeError("collage scope binder must be trusted")
        self._limits = limits
        self._conversations = conversations
        self._message_port = message_port
        self._deliveries = deliveries
        self._grants = grants
        self._subscriptions = subscriptions
        self._root_outputs = root_outputs
        self._resource_visibility = resource_visibility
        if not callable(getattr(principal_resolver, "principal_id", None)):
            raise TypeError("output service requires a principal resolver")
        self._principal_resolver = principal_resolver
        if owner_authority is not None and not callable(
            getattr(owner_authority, "require_current", None)
        ):
            raise TypeError("output owner authority is invalid")
        self._owner_authority = owner_authority
        if claim_lease.total_seconds() <= 0:
            raise ValueError("root output claim lease must be positive")
        if send_timeout <= 0:
            raise ValueError("message send timeout must be positive")
        self._claim_lease = claim_lease
        self._send_timeout = send_timeout
        self._now = now or (lambda: datetime.now(UTC))
        self._locks: dict[str, _InvocationLockEntry] = {}

    async def progress(self, invocation: InvocationView) -> None:
        """Validate a progress boundary without creating a user-visible send."""

        validate_contract(invocation)
        self._issuer.require(invocation)

    async def route(
        self, invocation: InvocationView, request: OutputRequest
    ) -> OutputResult:
        """Validate the exact issued view, then route by its trusted origin."""

        validate_contract(invocation)
        try:
            trusted = self._issuer.require(invocation)
            self._require_current_module(trusted)
            # A derived result is data for its already admitted parent and has
            # no independent authority to create a host send.
            if trusted.parent_id is None:
                lease = self._issuer.lease_for(trusted)
                if not isinstance(lease, AdmissionLease):
                    raise AdmissionError(
                        "root output requires its exact admission lease"
                    )
                self._admission.check(lease)
        except Exception:
            return _failure("invocation_unavailable")

        candidate = request.result if isinstance(request, CommandOutput) else request
        if (
            isinstance(candidate, CapabilityResult)
            and (
                candidate.status is ResultStatus.HANDLED_NO_OUTPUT
                or candidate.command_reply is not None
            )
            and (
                trusted.parent_id is not None
                or trusted.origin is not InvocationOrigin.COMMAND
            )
        ):
            return _failure("origin_mismatch")

        # A nested capability contributes data to its parent. It never owns a
        # host conversation send or a subscription scheduling action.
        if trusted.parent_id is not None:
            return OutputResult(OutputStatus.NESTED_RESULT, result=request)

        if isinstance(request, CommandOutput):
            if trusted.origin is not InvocationOrigin.COMMAND:
                return _failure("origin_mismatch")
            return await self._command(trusted, request)
        if isinstance(request, ToolOutput):
            if trusted.origin is not InvocationOrigin.LLM_TOOL:
                return _failure("origin_mismatch")
            return _failure("tool_provenance_required")
        if isinstance(request, CapabilityResult):
            if trusted.origin is InvocationOrigin.COMMAND:
                return await self._command(trusted, CommandOutput(request))
            if trusted.origin is InvocationOrigin.LLM_TOOL:
                return await self._tool_result(trusted, request)
            return _failure("origin_mismatch")
        if isinstance(request, SubscriptionOutput):
            if trusted.origin is not InvocationOrigin.SUBSCRIPTION:
                return _failure("origin_mismatch")
            return await self._subscription(trusted, request)
        return _failure("unsupported_output")

    def _require_current_module(
        self, invocation: InvocationView
    ) -> CapabilityDescriptor | None:
        validate_contract(invocation)
        snapshot = self._registry.snapshot()
        module = snapshot.module(invocation.module_id)
        if not module.enabled or module.epoch != invocation.module_epoch:
            raise ValueError("invocation module is no longer current")
        if invocation.capability_id is None:
            return None
        capability = next(
            (
                item
                for item in module.manifest.capabilities
                if item.capability_id == invocation.capability_id
            ),
            None,
        )
        if capability is None:
            raise ValueError("invocation capability is no longer declared")
        return capability

    async def render_public_preview(self, invocation, result, *, current):
        return await self._render_bounded_document(
            invocation,
            result,
            current=current,
            expected_origin=InvocationOrigin.WEB_PUBLIC,
        )

    async def render_job_document(self, invocation, document, *, current):
        if invocation.origin is not InvocationOrigin.JOB:
            raise ValueError("job rendering requires a current job run")
        result = CapabilityResult(
            result_id="durable-job-page",
            status=ResultStatus.SUCCESS,
            document=document,
            privacy=document.privacy,
        )
        pages = await self._render_bounded_document(
            invocation, result, current=current, expected_origin=InvocationOrigin.JOB
        )
        return tuple(("image/png", page) for page in pages)

    async def _render_bounded_document(
        self, invocation, result, *, current, expected_origin
    ):
        """Render bounded public web bytes inside the caller's live proof.

        This path has no message target, send claim, personal finished cache,
        or reusable grant pixels. Gateway retains ownership of the invocation.
        """
        from ..presentation.command_card import CommandCardRenderer, CommandPresentation
        from ..presentation.png_validation import PngValidationLimits, validate_png
        from ..yomihime_game_link_sdk.cards import ResourceImage
        from ..yomihime_game_link_sdk.storage import CacheVisibility
        from .collage_cache import (
            collage_snapshots_current,
            inspect_collage_resources,
            load_finished_pages,
            resolve_collage_resources,
            store_finished_pages,
        )

        validate_contract(invocation)
        validate_contract(result)
        if (
            not callable(current)
            or invocation.origin is not expected_origin
            or invocation.grant_id is not None
            or (
                expected_origin is InvocationOrigin.WEB_PUBLIC
                and result.privacy is not Privacy.PUBLIC
            )
            or result.status not in (ResultStatus.SUCCESS, ResultStatus.PARTIAL_SUCCESS)
            or result.document is None
            or (
                expected_origin is InvocationOrigin.WEB_PUBLIC
                and result.document.privacy is not Privacy.PUBLIC
            )
            or result.document.card is None
        ):
            raise ValueError("public preview is unavailable")

        async def check():
            await current()
            self._issuer.require(invocation)
            self._admission.check(
                self._issuer.lease_for(invocation)
                if expected_origin is InvocationOrigin.JOB
                else self._root_lease(invocation)
            )
            capability = self._require_current_module(invocation)
            if expected_origin is InvocationOrigin.WEB_PUBLIC and (
                not supports_public_read_only(capability)
                or InvocationOrigin.WEB_PUBLIC not in capability.effective_origins
            ):
                raise ValueError("public preview is unavailable")

        await check()
        card = result.document.card
        snapshots = None
        scope = None
        versions = ()
        if len(card.blocks) == 1 and type(card.blocks[0]) in (
            DenseCollage,
            WeightedCollage,
        ):
            if self._collage_scope_binder is None:
                raise ValueError("public preview is unavailable")
            if any(
                type(item.image) is ResourceImage
                and item.image.visibility is not CacheVisibility.PUBLIC
                for item in card.blocks[0].items
            ):
                raise ValueError("public preview is unavailable")
            if type(card.blocks[0]) is DenseCollage:
                from ..presentation.layout_dense import plan_dense

                plan_dense(card.blocks[0])
            scope = await self._collage_scope_binder(invocation)
            await check()
            card, versions, snapshots = await inspect_collage_resources(
                card, scope, check
            )
            await check()
        theme = {"core_theme": "warm_paper"}
        if self._command_theme_settings is not None:
            settings = await self._command_theme_settings(invocation.module_id)
            await check()
            theme = {
                "core_theme": settings.core_theme,
                "module_theme": settings.module_theme,
            }
        renderer = self._command_card_renderer or CommandCardRenderer(
            bitmap_timing=lambda: measure_stage("bitmap_render")
        )
        cache_key = None
        pages = None
        if (
            expected_origin is InvocationOrigin.JOB
            and scope is not None
            and snapshots is not None
        ):
            from ..presentation.layout_collage import LAYOUT_VERSION
            from ..presentation.layout_dense import DENSE_LAYOUT_VERSION
            from ..presentation.layout_renderer import apply_theme_selection

            cache_key = "job-collage-v1-" + _fingerprint(
                {
                    "card": apply_theme_selection(card, **theme),
                    "resources": versions,
                    "layout": DENSE_LAYOUT_VERSION
                    if type(card.blocks[0]) is DenseCollage
                    else LAYOUT_VERSION,
                }
            )
            pages = await load_finished_pages(scope, cache_key, check)
            if pages is not None and not await collage_snapshots_current(
                scope, snapshots, check
            ):
                raise ValueError("job source changed")
        cache_hit = pages is not None
        if not cache_hit:
            if scope is not None and snapshots is not None:
                card, resolved = await resolve_collage_resources(
                    card,
                    scope,
                    check,
                    snapshots=snapshots,
                    may_cache_derivatives=True,
                    derivative_visibility=CacheVisibility.PUBLIC,
                )
                if resolved != versions:
                    cache_key = None
                await check()
            with measure_stage("render"):
                presentation = await render_bitmap(
                    renderer,
                    replace(result.document, card=card),
                    audience=DisplayAudience.PRIVATE
                    if expected_origin is InvocationOrigin.JOB
                    else DisplayAudience.PUBLIC,
                    **theme,
                )
            if type(presentation) is not CommandPresentation:
                raise ValueError("bounded rendering is unavailable")
            pages = presentation.bitmaps or (
                (presentation.bitmap,) if presentation.bitmap is not None else ()
            )
        if (
            not pages
            or len(pages) > 8
            or sum(len(page.content) for page in pages) > 16_777_216
        ):
            raise ValueError("public preview exceeds image budget")
        limits = PngValidationLimits(
            max_bytes=4_194_304, max_pixels=(128 * 1024 * 1024) // 36
        )
        for page in pages:
            validate_png(page, limits=limits, collage_profile=True)
        await check()
        if snapshots is not None and not await collage_snapshots_current(
            scope, snapshots, check
        ):
            raise ValueError("public preview source changed")
        if cache_key is not None and not cache_hit:
            await store_finished_pages(scope, cache_key, pages, check)
        await check()
        return tuple(page.content for page in pages)

    def _root_lease(self, invocation: InvocationView) -> AdmissionLease:
        validate_contract(invocation)
        lease = self._issuer.lease_for(invocation)
        if not isinstance(lease, AdmissionLease):
            raise AdmissionError("root output has no exact AdmissionLease")
        return lease

    @asynccontextmanager
    async def _serialized_invocation(self, invocation_id: str) -> AsyncIterator[None]:
        entry = self._locks.get(invocation_id)
        if entry is None:
            entry = _InvocationLockEntry()
            self._locks[invocation_id] = entry
        entry.users += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.users -= 1
            if entry.users == 0 and self._locks.get(invocation_id) is entry:
                del self._locks[invocation_id]

    async def send_prompt(
        self, invocation: InvocationView, result: CapabilityResult, index: int
    ) -> OutputResult:
        """Use the command send gate with a distinct, host-issued round claim."""
        trusted = self._issuer.require(invocation)
        self._admission.check(self._root_lease(trusted))
        capability = self._require_current_module(trusted)
        if (
            trusted.origin is not InvocationOrigin.COMMAND
            or trusted.parent_id is not None
            or trusted.grant_id is not None
            or trusted.conversation_kind
            not in (InvocationConversationKind.DIRECT, InvocationConversationKind.GROUP)
            or not trusted.bot_self_id
            or capability is None
            or not (
                capability.privacy_floor is PrivacyFloor.OWNER
                and trusted.conversation_kind is InvocationConversationKind.DIRECT
                and result.privacy is Privacy.PRIVATE
                or capability.privacy_floor is PrivacyFloor.PUBLIC
                and result.privacy is Privacy.PUBLIC
                and result.command_reply is not None
            )
            or result.status is not ResultStatus.SUCCESS
            or type(index) is not int
            or not 1 <= index <= 8
        ):
            return _failure("invocation_unavailable")
        return await self._command(trusted, CommandOutput(result), prompt_index=index)

    async def _command(
        self, invocation: InvocationView, request: CommandOutput, *, prompt_index=None
    ) -> OutputResult:
        image = {}
        try:
            return await self._command_output(invocation, request, image, prompt_index)
        finally:
            context = image.get("context")
            if context is not None:
                self._generated_png.release(context)
            if not image.get("transferred"):
                self._release_prepared(image)

    async def _command_output(
        self, invocation, request, image, prompt_index
    ) -> OutputResult:
        validate_contract(invocation)
        async with self._serialized_invocation(invocation.invocation_id):
            result = request.result
            try:
                capability = self._require_current_module(invocation)
                if capability is None:
                    raise _OutputFailure("invocation_unavailable")
                public_command = (
                    result.privacy is Privacy.PUBLIC
                    and invocation.grant_id is None
                    and capability.privacy_floor is not PrivacyFloor.OWNER
                )
                collage = self._is_collage(result)
                from ..yomihime_game_link_sdk.display import ImageBlock

                owned_image = (
                    result.privacy is Privacy.PRIVATE
                    and result.document is not None
                    and result.document.card is None
                    and invocation.grant_id is None
                    and sum(
                        type(block) is ImageBlock
                        for block in result.document.ordered_blocks
                    )
                    == 1
                )
                await self._check_result_authority(invocation, capability, result)
                target = await self._target(invocation, result.privacy)
                if result.status is ResultStatus.HANDLED_NO_OUTPUT:
                    return await self._no_output(invocation, result, target)
                if result.analysis_request is not None:

                    async def analysis_current():
                        await self._validate_command_current(invocation, result, target)

                    result = await self._analysis.apply(
                        invocation, target, result, current=analysis_current
                    )
                with measure_stage("render"):
                    if result.command_reply is not None:
                        rendered = result.command_reply
                        image["prepared"] = await self._prepare_reply(
                            invocation, result, target, prompt_index=prompt_index
                        )
                    else:
                        rendered = await self._render(
                            result,
                            invocation=invocation,
                            target=target,
                            image=image
                            if (public_command or collage or owned_image)
                            else None,
                        )
                    if image.get("collage"):
                        try:
                            await self._prepare_collage_image(
                                invocation, result, target, rendered, image
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            self._release_collage_image(image)
                            image.clear()
                            record_image_fallback("component_unavailable")
                self._admission.check(self._root_lease(invocation))
            except _OutputFailure as exc:
                if prompt_index is not None:
                    return _failure(exc.code)
                return await self._controlled(
                    invocation,
                    result.result_id,
                    {"request": request, "code": exc.code},
                    exc.code,
                )
            except Exception:
                if prompt_index is not None:
                    return _failure("output_unavailable")
                return await self._controlled(
                    invocation,
                    result.result_id,
                    {"request": request, "code": "output_unavailable"},
                    "output_unavailable",
                )

            fingerprint = _fingerprint(
                {
                    "result_id": result.result_id,
                    "route": target,
                    "payload": rendered,
                    "image_digest": (
                        tuple(ref.digest for _, ref in image["pages"])
                        if image.get("collage")
                        else image["reference"].digest
                        if "reference" in image
                        else None
                    ),
                    "privacy": result.privacy,
                    "module_id": invocation.module_id,
                    "capability_id": invocation.capability_id,
                }
            )
            try:
                claim = await self._claim(
                    invocation, result.result_id, fingerprint, prompt_index=prompt_index
                )
            except _OutputInProgress:
                return OutputResult(OutputStatus.IN_PROGRESS, result=request)
            except _OutputFailure as exc:
                return _failure(exc.code)
            replay = self._replay(claim, request)
            if replay is not None:
                return replay
            if claim.state is not RootOutputState.CLAIMED:
                return OutputResult(OutputStatus.IN_PROGRESS, result=request)

            lease = self._root_lease(invocation)
            completed: asyncio.Future[OutputResult] = (
                asyncio.get_running_loop().create_future()
            )
            state: dict[str, object] = {}

            async def abort_before_dispatch(
                approval: SendApproval, error_code: str
            ) -> None:
                sending = state.get("sending")
                if (
                    not isinstance(sending, RootOutputClaim)
                    or approval.claim_id != sending.owner_token
                ):
                    return
                await self._root_outputs.abort_before_dispatch(
                    sending,
                    completed_at=self._utc_now(),
                    error_code=_stable_error_code(error_code),
                )

            async def final_check() -> SendApproval | None:
                try:
                    grant_expiry = await self._validate_command_current(
                        invocation, result, target
                    )
                except _OutputFailure as exc:
                    state["failure"] = exc.code
                    state["result"] = await self._complete_controlled_claim(
                        claim, exc.code
                    )
                    return None
                except asyncio.CancelledError:
                    await _drain_cleanup(
                        self._reconcile_cancelled_root_claim(
                            claim, invocation, result.result_id, fingerprint
                        )
                    )
                    raise
                except Exception:
                    state["failure"] = "output_unavailable"
                    state["result"] = await self._complete_controlled_claim(
                        claim, "output_unavailable"
                    )
                    return None

                now = self._utc_now()
                try:
                    sending = await self._root_outputs.begin_sending(
                        claim,
                        now=now,
                        lease_expires_at=now + self._claim_lease,
                    )
                except asyncio.CancelledError:
                    await _drain_cleanup(
                        self._reconcile_cancelled_root_claim(
                            claim, invocation, result.result_id, fingerprint
                        )
                    )
                    raise
                except Exception:
                    await _drain_cleanup(
                        self._reconcile_cancelled_root_claim(
                            claim, invocation, result.result_id, fingerprint
                        )
                    )
                    state["failure"] = "output_claim_unavailable"
                    return None
                if sending is None:
                    state["result"] = OutputResult(
                        OutputStatus.IN_PROGRESS, result=request
                    )
                    return None

                approval = SendApproval(sending.owner_token, ())
                state["sending"] = sending
                # A different runtime may revoke or reset the grant after the
                # durable SENDING transition. Read its current authority before
                # approving the external send.
                try:
                    if invocation.grant_id is not None:
                        grant_expiry = await self._check_result_authority(
                            invocation, capability, result
                        )
                    if capability.privacy_floor is PrivacyFloor.OWNER:
                        if self._owner_authority is None:
                            raise _OutputFailure("owner_proof_unavailable")
                        await self._owner_authority.require_current(invocation)
                    # No await follows the final issuer, registry and admission
                    # checks on success.
                    self._issuer.require(invocation)
                    self._require_current_module(invocation)
                    self._admission.check(lease)
                    if sending.lease_expires_at <= self._utc_now():
                        raise _OutputFailure("invocation_unavailable")
                    if grant_expiry is not None and grant_expiry <= self._utc_now():
                        raise _OutputFailure("grant_unavailable")
                    state["grant_expiry"] = grant_expiry
                except BaseException as exc:
                    code = (
                        exc.code
                        if isinstance(exc, _OutputFailure)
                        else "invocation_unavailable"
                    )
                    await _drain_cleanup(abort_before_dispatch(approval, code))
                    state["failure"] = code
                    return None
                return approval

            async def send(permit: SendPermit) -> object:
                if permit.lease_id != lease.lease_id:
                    raise RuntimeError("send permit does not belong to root invocation")
                sending = state.get("sending")
                if not isinstance(sending, RootOutputClaim):
                    raise RuntimeError("root send has no persisted SENDING claim")
                try:
                    if "prepared" in image:
                        prepared = image["prepared"]
                        try:
                            prepared.require(invocation, result, target)
                            self._issuer.require(invocation)
                            self._require_current_module(invocation)
                            self._admission.check(lease)
                            if sending.lease_expires_at <= self._utc_now():
                                raise _OutputFailure("invocation_unavailable")
                            grant_expiry = state.get("grant_expiry")
                            if (
                                isinstance(grant_expiry, datetime)
                                and grant_expiry <= self._utc_now()
                            ):
                                raise _OutputFailure("grant_unavailable")
                        except Exception:
                            receipt = MessageReceipt(MessageStatus.FAILED)
                        else:
                            with measure_stage("host_send"):
                                receipt = await prepared.dispatch()
                    elif image:
                        audience = (
                            DisplayAudience.PRIVATE
                            if result.privacy is Privacy.PRIVATE
                            else DisplayAudience.PUBLIC
                        )
                        async with self._generated_png.pin(
                            image["context"],
                            image["reference"],
                            invocation=invocation,
                            result=result,
                            expected_target=target,
                            audience=audience,
                        ) as png:
                            content = await png.read_once()
                            with measure_stage("host_send"):
                                receipt = await self._command_sender(
                                    invocation,
                                    result,
                                    target,
                                    RenderedMessage(rendered.text, png_bytes=content),
                                    image_current=lambda: self._generated_png._lease(
                                        png
                                    ),
                                )
                    elif public_command and self._command_sender is not None:
                        with measure_stage("host_send"):
                            receipt = await self._command_sender(
                                invocation, result, target, rendered
                            )
                    else:
                        # Keep private/granted/OWNER text on the original
                        # approved path. Exact-event preparation adds awaits
                        # after Admission's protected authorization handoff.
                        with measure_stage("host_send"):
                            receipt = await self._message_port.send(target, rendered)
                    if not isinstance(receipt, MessageReceipt):
                        receipt = MessageReceipt(MessageStatus.UNKNOWN)
                except asyncio.CancelledError:
                    await _drain_cleanup(
                        self._persist_root_receipt(
                            sending, MessageReceipt(MessageStatus.UNKNOWN)
                        )
                    )
                    if not completed.done():
                        completed.set_result(
                            OutputResult(
                                OutputStatus.UNKNOWN,
                                result=request,
                                error_code="host_send_cancelled",
                            )
                        )
                    raise
                except Exception:
                    receipt = MessageReceipt(MessageStatus.UNKNOWN)
                    final = await self._persist_root_receipt(sending, receipt)
                    if not completed.done():
                        completed.set_result(
                            OutputResult(
                                OutputStatus.UNKNOWN,
                                result=request,
                                error_code=(
                                    None
                                    if final is not None
                                    else "storage_finish_failed"
                                ),
                            )
                        )
                    return receipt
                final = await self._persist_root_receipt(sending, receipt)
                if not completed.done():
                    completed.set_result(
                        self._root_result(request, receipt, final is not None)
                    )
                return receipt

            send_name = f"root-output:{invocation.module_id}:{invocation.invocation_id}"
            observer_registered = False
            if "prepared" in image:
                observer = getattr(self._send_scheduler, "observe_completion", None)
                if not callable(observer):
                    self._release_prepared(image)
                    return await self._complete_controlled_claim(
                        claim, "output_unavailable"
                    )
                observer(send_name, lambda _task: self._release_prepared(image))
                observer_registered = True

            try:
                permit = await self._admission.approve_and_schedule_send(
                    lease,
                    name=send_name,
                    final_check=final_check,
                    sender=send,
                    scheduler=self._send_scheduler,
                    abort_before_dispatch=abort_before_dispatch,
                )
            except asyncio.CancelledError:
                if observer_registered:
                    self._send_scheduler.clear_completion_observer(send_name)
                raise
            except AdmissionError:
                if observer_registered:
                    self._send_scheduler.clear_completion_observer(send_name)
                return await self._complete_controlled_claim(
                    claim, "invocation_unavailable"
                )
            except Exception:
                if observer_registered:
                    self._send_scheduler.clear_completion_observer(send_name)
                failure = state.get("failure")
                return _failure(
                    failure if isinstance(failure, str) else "output_unavailable"
                )
            if permit is None:
                if observer_registered:
                    self._send_scheduler.clear_completion_observer(send_name)
                value = state.get("result")
                if isinstance(value, OutputResult):
                    return value
                failure = state.get("failure")
                if isinstance(failure, str):
                    return _failure(failure)
                return OutputResult(OutputStatus.IN_PROGRESS, result=request)
            if observer_registered:
                image["transferred"] = True
            try:
                return await asyncio.wait_for(
                    asyncio.shield(completed), timeout=self._send_timeout
                )
            except TimeoutError:
                return OutputResult(
                    OutputStatus.UNKNOWN,
                    result=request,
                    error_code="host_send_timeout",
                )

    async def _no_output(self, invocation, result, target) -> OutputResult:
        try:
            claim = await self._claim(
                invocation,
                result.result_id,
                _fingerprint({"result": result, "target": target}),
            )
        except _OutputInProgress:
            return OutputResult(OutputStatus.IN_PROGRESS)
        except _OutputFailure as exc:
            return _failure(exc.code)

        async def current():
            await self._validate_command_current(invocation, result, target)
            self._admission.check(self._root_lease(invocation))

        try:
            await current()
        except (_OutputFailure, AdmissionError) as exc:
            code = (
                exc.code
                if isinstance(exc, _OutputFailure)
                else "invocation_unavailable"
            )
            if claim.state is RootOutputState.CLAIMED:
                return await self._complete_controlled_claim(claim, code)
            return _failure(code)
        replay = self._replay(claim, None)
        if replay is not None:
            return replay
        try:
            completed = await self._root_outputs.complete(
                claim,
                None,
                outcome=RootOutputOutcome.NO_OUTPUT,
                completed_at=self._utc_now(),
            )
        except Exception:
            return _failure("output_finish_unavailable")
        if completed is None:
            return OutputResult(OutputStatus.IN_PROGRESS)
        try:
            await current()
        except _OutputFailure as exc:
            return _failure(exc.code)
        except AdmissionError:
            return _failure("invocation_unavailable")
        return OutputResult(OutputStatus.NO_OUTPUT)

    async def _validate_command_current(
        self,
        invocation: InvocationView,
        result: CapabilityResult,
        expected_target: MessageTarget,
        *,
        _validated_result: bool = False,
    ) -> datetime | None:
        validate_contract(invocation)
        if not _validated_result:
            validate_contract(result)
        try:
            self._issuer.require(invocation)
            capability = self._require_current_module(invocation)
        except Exception:
            raise _OutputFailure("invocation_unavailable") from None
        if capability is None:
            raise _OutputFailure("invocation_unavailable")
        grant_expiry = await self._check_result_authority(
            invocation, capability, result, _validated_result=_validated_result
        )
        current_target = await self._target(invocation, result.privacy)
        if current_target != expected_target:
            raise _OutputFailure("route_changed")
        if capability.privacy_floor is PrivacyFloor.OWNER:
            if self._owner_authority is None:
                raise _OutputFailure("owner_proof_unavailable")
            try:
                await self._owner_authority.require_current(invocation)
            except Exception:
                raise _OutputFailure("owner_proof_unavailable") from None
        # Keep the issuer and registry check as the final synchronous authority
        # read after awaited Grant and route lookups.
        try:
            self._issuer.require(invocation)
            self._require_current_module(invocation)
        except Exception:
            raise _OutputFailure("invocation_unavailable") from None
        return grant_expiry

    async def _reconcile_cancelled_root_claim(
        self,
        original: RootOutputClaim,
        invocation: InvocationView,
        output_identity: str,
        fingerprint: str,
    ) -> None:
        """Resolve an interrupted begin_sending by reading the exact owner row."""
        validate_contract(invocation)
        now = self._utc_now()
        try:
            current = await self._root_outputs.claim(
                original.root_invocation_id,
                output_identity,
                fingerprint,
                original.owner_token,
                now=now,
                lease_expires_at=now + self._claim_lease,
            )
        except Exception:
            return
        if (
            current.claim_generation != original.claim_generation
            or current.owner_token != original.owner_token
        ):
            return
        if current.state is RootOutputState.SENDING:
            await self._root_outputs.abort_before_dispatch(
                current,
                completed_at=self._utc_now(),
                error_code="cancelled_before_dispatch",
            )
        elif current.state is RootOutputState.CLAIMED:
            await self._root_outputs.complete(
                current,
                None,
                outcome=RootOutputOutcome.CONTROLLED_RESULT,
                completed_at=self._utc_now(),
                error_code="cancelled_before_dispatch",
            )

    async def _persist_root_receipt(
        self, sending: RootOutputClaim, receipt: MessageReceipt
    ) -> RootOutputClaim | None:
        try:
            return await self._root_outputs.complete(
                sending,
                receipt,
                outcome=RootOutputOutcome.MESSAGE,
                completed_at=self._utc_now(),
            )
        except Exception:
            return None

    @staticmethod
    def _root_result(
        request: CommandOutput, receipt: MessageReceipt, persisted: bool
    ) -> OutputResult:
        status = {
            MessageStatus.ACCEPTED: OutputStatus.SENT,
            MessageStatus.FAILED: OutputStatus.FAILED,
            MessageStatus.UNKNOWN: OutputStatus.UNKNOWN,
        }[receipt.status]
        return OutputResult(
            status,
            result=request,
            receipt=receipt,
            error_code=None if persisted else "storage_finish_failed",
        )

    async def _check_result_authority(
        self,
        invocation: InvocationView,
        capability: CapabilityDescriptor,
        result: CapabilityResult,
        *,
        _validated_result: bool = False,
    ) -> datetime | None:
        validate_contract(invocation)
        validate_contract(capability)
        if not _validated_result:
            validate_contract(result)
        if not isinstance(result, CapabilityResult):
            raise _OutputFailure("invalid_result")
        owner_floor = capability.privacy_floor is PrivacyFloor.OWNER
        if owner_floor:
            if (
                self._owner_authority is None
                or invocation.grant_id is not None
                or invocation.grant_revision is not None
                or result.privacy is not Privacy.PRIVATE
            ):
                raise _OutputFailure("owner_proof_unavailable")
            try:
                await self._owner_authority.require_current(invocation)
            except Exception:
                raise _OutputFailure("owner_proof_unavailable") from None
        elif result.privacy is Privacy.PRIVATE and invocation.grant_id is None:
            raise _OutputFailure("grant_required")
        if (
            capability.privacy_floor is PrivacyFloor.PRIVATE
            and invocation.grant_id is None
        ):
            raise _OutputFailure("grant_required")
        if invocation.grant_id is not None:
            if invocation.grant_revision is None or invocation.actor_id is None:
                raise _OutputFailure("grant_unavailable")
            try:
                self._admission.check(self._root_lease(invocation))
                principal_id = await self._principal_resolver.principal_id(invocation)
                self._admission.check(self._root_lease(invocation))
            except (PrincipalResolutionDenied, PrincipalResolutionUnavailable):
                raise _OutputFailure("grant_unavailable") from None
            except Exception:
                raise _OutputFailure("grant_unavailable") from None
            grant = await self._grants.current_grant(invocation.grant_id)
            now = self._now()
            if (
                grant is None
                or grant.status is not GrantStatus.ACTIVE
                or grant.grant_id != invocation.grant_id
                or grant.revision != invocation.grant_revision
                or grant.principal_id != principal_id
                or grant.module_id != invocation.module_id
                or (grant.expires_at is not None and grant.expires_at <= now)
            ):
                raise _OutputFailure("grant_unavailable")
            return grant.expires_at
        return None

    async def _target(
        self, invocation: InvocationView, privacy: Privacy
    ) -> MessageTarget:
        validate_contract(invocation)
        validate_contract(privacy)
        if invocation.adapter_id is None or invocation.conversation_id is None:
            raise _OutputFailure("route_unavailable")
        try:
            route = await self._conversations.resolve(invocation)
        except Exception:
            route = None
        if (
            not isinstance(route, ConversationRef)
            or route.adapter_id != invocation.adapter_id
            or route.conversation_id != invocation.conversation_id
        ):
            raise _OutputFailure("route_unavailable")
        authorized = privacy is Privacy.PRIVATE or invocation.grant_id is not None
        if authorized and route.kind is not ConversationKind.DIRECT:
            raise _OutputFailure("private_recipient_required")
        return MessageTarget(
            conversation_id=route.conversation_id,
            recipient_id=invocation.actor_id
            if route.kind is ConversationKind.DIRECT
            else None,
            conversation=route,
            authorized=authorized,
        )

    @staticmethod
    def _is_collage(result: CapabilityResult) -> bool:
        document = result.document
        card = None if document is None else document.card
        return (
            card is not None
            and len(card.blocks) == 1
            and type(card.blocks[0]) in (WeightedCollage, DenseCollage)
        )

    def _release_prepared(self, resources):
        prepared = resources.get("prepared")
        if (
            prepared is not None
            and prepared.release is not None
            and not resources.get("released")
        ):
            resources["released"] = True
            prepared.release()
        self._release_collage_image(resources)

    async def _prepare_reply(self, invocation, result, target, *, prompt_index):
        from .prepared_command import PreparedCommand

        if (
            self._reply_preparer is None
            or invocation.origin is not InvocationOrigin.COMMAND
            or invocation.parent_id is not None
            or invocation.grant_id is not None
            or not invocation.actor_id
            or target.conversation is None
            or invocation.conversation_kind is None
            or target.conversation.kind.value != invocation.conversation_kind.value
        ):
            raise _OutputFailure("command_reply_unavailable")
        prepared = await self._reply_preparer(
            invocation, result, target, prompt_index=prompt_index
        )
        if type(prepared) is not PreparedCommand:
            raise _OutputFailure("command_reply_unavailable")
        try:
            prepared.require(invocation, result, target)
        except BaseException:
            if prepared.release is not None:
                prepared.release()
            raise
        return prepared

    def _release_collage_image(self, image: dict) -> None:
        if not image.get("collage") or image.get("released"):
            return
        image["released"] = True
        for pin in tuple(image.get("pins", ())):
            try:
                pin.release()
            except Exception:
                pass
        coordinator = self._collage_png
        if coordinator is not None:
            for context, _ in tuple(image.get("pages", ())):
                try:
                    coordinator.release(context)
                except Exception:
                    pass

    async def _prepare_collage_image(
        self, invocation, result, target, rendered, image: dict
    ) -> None:
        if not image.get("collage"):
            return
        coordinator = self._collage_png
        if coordinator is None or self._command_preparer is None:
            raise RuntimeError("collage output is unavailable")
        audience = (
            DisplayAudience.PRIVATE
            if result.privacy is Privacy.PRIVATE
            else DisplayAudience.PUBLIC
        )
        contents = []
        for context, reference in image["pages"]:
            pin = await coordinator.acquire(
                context,
                reference,
                invocation=invocation,
                result=result,
                expected_target=target,
                audience=audience,
            )
            image["pins"].append(pin)
            contents.append(await pin.read_once())

        def image_current() -> None:
            for pin in image["pins"]:
                coordinator._lease(pin)

        prepared = await self._command_preparer(
            invocation,
            result,
            target,
            RenderedMessage(rendered.text, png_pages=tuple(contents)),
            image_current=image_current,
        )
        from .prepared_command import PreparedCommand

        if type(prepared) is not PreparedCommand:
            raise TypeError("command preparer returned an invalid result")
        prepared.require(invocation, result, target)
        image["prepared"] = prepared

    async def _render_owned_png(
        self, invocation, result, target, document, image, block
    ):
        """Explicit one-image private reply through the existing prepared sender."""
        import struct

        from ..presentation.card_bitmap import RenderedBitmap
        from ..presentation.command_card import CommandCardRenderer, CommandPresentation
        from ..presentation.png_validation import PngValidationLimits, validate_png
        from ..yomihime_game_link_sdk.storage import CacheVisibility
        from .generated_png import GeneratedPngCoordinator, GeneratedPngLimits

        async def current():
            await self._validate_command_current(
                invocation, result, target, _validated_result=True
            )
            self._admission.check(self._root_lease(invocation))

        await current()
        scope = await self._collage_scope_binder(invocation)
        await current()
        metadata = await scope.resources.metadata(
            block.asset_id, visibility=CacheVisibility.USER
        )
        await current()
        if (
            metadata is None
            or metadata.scope.kind is not OwnershipKind.USER
            or metadata.media_type != "image/png"
            or not 24 <= metadata.size_bytes <= 4194304
        ):
            raise ValueError("owned PNG is unavailable")
        content = await scope.resources.read(
            block.asset_id, visibility=CacheVisibility.USER
        )
        await current()
        if len(content) < 24:
            raise ValueError("owned PNG is invalid")
        width, height = struct.unpack(">II", content[16:24])
        bitmap = RenderedBitmap(content, width, height)
        validate_png(
            bitmap,
            limits=PngValidationLimits(
                max_bytes=4194304, max_pixels=(128 * 1024 * 1024) // 36
            ),
            collage_profile=True,
        )
        await current()
        renderer = self._command_card_renderer or CommandCardRenderer(
            bitmap_timing=lambda: measure_stage("bitmap_render")
        )
        from ..yomihime_game_link_sdk.display import ImageBlock, TextBlock

        text_blocks = tuple(
            item for item in document.ordered_blocks if type(item) is not ImageBlock
        )
        text_document = replace(
            document,
            ordered_blocks=text_blocks or (TextBlock(block.alt_text or "图片"),),
        )
        text = renderer(text_document, audience=DisplayAudience.PRIVATE, image=False)
        if type(text) is not CommandPresentation:
            raise ValueError("owned PNG presentation is invalid")
        if self._collage_png is None:
            self._collage_png = GeneratedPngCoordinator(
                output_authority=self,
                limits=GeneratedPngLimits.collage(),
                collage_profile=True,
            )
        context = await self._collage_png.bind(invocation, result)
        image.update(collage=True, pages=[(context, None)], pins=[], released=False)
        reference = await self._collage_png.register(context, bitmap)
        image["pages"][0] = (context, reference)
        await current()
        return RenderedMessage(text.text)

    async def _render(
        self,
        result: CapabilityResult,
        *,
        invocation: InvocationView | None = None,
        target: MessageTarget | None = None,
        image: dict | None = None,
    ) -> RenderedMessage:
        validate_contract(result)
        if result.status is ResultStatus.ERROR:
            message = _ERROR_MESSAGES.get(result.error.code, "request failed")
            if invocation is not None and invocation.origin is InvocationOrigin.COMMAND:
                reviewed = self._command_error_messages.get(
                    (invocation.module_id, invocation.capability_id, result.error.code),
                    (),
                )
                if result.error.message in reviewed:
                    message = result.error.message
            if result.error.retry_after_seconds is not None:
                message += f" 建议等待 {result.error.retry_after_seconds} 秒后重试。"
            return RenderedMessage(message)
        if result.document is None:
            raise _OutputFailure("invalid_result")
        audience = (
            DisplayAudience.PRIVATE
            if result.privacy is Privacy.PRIVATE
            else DisplayAudience.PUBLIC
        )
        document = result.document
        projector = self._command_heading_projector
        heading_context = None
        if (
            projector is not None
            and invocation is not None
            and invocation.origin is InvocationOrigin.COMMAND
            and invocation.parent_id is None
        ):
            # Authority failures retain _command's existing safe classification;
            # they are not failures of the injected presentation policy.
            self._issuer.require(invocation)
            capability = self._require_current_module(invocation)
            if capability is None:
                raise ValueError("command capability is unavailable")
            module = self._registry.snapshot().module(invocation.module_id)
            heading_context = (module.manifest, capability)
        try:
            if projector is not None and heading_context is not None:
                heading = projector(*heading_context, document)
                if (
                    type(heading) is not tuple
                    or len(heading) != 2
                    or any(type(value) is not str for value in heading)
                ):
                    raise ValueError("invalid command heading")
                # The injected policy can change only display headings, never
                # facts, blocks, privacy, sources or resource references.
                document = replace(document, title=heading[0], subject=heading[1])
                validate_contract(document)
            if image is not None and self._command_card_renderer is not None:
                from ..presentation.command_card import CommandPresentation
                from ..yomihime_game_link_sdk.display import ImageBlock
                from .generated_png import GeneratedPngCoordinator, GeneratedPngError

                owned_images = tuple(
                    block
                    for block in document.ordered_blocks
                    if type(block) is ImageBlock
                )
                if (
                    len(owned_images) == 1
                    and document.card is None
                    and invocation is not None
                    and target is not None
                    and invocation.origin is InvocationOrigin.COMMAND
                    and invocation.grant_id is None
                    and result.privacy is Privacy.PRIVATE
                    and self._collage_scope_binder is not None
                ):
                    return await self._render_owned_png(
                        invocation, result, target, document, image, owned_images[0]
                    )

                if self._is_collage(result):
                    return await self._render_collage(
                        invocation, result, target, document, audience, image
                    )

                theme = {}
                inherited_logo = None
                if document.card is not None and self._command_card_logo is not None:
                    try:
                        if document.card.logo is None:
                            inherited_logo = await self._command_card_logo(
                                invocation.module_id
                            )
                            document = replace(
                                document,
                                card=replace(document.card, logo=inherited_logo),
                            )
                    except Exception:
                        theme["image"] = False
                        record_image_fallback("logo_unavailable")
                if (
                    document.card is not None
                    and self._command_theme_settings is not None
                ):
                    settings = await self._command_theme_settings(invocation.module_id)
                    theme.update(
                        {
                            "core_theme": settings.core_theme,
                            "module_theme": settings.module_theme,
                        }
                    )
                presentation = await render_bitmap(
                    self._command_card_renderer, document, audience=audience, **theme
                )
                if type(presentation) is not CommandPresentation:
                    raise ValueError("invalid command presentation")
                if presentation.svg_logo_failed and inherited_logo is not None:
                    # Only the inherited header logo may have a verified raster
                    # equivalent. Explicit SDK assets keep their original policy.
                    try:
                        raster = await self._command_card_logo(
                            invocation.module_id, raster=True
                        )
                    except Exception:
                        raster = None
                    if raster is not None:
                        retry = await render_bitmap(
                            self._command_card_renderer,
                            replace(document, card=replace(document.card, logo=raster)),
                            audience=audience,
                            **theme,
                        )
                        if (
                            type(retry) is not CommandPresentation
                            or retry.text != presentation.text
                        ):
                            raise ValueError("invalid logo replacement")
                        if retry.bitmap is not None:
                            record_image_fallback(
                                presentation.image_failure, used_png_logo=True
                            )
                        presentation = retry
                if presentation.bitmap is None and theme.get("image") is not False:
                    record_image_fallback(presentation.image_failure or "renderer_busy")
                if presentation.bitmap is not None:
                    if self._generated_png is None:
                        self._generated_png = GeneratedPngCoordinator(
                            output_authority=self
                        )
                    context = None
                    try:
                        context = await self._generated_png.bind(invocation, result)
                        reference = await self._generated_png.register(
                            context, presentation.bitmap
                        )
                    except GeneratedPngError as exc:
                        if context is not None:
                            self._generated_png.release(context)
                        if exc.reason not in (
                            "image_invalid",
                            "image_budget",
                            "dependency_missing",
                        ):
                            raise
                        record_image_fallback(exc.reason)
                    except BaseException:
                        if context is not None:
                            self._generated_png.release(context)
                        raise
                    else:
                        image.update(context=context, reference=reference)
                return RenderedMessage(presentation.text)
            output = await self._renderer.render(
                document, limits=self._limits, audience=audience
            )
            validate_contract(output)
        except _OutputFailure:
            raise
        except Exception:
            if invocation is not None:
                try:
                    self._issuer.require(invocation)
                    self._require_current_module(invocation)
                    self._admission.check(self._root_lease(invocation))
                except Exception:
                    raise _OutputFailure("invocation_unavailable") from None
            raise _OutputFailure("display_render_failed") from None
        from ..yomihime_game_link_sdk.display import DisplayOutput

        if type(output) is not DisplayOutput:
            raise _OutputFailure("display_render_failed")
        return RenderedMessage(output.text, output.resource_ids)

    async def _render_collage(
        self, invocation, result, target, document, audience, image
    ) -> RenderedMessage:
        """Select only the validated sole collage for the larger local profile."""
        from ..presentation.card_bitmap import BitmapUnavailable
        from ..presentation.command_card import (
            TOO_LARGE,
            CommandCardRenderer,
            CommandPresentation,
        )
        from ..presentation.layout_collage import LAYOUT_VERSION
        from ..presentation.layout_dense import DENSE_LAYOUT_VERSION, plan_dense
        from ..presentation.layout_renderer import apply_theme_selection
        from .collage_cache import (
            CollageBudgetExceeded,
            RequiredCollageResourceUnavailable,
            collage_snapshots_current,
            inspect_collage_resources,
            load_finished_pages,
            resolve_collage_resources,
            store_finished_pages,
        )
        from .generated_png import (
            GeneratedPngCoordinator,
            GeneratedPngError,
            GeneratedPngLimits,
        )

        text_presentation = self._command_card_renderer(
            document, audience=audience, image=False
        )
        if type(text_presentation) is not CommandPresentation:
            raise ValueError("invalid collage presentation")
        if (
            text_presentation.text == TOO_LARGE
            and type(self._command_card_renderer) is CommandCardRenderer
        ):
            # A 200-row poster can exceed the ordinary 6,000-character/
            # 200-line command budget. The existing projector still enforces
            # its 24,000-character complete-content bound for this local case.
            text_presentation = CommandCardRenderer(
                max_text_chars=24_000,
                max_text_lines=1_024,
            )(document, audience=audience, image=False)
        fallback = RenderedMessage(text_presentation.text)
        # Keep the immutable declaration's structural validation outside the
        # per-resource authority loop. Current permissions/routes are still
        # checked at each storage boundary and immediately before sending.
        validate_contract(result)
        if (
            invocation is None
            or target is None
            or self._collage_scope_binder is None
            or self._command_preparer is None
        ):
            return fallback

        async def current():
            await self._validate_command_current(
                invocation, result, target, _validated_result=True
            )
            self._admission.check(self._root_lease(invocation))

        try:
            scope = await self._collage_scope_binder(invocation)
            await current()
            card = document.card
            if card.logo is None and self._command_card_logo is not None:
                try:
                    logo = await self._command_card_logo(invocation.module_id)
                    await current()
                    card = replace(card, logo=logo)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    record_image_fallback("logo_unavailable")
                    return fallback
            if type(card.blocks[0]) is DenseCollage:
                # Admission geometry must precede even the initial source IO.
                plan_dense(card.blocks[0])
            card, versions, snapshots = await inspect_collage_resources(
                card, scope, current
            )
            theme = {"core_theme": "warm_paper"}
            if self._command_theme_settings is not None:
                settings = await self._command_theme_settings(invocation.module_id)
                await current()
                theme = {
                    "core_theme": settings.core_theme,
                    "module_theme": settings.module_theme,
                }
            selected = apply_theme_selection(card, **theme)
            cache_key = "collage-v2-" + _fingerprint(
                {
                    "layout": DENSE_LAYOUT_VERSION
                    if type(card.blocks[0]) is DenseCollage
                    else LAYOUT_VERSION,
                    "card": selected,
                    "resources": versions,
                }
            )
            # Grant results can contain authorized facts even when their image
            # references are public. Never persist such finished pixels in the
            # user-wide partition; revoked grants must not leave reusable art.
            may_cache_finished = invocation.grant_id is None
            bitmaps = (
                await load_finished_pages(scope, cache_key, current)
                if may_cache_finished
                else None
            )
            cache_hit = bitmaps is not None
            if cache_hit and not await collage_snapshots_current(
                scope, snapshots, current
            ):
                bitmaps = None
                cache_hit = False
                may_cache_finished = False
            if not cache_hit:
                if snapshots is not None:
                    card, resolved_versions = await resolve_collage_resources(
                        card,
                        scope,
                        current,
                        snapshots=snapshots,
                        may_cache_derivatives=may_cache_finished,
                    )
                    if resolved_versions != versions:
                        may_cache_finished = False
                presentation = await render_bitmap(
                    self._command_card_renderer,
                    replace(document, card=card),
                    audience=audience,
                    **theme,
                )
                if type(presentation) is not CommandPresentation:
                    raise ValueError("invalid collage presentation")
                bitmaps = presentation.bitmaps
                if not bitmaps:
                    record_image_fallback(presentation.image_failure or "renderer_busy")
            if not bitmaps or len(bitmaps) > 8:
                return RenderedMessage(
                    fallback.text
                    + "\n拼图未能在输出预算内生成；请降低清晰度或数量，或选用较小倍率预设后重试。"
                )
            if sum(len(bitmap.content) for bitmap in bitmaps) > 16_777_216:
                record_image_fallback("image_budget")
                return fallback
            if self._collage_png is None:
                self._collage_png = GeneratedPngCoordinator(
                    output_authority=self,
                    limits=GeneratedPngLimits.collage(),
                    collage_profile=True,
                )
            image.update(collage=True, pages=[], pins=[], released=False)
            for bitmap in bitmaps:
                context = await self._collage_png.bind(invocation, result)
                image["pages"].append((context, None))
                reference = await self._collage_png.register(context, bitmap)
                image["pages"][-1] = (context, reference)
            if not cache_hit and may_cache_finished:
                await store_finished_pages(scope, cache_key, bitmaps, current)
            return fallback
        except asyncio.CancelledError:
            self._release_collage_image(image)
            raise
        except RequiredCollageResourceUnavailable:
            record_image_fallback("asset_unavailable")
            self._release_collage_image(image)
            image.clear()
            return fallback
        except (CollageBudgetExceeded, BitmapUnavailable) as exc:
            record_image_fallback(
                exc.reason if isinstance(exc, BitmapUnavailable) else "image_budget"
            )
            self._release_collage_image(image)
            image.clear()
            return RenderedMessage(
                fallback.text
                + "\n拼图超过页面或素材预算；请降低清晰度或数量，或选用较小倍率预设后重试。"
            )
        except GeneratedPngError as exc:
            self._release_collage_image(image)
            image.clear()
            if exc.reason in ("image_invalid", "image_budget", "dependency_missing"):
                record_image_fallback(exc.reason)
                return fallback
            raise
        except Exception:
            self._release_collage_image(image)
            image.clear()
            raise

    async def _tool_result(
        self, invocation: InvocationView, source: CapabilityResult
    ) -> OutputResult:
        validate_contract(invocation)
        validate_contract(source)
        try:
            self._issuer.require(invocation)
            request = await self._project_public_tool(invocation, source)
        except _OutputFailure as exc:
            return await self._controlled(
                invocation,
                source.result_id,
                {"source": source, "route": "tool"},
                exc.code,
            )
        except Exception:
            return _failure("invocation_unavailable")
        if request is None:
            return await self._controlled(
                invocation,
                source.result_id,
                {"source": source, "route": "tool"},
                "tool_result_not_public",
            )
        try:
            claim = await self._claim(
                invocation,
                source.result_id,
                _fingerprint(
                    {
                        "source": source,
                        "facts": request,
                        "module_id": invocation.module_id,
                        "capability_id": invocation.capability_id,
                    }
                ),
            )
        except _OutputFailure as exc:
            return _failure(exc.code)
        except _OutputInProgress:
            return OutputResult(OutputStatus.IN_PROGRESS, result=request)
        try:
            request = await self._project_public_tool(invocation, source)
        except _OutputFailure as exc:
            if claim.state is RootOutputState.CLAIMED:
                return await self._complete_controlled_claim(claim, exc.code)
            return _failure(exc.code)
        except Exception:
            if claim.state is RootOutputState.CLAIMED:
                return await self._complete_controlled_claim(
                    claim, "tool_result_not_public"
                )
            return _failure("tool_result_not_public")
        if request is None:
            if claim.state is RootOutputState.CLAIMED:
                return await self._complete_controlled_claim(
                    claim, "tool_result_not_public"
                )
            return _failure("tool_result_not_public")
        replay = self._replay(claim, request)
        if replay is not None:
            return replay
        if claim.state is not RootOutputState.CLAIMED:
            return OutputResult(OutputStatus.IN_PROGRESS, result=request)
        try:
            completed = await self._root_outputs.complete(
                claim,
                None,
                outcome=RootOutputOutcome.TOOL_RETURNED,
                completed_at=self._utc_now(),
            )
        except Exception:
            return _failure("output_finish_unavailable")
        if completed is None:
            return OutputResult(OutputStatus.IN_PROGRESS, result=request)
        # Completion itself is awaited. An issuer or policy change during that
        # wait must suppress the facts even though the idempotency outcome is
        # already terminal; do not issue a new claim or expose stale facts.
        try:
            final_request = await self._project_public_tool(invocation, source)
        except _OutputFailure as exc:
            return _failure(exc.code)
        except Exception:
            return _failure("tool_result_not_public")
        if final_request is None:
            return _failure("tool_result_not_public")
        return OutputResult(OutputStatus.TOOL_RESULT, result=final_request)

    async def _project_public_tool(
        self, invocation: InvocationView, source: CapabilityResult
    ) -> ToolOutput | None:
        validate_contract(invocation)
        validate_contract(source)
        try:
            self._issuer.require(invocation)
            capability = self._require_current_module(invocation)
        except Exception:
            raise _OutputFailure("invocation_unavailable") from None
        if capability is None:
            raise _OutputFailure("invocation_unavailable")
        snapshot = self._registry.snapshot()
        module = snapshot.module(invocation.module_id)
        declared_tool = any(
            item.capability_id == invocation.capability_id
            for item in module.manifest.tools
        )
        if (
            not declared_tool
            or capability.privacy_floor is not PrivacyFloor.PUBLIC
            or not supports_public_read_only(capability)
            or not tool_allowed(capability)
            or invocation.grant_id is not None
            or not isinstance(source, CapabilityResult)
            or source.privacy is not Privacy.PUBLIC
            or (
                source.document is not None
                and source.document.privacy is not Privacy.PUBLIC
            )
            or not isinstance(source.model_facts, FactDocument)
        ):
            return None
        try:
            await _require_public_fact_resources(
                source.model_facts, self._resource_visibility
            )
        except _OutputFailure:
            raise
        except Exception:
            raise _OutputFailure("tool_resource_visibility_unavailable") from None
        # Resource lookups are awaited. Revalidate issuer and Registry afterwards
        # so a module disabled during a probe cannot return facts.
        try:
            self._issuer.require(invocation)
            latest = self._require_current_module(invocation)
        except Exception:
            raise _OutputFailure("invocation_unavailable") from None
        if latest is None or latest != capability:
            raise _OutputFailure("invocation_unavailable")
        return ToolOutput(source.model_facts)

    async def _subscription(
        self, invocation: InvocationView, request: SubscriptionOutput
    ) -> OutputResult:
        validate_contract(invocation)
        event = request.event
        try:
            record = await self._subscription_record(invocation, event)
            fingerprint = _fingerprint(
                {
                    "event": event,
                    "record": record,
                    "scope": invocation.subscription_scope,
                    "route": (
                        invocation.adapter_id,
                        invocation.conversation_kind,
                        invocation.conversation_id,
                        invocation.delivery_route,
                    ),
                }
            )
            claim = await self._claim(invocation, event.idempotency_key, fingerprint)
        except _OutputFailure as exc:
            return _failure(exc.code)
        except _OutputInProgress:
            return OutputResult(OutputStatus.IN_PROGRESS, result=request)
        except Exception:
            return _failure("subscription_unavailable")

        replay = self._replay(claim, request)
        if replay is not None:
            return replay
        if claim.state is not RootOutputState.CLAIMED:
            return OutputResult(OutputStatus.IN_PROGRESS, result=request)

        # Re-read mutable authority after the root claim and immediately before
        # enqueue. Delivery independently repeats authority checks before send.
        try:
            current_record = await self._subscription_record(invocation, event)
        except _OutputFailure as exc:
            return await self._complete_controlled_claim(claim, exc.code)
        except Exception:
            return await self._complete_controlled_claim(
                claim, "subscription_unavailable"
            )
        if current_record != record:
            return await self._complete_controlled_claim(
                claim, "subscription_revision_changed"
            )

        try:
            existing = await self._deliveries.current_event(
                event.event_key,
                event.event_version,
                subscription_id=event.subscription_id,
                subscription_revision=event.subscription_revision,
            )
            if existing is not None:
                if not _same_delivery_payload(existing, event):
                    return await self._complete_controlled_claim(
                        claim, "delivery_event_conflict"
                    )
            else:
                persisted = await self._deliveries.create_event(event)
                if not _same_delivery_payload(persisted, event):
                    return await self._complete_controlled_claim(
                        claim, "delivery_event_conflict"
                    )
        except Exception:
            # create_event may have committed before a connection failure. Keep
            # CLAIMED so a retry can inspect the exact persisted event safely.
            return OutputResult(OutputStatus.IN_PROGRESS, result=request)

        try:
            completed = await self._root_outputs.complete(
                claim,
                None,
                outcome=RootOutputOutcome.SUBSCRIPTION_ENQUEUED,
                completed_at=self._utc_now(),
            )
        except Exception:
            # The event itself is durable; replay will verify it and complete
            # the receipt-free output record without creating a second event.
            return OutputResult(OutputStatus.IN_PROGRESS, result=request)
        if completed is None:
            return OutputResult(OutputStatus.IN_PROGRESS, result=request)
        return OutputResult(OutputStatus.SUBSCRIPTION_ENQUEUED, result=request)

    async def _subscription_record(
        self, invocation: InvocationView, event: DeliveryEvent
    ):
        validate_contract(invocation)
        if (
            invocation.parent_id is not None
            or invocation.origin is not InvocationOrigin.SUBSCRIPTION
            or invocation.actor_id is None
            or invocation.subscription_id != event.subscription_id
            or invocation.subscription_revision != event.subscription_revision
            or invocation.subscription_scope is None
            or invocation.conversation_kind is None
            or invocation.adapter_id is None
            or invocation.conversation_id is None
            or invocation.delivery_route is None
        ):
            raise _OutputFailure("subscription_invocation_invalid")
        self._issuer.require(invocation)
        self._require_current_module(invocation)
        record = await self._subscriptions.current(event.subscription_id)
        if (
            record is None
            or record.status is not SubscriptionStatus.ACTIVE
            or record.subscription_id != invocation.subscription_id
            or record.revision != invocation.subscription_revision
            or record.owner_id != invocation.actor_id
            or record.module_id != invocation.module_id
            or record.owner_id != event.owner_id
            or record.grant != event.grant
            or record.recipient != event.recipient
            or event.state is not DeliveryState.PENDING
        ):
            raise _OutputFailure("subscription_revision_changed")

        recipient = event.recipient
        if (
            recipient.adapter_id != invocation.adapter_id
            or recipient.kind.value != invocation.conversation_kind.value
            or recipient.conversation_id != invocation.conversation_id
            or recipient.delivery_route != invocation.delivery_route
        ):
            raise _OutputFailure("subscription_route_mismatch")

        scope_kind = record.collection_key.scope.kind
        expected_scope = {
            OwnershipKind.PUBLIC: InvocationSubscriptionScope.PUBLIC,
            OwnershipKind.USER: InvocationSubscriptionScope.USER,
            OwnershipKind.AUTHORIZED: InvocationSubscriptionScope.AUTHORIZED,
        }[scope_kind]
        if expected_scope is not invocation.subscription_scope:
            raise _OutputFailure("subscription_scope_mismatch")
        if scope_kind is OwnershipKind.AUTHORIZED:
            if (
                record.grant is None
                or record.grant != event.grant
                or recipient.kind is not ConversationKind.DIRECT
                or event.display_data.privacy is not Privacy.PRIVATE
                or invocation.grant_id != record.grant.grant_id
                or invocation.grant_revision != record.grant.revision
            ):
                raise _OutputFailure("grant_unavailable")
        elif invocation.grant_id is not None or event.grant is not None:
            raise _OutputFailure("subscription_scope_mismatch")
        if (
            scope_kind is OwnershipKind.PUBLIC
            and event.display_data.privacy is Privacy.PRIVATE
        ):
            raise _OutputFailure("privacy_rejected")
        if record.grant is not None:
            grant = await self._grants.current_grant(record.grant.grant_id)
            now = self._utc_now()
            if (
                grant is None
                or grant.status is not GrantStatus.ACTIVE
                or grant.revision != record.grant.revision
                or grant.principal_id != record.owner_id
                or grant.module_id != record.module_id
                or (grant.expires_at is not None and grant.expires_at <= now)
            ):
                raise _OutputFailure("grant_unavailable")
        return record

    async def _claim(
        self,
        invocation: InvocationView,
        output_identity: str,
        fingerprint: str,
        *,
        prompt_index: int | None = None,
    ) -> RootOutputClaim:
        validate_contract(invocation)
        now = self._utc_now()
        owner_token = uuid4().hex
        try:
            claim = await self._root_outputs.claim(
                invocation.invocation_id
                if prompt_index is None
                else f"prompt:{invocation.invocation_id}:{prompt_index}",
                output_identity,
                fingerprint,
                owner_token,
                now=now,
                lease_expires_at=now + self._claim_lease,
            )
        except RootOutputConflict:
            raise _OutputFailure("root_output_conflict") from None
        except Exception:
            raise _OutputFailure("output_claim_unavailable") from None
        if (
            claim.state in (RootOutputState.CLAIMED, RootOutputState.SENDING)
            and claim.owner_token != owner_token
        ):
            raise _OutputInProgress()
        return claim

    def _replay(
        self, claim: RootOutputClaim, request: OutputRequest | None
    ) -> OutputResult | None:
        if claim.state is RootOutputState.UNKNOWN:
            return OutputResult(
                OutputStatus.UNKNOWN, result=request, error_code=claim.error_code
            )
        if claim.state is RootOutputState.CLAIMED:
            return None
        if claim.state is RootOutputState.SENDING:
            return OutputResult(OutputStatus.IN_PROGRESS, result=request)
        if claim.state is not RootOutputState.COMPLETED:
            return _failure("output_state_invalid")
        if claim.outcome is RootOutputOutcome.MESSAGE:
            assert claim.receipt is not None
            status = {
                MessageStatus.ACCEPTED: OutputStatus.SENT,
                MessageStatus.FAILED: OutputStatus.FAILED,
                MessageStatus.UNKNOWN: OutputStatus.UNKNOWN,
            }[claim.receipt.status]
            return OutputResult(status, result=request, receipt=claim.receipt)
        if claim.outcome is RootOutputOutcome.TOOL_RETURNED:
            return OutputResult(OutputStatus.TOOL_RESULT, result=request)
        if claim.outcome is RootOutputOutcome.NO_OUTPUT:
            return OutputResult(OutputStatus.NO_OUTPUT)
        if claim.outcome is RootOutputOutcome.SUBSCRIPTION_ENQUEUED:
            return OutputResult(OutputStatus.SUBSCRIPTION_ENQUEUED, result=request)
        return _failure(claim.error_code or "output_failed")

    async def _controlled(
        self,
        invocation: InvocationView,
        output_identity: str,
        payload: object,
        code: str,
    ) -> OutputResult:
        validate_contract(invocation)
        try:
            claim = await self._claim(
                invocation, output_identity, _fingerprint(payload)
            )
        except _OutputInProgress:
            return OutputResult(OutputStatus.IN_PROGRESS)
        except _OutputFailure as exc:
            return _failure(exc.code)
        replay = self._replay(claim, None)
        if replay is not None:
            return replay
        return await self._complete_controlled_claim(claim, code)

    async def _complete_controlled_claim(
        self, claim: RootOutputClaim, code: str
    ) -> OutputResult:
        if claim.state is not RootOutputState.CLAIMED:
            return OutputResult(OutputStatus.PENDING, error_code=code)
        try:
            completed = await self._root_outputs.complete(
                claim,
                None,
                outcome=RootOutputOutcome.CONTROLLED_RESULT,
                completed_at=self._utc_now(),
                error_code=code,
            )
        except Exception:
            return _failure("output_finish_unavailable")
        if completed is None:
            return OutputResult(OutputStatus.PENDING, error_code=code)
        return _failure(code)

    def _utc_now(self) -> datetime:
        value = self._now()
        if (
            not isinstance(value, datetime)
            or value.tzinfo is None
            or value.utcoffset() is None
            or value.utcoffset().total_seconds() != 0
        ):
            raise ValueError("output clock must return an aware UTC instant")
        return value.astimezone(UTC)


class _OutputFailure(Exception):
    def __init__(self, code: str) -> None:
        self.code = code


class _OutputInProgress(Exception):
    """Another caller owns the still-live claim for this root invocation."""


def _failure(code: str) -> OutputResult:
    return OutputResult(OutputStatus.FAILED, error_code=code)


def _close_awaitable(work: object) -> None:
    close = getattr(work, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


async def _drain_cleanup(work) -> object | None:
    """Keep an exact compensation running through repeated caller cancellation."""
    try:
        task = asyncio.create_task(work)
    except BaseException:
        _close_awaitable(work)
        return None
    while True:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.done():
                try:
                    return task.result()
                except BaseException:
                    return None
        except Exception:
            return None


def _stable_error_code(value: str) -> str:
    if (
        isinstance(value, str)
        and 1 <= len(value) <= 120
        and all(character.isalnum() or character in "_-" for character in value)
    ):
        return value
    return "dispatch_failed"


def _fingerprint(value: object) -> str:
    encoded = json.dumps(
        _canonical(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _canonical(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("output payload contains a non-finite number")
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("output payload contains a non-finite decimal")
        return {"decimal": str(value)}
    if isinstance(value, (datetime, date)):
        return {"date": value.isoformat()}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, bytes):
        return {"bytes_sha256": hashlib.sha256(value).hexdigest()}
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise TypeError("output mapping keys must be text")
        return {key: _canonical(value[key]) for key in sorted(value)}
    if isinstance(value, (tuple, list)):
        return [_canonical(item) for item in value]
    if is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _canonical(getattr(value, field.name))
            for field in fields(value)
        }
    raise TypeError("output payload contains an unsupported value")


def _same_delivery_payload(saved: DeliveryEvent, expected: DeliveryEvent) -> bool:
    """Compare immutable event identity/content while allowing D state progress."""

    if not isinstance(saved, DeliveryEvent) or not isinstance(expected, DeliveryEvent):
        return False
    normalized = replace(
        saved,
        state=expected.state,
        attempt=expected.attempt,
        retry_at=expected.retry_at,
    )
    return normalized == expected


async def _require_public_fact_resources(
    facts: FactDocument, probe: ResourceVisibilityProbe
) -> None:
    """Reject resource references registered at any non-public scope.

    The bounded walk includes mapping keys, values, nested collections, and
    source strings. The probe must detect containment across all non-public
    registered IDs and scopes.
    """

    validate_contract(facts)
    from ..core.public_result import public_fact_strings

    try:
        for value in public_fact_strings(facts):
            try:
                is_private = await probe.contains_non_public_resource_reference(value)
            except Exception:
                raise _OutputFailure("tool_resource_visibility_unavailable") from None
            if not isinstance(is_private, bool):
                raise _OutputFailure("tool_resource_visibility_unavailable")
            if is_private:
                raise _OutputFailure("tool_result_not_public")
    except ValueError:
        raise _OutputFailure("tool_facts_exceed_limits") from None


_ERROR_MESSAGES = {
    ErrorCode.PARAMETER_ERROR: "参数无效，请查看命令帮助。",
    ErrorCode.UNBOUND: "尚未关联账号，请先私聊关联账号。",
    ErrorCode.AUTH_REQUIRED: "此来源需要授权。请联系管理员配置对应来源的凭据后重试；请勿在聊天中发送凭据。",
    ErrorCode.AUTH_EXPIRED: "此来源授权已失效。请联系管理员更新对应来源的凭据后重试；请勿在聊天中发送凭据。",
    ErrorCode.NOT_FOUND: "未找到请求的数据。",
    ErrorCode.NOT_PUBLIC: "数据不可公开访问。",
    ErrorCode.NO_RECORDS: "数据源暂无记录。",
    ErrorCode.UNPARSED: "数据不完整或无法解析。",
    ErrorCode.RATE_LIMITED: "请求过于频繁，请稍后重试。",
    ErrorCode.UPSTREAM_ERROR: "上游服务暂时不可用。",
    ErrorCode.MODULE_UNAVAILABLE: "模块或依赖服务暂时不可用。",
    ErrorCode.UNSUPPORTED: "当前入口不支持此操作。",
    ErrorCode.UNKNOWN: "请求未能完成。",
}


__all__ = [
    "LifecycleApprovedSendScheduler",
    "OutputResult",
    "OutputService",
    "OutputStatus",
    "ResourceVisibilityProbe",
]
