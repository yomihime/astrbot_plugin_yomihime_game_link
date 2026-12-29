"""The small public/read-only invocation gateway for Core-B02."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from time import monotonic
from types import MappingProxyType

from ..infrastructure.sync_diagnostics import SyncDiagnostics
from ..infrastructure.sync_diagnostics import emit as diagnostic
from ..yomihime_game_link_sdk.contexts import InvocationOrigin, InvocationView
from ..yomihime_game_link_sdk.declarations import (
    CommandDescriptor,
    ModuleManifest,
    PrivacyFloor,
    ToolDescriptor,
)
from ..yomihime_game_link_sdk.display import (
    CommandsBlock,
    DisplayDocument,
    FieldsBlock,
    GridItem,
    ImageBlock,
    ItemGridBlock,
    Link,
    LinksBlock,
    MetricsBlock,
    MoneyValue,
    NumberValue,
    Privacy,
    SeriesBlock,
    TableBlock,
    TextBlock,
    TimeValue,
    UnknownBlock,
)
from ..yomihime_game_link_sdk.errors import (
    AccessDenied,
    OperationTimeout,
    ParameterError,
    ServiceUnavailable,
    SourceHttpError,
)
from ..yomihime_game_link_sdk.results import (
    CapabilityResult,
    ErrorCode,
    ErrorDetail,
    FactDocument,
    ResultStatus,
)
from .admission import AdmissionError
from .context_issuer import ContextIssuer, InvalidInvocation
from .contracts.validation import validate_parameters
from .contracts.validation_boundary import validate_contract
from .handler_dispatch import HandlerDispatch
from .invocation_budget import InvocationBudgetPolicy
from .lifecycle import LifecycleController, LifecycleError
from .policy import origin_allowed, tool_allowed
from .ports import AdmissionLease, AdmissionPort
from .registry import RegisteredModule, Registry
from .task_scope import (
    ScopeCancelled,
    ScopeDeadlineExceeded,
    ScopeStaleError,
    observe_tasks,
)

_MESSAGES = {
    ErrorCode.PARAMETER_ERROR: "invalid parameters",
    ErrorCode.NOT_FOUND: "invocation target is not registered",
    ErrorCode.UNSUPPORTED: "invocation is unsupported",
    ErrorCode.MODULE_UNAVAILABLE: "module is unavailable",
    ErrorCode.UNKNOWN: "invocation failed",
    ErrorCode.RATE_LIMITED: "public web busy",
}


def _error(code: ErrorCode, *, privacy: Privacy = Privacy.PUBLIC) -> CapabilityResult:
    """Construct an error without copying input or exception text into output."""

    validate_contract(code)
    validate_contract(privacy)
    return validate_contract(
        CapabilityResult(
            result_id="gateway-error",
            status=ResultStatus.ERROR,
            privacy=privacy,
            error=validate_contract(ErrorDetail(code, _MESSAGES[code])),
        )
    )


def _publication_failure_code(error: Exception) -> str | None:
    if isinstance(error, SourceHttpError) and error.code == "cancelled":
        return "cancelled"
    if isinstance(error, (ScopeDeadlineExceeded, OperationTimeout)) or (
        isinstance(error, InvalidInvocation) and error.code == "invocation_expired"
    ):
        return "core_deadline"
    if isinstance(
        error,
        (
            ScopeCancelled,
            ScopeStaleError,
            LifecycleError,
            AccessDenied,
            AdmissionError,
        ),
    ):
        return "stale"
    return None


class _MessageSourceRejected(Exception):
    """Distinguish a typed message guard rejection from a handler failure."""


class _PublicWebFlight:
    """Own supported task descendants until their actual completion.

    Sealing revokes authority immediately. A cancelled await does not prove
    external IO or a cancellation-suppressing coroutine has finished.
    """

    def __init__(self, gateway: "Gateway", view: InvocationView, bearer_key: str):
        validate_contract(view)
        self.gateway, self.view, self.bearer_key = gateway, view, bearer_key
        self.root: asyncio.Task | None = None
        self.tasks: set[asyncio.Task] = set()
        self.sealed = False
        self.work_finished = False
        self.timer: asyncio.TimerHandle | None = None

    def check(self) -> None:
        if self.sealed or self.work_finished or self.gateway._web_closed:
            raise ScopeCancelled("public web request is sealed")
        try:
            self.gateway._issuer.require(self.view)
        except Exception:
            self.seal()
            raise ScopeCancelled("public web authority is no longer current") from None

    def register(self, task: asyncio.Task) -> None:
        self.tasks.add(task)  # Keep the exact task even if the seal check fails.
        task.add_done_callback(self._done)
        try:
            self.check()
        except BaseException:
            task.cancel()
            raise

    def seal(self, diagnostic_reason=None) -> None:
        if diagnostic_reason is not None:
            diagnostic("core_failure", code=diagnostic_reason)
        if not self.sealed:
            self.sealed = True
            try:
                self.gateway._issuer.release(self.view)
            except InvalidInvocation:
                pass
        for task in tuple(self.tasks):
            if not task.done():
                task.cancel()
        self._release_if_done()

    def _done(self, task: asyncio.Task) -> None:
        # Retrieve exceptions without retaining traceback/result diagnostics.
        failed = task.cancelled() or task.exception() is not None
        if task is self.root:
            if failed:
                self.seal()
            else:
                # Stop supported descendants/spawns, but retain unpublished
                # proof and flight so close and the publisher can still fence it.
                self.work_finished = True
                for child in tuple(self.tasks):
                    if not child.done():
                        child.cancel()
        self._release_if_done()

    def _release_if_done(self) -> None:
        if (
            self.sealed
            and self.root is not None
            and self.root.done()
            and all(task.done() for task in self.tasks)
        ):
            if self.timer is not None:
                self.timer.cancel()
            self.gateway._web_flights.pop(self.view.invocation_id, None)
            self.tasks.clear()


class Gateway:
    """Validate and execute exact command/Tool entries through Core admission."""

    def __init__(
        self,
        registry: Registry,
        issuer: ContextIssuer,
        *,
        admission: AdmissionPort | None = None,
        lifecycle: LifecycleController | None = None,
        private_authorizer: Callable[[InvocationView], Awaitable[object]] | None = None,
        owner_authority: object | None = None,
        public_fact_guard: Callable[[FactDocument], Awaitable[None]] | None = None,
        handler_timeout: float = 30.0,
        budget_policy: InvocationBudgetPolicy | None = None,
        clock: Callable[[], float] = monotonic,
        diagnostics: SyncDiagnostics | None = None,
        dispatch: HandlerDispatch | None = None,
    ) -> None:
        validate_contract(private_authorizer)
        validate_contract(public_fact_guard)
        if not isinstance(registry, Registry):
            raise TypeError("registry must be a Registry")
        if not isinstance(issuer, ContextIssuer):
            raise TypeError("issuer must be a ContextIssuer")
        if (admission is None) != (lifecycle is None):
            raise TypeError("Gateway requires both Admission and Lifecycle")
        if admission is not None and (
            not callable(getattr(admission, "admit", None))
            or not callable(getattr(admission, "check", None))
        ):
            raise TypeError("admission must implement AdmissionPort")
        if lifecycle is not None and (
            not isinstance(lifecycle, LifecycleController)
            or lifecycle.issuer is not issuer
            or lifecycle.admission is not admission
        ):
            raise TypeError("Gateway must use the shared CoreRuntime authorities")
        if private_authorizer is not None and not callable(private_authorizer):
            raise TypeError("private_authorizer must be callable")
        self._public_fact_guard = public_fact_guard
        self._sync_diagnostics = diagnostics
        if owner_authority is not None and any(
            not callable(getattr(owner_authority, name, None))
            for name in ("capture", "require_current")
        ):
            raise TypeError("owner authority must support proof capture and checks")
        if (
            isinstance(handler_timeout, bool)
            or not isinstance(handler_timeout, (int, float))
            or handler_timeout <= 0
        ):
            raise ValueError("handler_timeout must be positive")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self._dispatch = dispatch or HandlerDispatch()
        self._registry = registry
        self._issuer = issuer
        self._admission = admission
        self._lifecycle = lifecycle
        self._private_authorizer = private_authorizer
        self._owner_authority = owner_authority
        self._handler_timeout = float(handler_timeout)
        if (
            budget_policy is not None
            and type(budget_policy) is not InvocationBudgetPolicy
        ):
            raise TypeError("budget_policy must be a Core invocation policy")
        self._budget_policy = budget_policy or InvocationBudgetPolicy()
        self._clock = clock
        self._web_generation = 1
        self._web_closed = False
        self._web_flights: dict[str, _PublicWebFlight] = {}

    @property
    def public_web_pending(self) -> bool:
        return bool(self._web_flights)

    def fence_public_web(self) -> None:
        """Synchronously revoke/seal all web authority before close suspends."""
        if not self._web_closed:
            self._web_closed = True
            self._web_generation += 1
        for flight in tuple(self._web_flights.values()):
            flight.seal()

    async def drain_public_web(self, timeout: float) -> bool:
        pending = {
            task
            for flight in self._web_flights.values()
            for task in flight.tasks
            if not task.done()
        }
        if pending:
            _, pending = await asyncio.wait(pending, timeout=max(0.0, timeout))
        for flight in tuple(self._web_flights.values()):
            flight._release_if_done()
        return not pending and not self._web_flights

    async def invoke_public_web(
        self,
        proof: object,
        module_id: str,
        capability_id: str,
        parameters: object,
        *,
        _consume=None,
    ) -> CapabilityResult:
        """Consume trusted Host proof and return data without any chat output."""
        if self._web_closed or self._lifecycle is None or self._admission is None:
            return _error(ErrorCode.MODULE_UNAVAILABLE)
        view = None
        try:
            snapshot = self._registry.snapshot()
            module = snapshot.module(module_id)
            capability = next(
                (
                    item
                    for item in module.manifest.capabilities
                    if item.capability_id == capability_id
                ),
                None,
            )
            if not self._issuer.allows_public_web(module_id, capability):
                return _error(ErrorCode.UNSUPPORTED)
            view = self._issuer.issue_public_web(
                proof,
                module_id=module_id,
                capability_id=capability_id,
                module_epoch=module.epoch,
                registry_revision=snapshot.revision,
                generation=self._web_generation,
                deadline=self._budget_policy.deadline(
                    InvocationOrigin.WEB_PUBLIC,
                    self._clock(),
                    self._handler_timeout,
                    module_id=module_id,
                    capability_id=capability_id,
                ),
            )
            binding = self._issuer.public_web_binding(view)
        except Exception:
            if view is not None:
                self._issuer.release(view)
            return _error(ErrorCode.MODULE_UNAVAILABLE)
        if (
            len(self._web_flights) >= 4
            or sum(
                flight.bearer_key == binding.bearer_key
                for flight in self._web_flights.values()
            )
            >= 2
        ):
            self._issuer.release(view)
            return _error(ErrorCode.RATE_LIMITED)
        flight = _PublicWebFlight(self, view, binding.bearer_key)
        self._web_flights[view.invocation_id] = flight
        diagnostic_token = None
        if self._sync_diagnostics is not None:
            diagnostic_token = self._sync_diagnostics.activate(
                view.invocation_id,
                view.origin.value,
                module_id=view.module_id,
                capability_id=view.capability_id,
            )
            diagnostic(
                "core_start",
                budget_ms=max(0, int((view.deadline - self._clock()) * 1000)),
            )
        invocation_completed = False

        def publication_failure(error):
            code = _publication_failure_code(error)
            if code is not None:
                diagnostic("core_failure", code=code)
            return _error(ErrorCode.MODULE_UNAVAILABLE)

        async def execute() -> CapabilityResult:
            with observe_tasks(flight):
                flight.check()
                value = await self._invoke_web_view(view, parameters)
                if _consume is not None and value.status in (
                    ResultStatus.SUCCESS,
                    ResultStatus.PARTIAL_SUCCESS,
                ):

                    async def current():
                        flight.check()
                        self._require_web_publication(
                            flight, binding.generation, active=True
                        )

                    await current()
                    diagnostic("output_start")
                    await _consume(view, value, current)
                    diagnostic("output_return")
                    await current()
                return value

        work = execute()
        result = _error(ErrorCode.MODULE_UNAVAILABLE)
        try:
            task = asyncio.create_task(work, name="gateway:public_web")
            flight.root = task
            flight.register(task)
            flight.timer = asyncio.get_running_loop().call_later(
                max(0.0, view.deadline - self._clock()), flight.seal, "core_deadline"
            )
            done, _ = await asyncio.wait(
                {task}, timeout=max(0.0, view.deadline - self._clock())
            )
            if done and not task.cancelled():
                result = task.result()
                invocation_completed = True
                if result.status in (
                    ResultStatus.SUCCESS,
                    ResultStatus.PARTIAL_SUCCESS,
                    ResultStatus.NEEDS_SELECTION,
                ):
                    self._require_web_publication(
                        flight, binding.generation, active=True
                    )
            elif done:
                diagnostic("core_failure", code="cancelled")
        except asyncio.CancelledError:
            diagnostic("core_final", code="cancelled")
            flight.seal()
            if self._sync_diagnostics is not None:
                self._sync_diagnostics.reset(diagnostic_token)
            raise
        except Exception as error:
            result = publication_failure(error)
        finally:
            flight.seal()
            if flight.root is None:
                work.close()
                self._web_flights.pop(view.invocation_id, None)
        if result.status in (
            ResultStatus.SUCCESS,
            ResultStatus.PARTIAL_SUCCESS,
            ResultStatus.NEEDS_SELECTION,
        ):
            try:
                # Synchronous cleanup hooks can consume the remaining deadline
                # or close the gateway. Recheck after intentional proof release.
                self._require_web_publication(flight, binding.generation, active=False)
            except Exception as error:
                invocation_completed = False
                result = publication_failure(error)
        diagnostic(
            "core_final",
            code="completed" if invocation_completed else "error",
            capability_status=result.status.value,
            failure_code=result.error.code.value if result.error is not None else None,
        )
        if self._sync_diagnostics is not None:
            self._sync_diagnostics.reset(diagnostic_token)
        return result

    def _require_web_publication(
        self, flight: _PublicWebFlight, generation: int, *, active: bool
    ) -> None:
        view = flight.view
        if self._web_closed or self._web_generation != generation:
            raise ScopeCancelled("public web gateway is closed")
        if active:
            if flight.sealed:
                raise ScopeCancelled("public web request is sealed")
            self._require_current(view, self._issuer.lease_for(view))
        module = self._registry.snapshot().modules.get(view.module_id)
        if module is None:
            raise ScopeStaleError("public web target is no longer current")
        descriptor = next(
            (
                item
                for item in module.manifest.capabilities
                if item.capability_id == view.capability_id
            ),
            None,
        )
        if (
            descriptor is None
            or not self._current_view(None, module, view)
            or not self._issuer.allows_public_web(view.module_id, descriptor)
        ):
            raise ScopeStaleError("public web target is no longer current")
        self._lifecycle.guard(view.module_id, epoch=view.module_epoch)
        if view.deadline is None or self._clock() >= view.deadline:
            raise ScopeDeadlineExceeded("public web publication deadline has expired")

    async def _invoke_web_view(
        self, view: InvocationView, parameters: object
    ) -> CapabilityResult:
        try:
            validate_contract(view)
            self._issuer.require(view)
            module = self._registry.snapshot().module(view.module_id)
            capability = next(
                item
                for item in module.manifest.capabilities
                if item.capability_id == view.capability_id
            )
            if not self._current_view(
                None, module, view
            ) or not self._issuer.allows_public_web(view.module_id, capability):
                return _error(ErrorCode.UNSUPPORTED)
            try:
                validated = validate_parameters(capability, parameters)
            except Exception:
                return _error(ErrorCode.PARAMETER_ERROR)
            lease = self._admission.admit(view, view.capability_id)
            self._require_current(view, lease)
            scope = self._lifecycle.scope(view.module_id)

            async def invoke_current():
                self._require_current(view, lease)
                diagnostic("handler_start")
                return await module.handlers.capabilities[view.capability_id].invoke(
                    view, validated
                )

            result = await scope.run(
                self._dispatch.run(
                    invoke_current,
                    background=False,
                    deadline=view.deadline,
                    clock=self._clock,
                ),
                name=f"gateway:web:{view.capability_id}",
                deadline_monotonic=view.deadline,
            )
            diagnostic("handler_return")
            diagnostic("publication")
            self._require_current(view, lease)
            current = self._registry.snapshot().module(view.module_id)
            descriptor = next(
                item
                for item in current.manifest.capabilities
                if item.capability_id == view.capability_id
            )
            if not self._issuer.allows_public_web(view.module_id, descriptor):
                return _error(ErrorCode.UNSUPPORTED)
            checked = self._valid_public_result(result)
            if checked.model_facts is not None and self._public_fact_guard is not None:
                await self._public_fact_guard(checked.model_facts)
                self._require_current(view, lease)
            return checked
        except asyncio.CancelledError:
            diagnostic("core_failure", code="cancelled")
            raise
        except Exception as error:
            diagnostic("core_failure", code=_publication_failure_code(error) or "error")
            return _error(ErrorCode.MODULE_UNAVAILABLE)

    async def invoke_command(
        self, view: InvocationView, operation_path: str, parameters: object
    ) -> CapabilityResult:
        """Invoke a declared command using a trusted command-origin view."""

        validate_contract(view)
        return await self._invoke(
            view,
            operation_path,
            parameters,
            expected_origin=InvocationOrigin.COMMAND,
            tool=False,
        )

    async def invoke_tool(
        self,
        view: InvocationView,
        tool_name: str,
        parameters: object,
        *,
        tool_action: str | None = None,
        tool_parent_name: str | None = None,
    ) -> CapabilityResult:
        """Invoke a declared natural-language Tool."""

        validate_contract(view)
        return await self._invoke(
            view,
            tool_name,
            parameters,
            expected_origin=InvocationOrigin.LLM_TOOL,
            tool=True,
            tool_action=tool_action,
            tool_parent_name=tool_parent_name,
        )

    async def _invoke(
        self,
        view: InvocationView,
        target: str,
        parameters: object,
        *,
        expected_origin: InvocationOrigin,
        tool: bool,
        tool_action: str | None = None,
        tool_parent_name: str | None = None,
    ) -> CapabilityResult:
        # ContextIssuer is the authority boundary.  It intentionally receives
        # the original object, rather than a reconstructed DTO.
        try:
            validate_contract(view)
            validate_contract(expected_origin)
            trusted = self._issuer.require(view)
        except Exception:
            return _error(ErrorCode.MODULE_UNAVAILABLE)

        if (
            trusted.parent_id is not None
            or trusted.capability_id is None
            or not origin_allowed(trusted.origin, expected_origin)
        ):
            return _error(ErrorCode.UNSUPPORTED)

        admission = self._admission
        lifecycle = self._lifecycle
        if admission is None or lifecycle is None:
            # There is no public invocation path that bypasses the shared
            # Lifecycle/Admission pair, even for the legacy constructor.
            return _error(ErrorCode.MODULE_UNAVAILABLE)

        try:
            snapshot = self._registry.snapshot()
            module = snapshot.module(trusted.module_id)
        except Exception:
            return _error(ErrorCode.MODULE_UNAVAILABLE)
        if not self._current_view(snapshot, module, trusted):
            return _error(ErrorCode.MODULE_UNAVAILABLE)

        try:
            descriptor = self._find_descriptor(module.manifest, target, tool=tool)
        except (TypeError, ValueError, AttributeError):
            # Invalid declarations are rejected before handler admission.
            # Command errors remain private when the target may be owner-only.
            return _error(
                ErrorCode.UNSUPPORTED,
                privacy=Privacy.PUBLIC if tool else Privacy.PRIVATE,
            )
        if descriptor is None:
            return _error(ErrorCode.NOT_FOUND)

        if tool:
            if module.manifest.model_tool_name is None:
                if tool_action is not None or tool_parent_name not in (
                    None,
                    descriptor.name,
                ):
                    return _error(ErrorCode.UNSUPPORTED)
            elif (
                descriptor.action != tool_action
                or module.manifest.model_tool_name != tool_parent_name
            ):
                return _error(ErrorCode.UNSUPPORTED)

        capability_id = descriptor.capability_id
        if trusted.capability_id != capability_id:
            return _error(ErrorCode.UNSUPPORTED)
        capability = next(
            (
                item
                for item in module.manifest.capabilities
                if item.capability_id == capability_id
            ),
            None,
        )
        if capability is None:
            return _error(ErrorCode.NOT_FOUND)
        if tool and not tool_allowed(capability):
            return _error(ErrorCode.UNSUPPORTED)

        owner = capability.privacy_floor is PrivacyFloor.OWNER
        private = capability.privacy_floor in (
            PrivacyFloor.PRIVATE,
            PrivacyFloor.OWNER,
        )

        def denied(code: ErrorCode) -> CapabilityResult:
            # PRIVATE commands need a Grant before producing private data, but
            # their fixed authorization failure is safe to report publicly.
            # OWNER errors remain private so a failed identity/route proof can
            # never become a group-visible result.
            validate_contract(code)
            return _error(code, privacy=Privacy.PRIVATE if owner else Privacy.PUBLIC)

        try:
            if (
                isinstance(descriptor, CommandDescriptor)
                and descriptor.parameter_mode == "raw_tail"
            ):
                if set(parameters) != {descriptor.raw_tail_parameter}:
                    raise ValueError("raw_tail parameters do not match the declaration")
                mapped = dict(parameters)
            else:
                mapped = self._map_parameters(descriptor.parameter_mapping, parameters)
            validated = validate_parameters(capability, mapped)
        except Exception:
            return denied(ErrorCode.PARAMETER_ERROR)

        try:
            handler = module.handlers.capabilities[capability_id]
        except (KeyError, TypeError):
            return denied(ErrorCode.UNKNOWN)

        try:
            existing_lease = self._issuer.lease_for(trusted)
            if existing_lease is None:
                lease = admission.admit(trusted, capability_id)
            elif (
                isinstance(existing_lease, AdmissionLease)
                and existing_lease.invocation_id == trusted.invocation_id
                and existing_lease.module_id == trusted.module_id
                and existing_lease.module_epoch == trusted.module_epoch
                and existing_lease.capability_id == capability_id
            ):
                admission.check(existing_lease)
                lease = existing_lease
            else:
                raise ValueError("invocation has an unrelated lease")
        except Exception:
            return denied(ErrorCode.MODULE_UNAVAILABLE)

        if owner:
            if (
                expected_origin is not InvocationOrigin.COMMAND
                or self._owner_authority is None
                or trusted.grant_id is not None
                or trusted.grant_revision is not None
            ):
                return denied(ErrorCode.MODULE_UNAVAILABLE)
            try:
                await self._owner_authority.capture(trusted, lease)
                self._require_current(trusted, lease)
            except asyncio.CancelledError:
                raise
            except Exception:
                return denied(ErrorCode.MODULE_UNAVAILABLE)
        elif capability.privacy_floor is PrivacyFloor.PRIVATE:
            if (
                expected_origin is not InvocationOrigin.COMMAND
                or self._private_authorizer is None
            ):
                return denied(ErrorCode.MODULE_UNAVAILABLE)
            try:
                grant = await self._private_authorizer(trusted)
                self._require_private_grant(grant, trusted)
                self._require_current(trusted, lease)
            except asyncio.CancelledError:
                raise
            except Exception:
                return denied(ErrorCode.MODULE_UNAVAILABLE)

        if tool:
            try:
                await self._issuer._check_message_source(trusted)
            except asyncio.CancelledError:
                raise
            except (
                OperationTimeout,
                ServiceUnavailable,
                AccessDenied,
                InvalidInvocation,
            ):
                return denied(ErrorCode.MODULE_UNAVAILABLE)
            except Exception:
                return denied(ErrorCode.UNKNOWN)

        diagnostic_token = None
        if self._sync_diagnostics is not None:
            diagnostic_token = self._sync_diagnostics.activate(
                trusted.invocation_id,
                trusted.origin.value,
                public=not private and trusted.grant_id is None,
                module_id=trusted.module_id,
                capability_id=capability_id,
            )

        def finish(outcome, code="completed"):
            diagnostic(
                "core_final",
                code=code,
                capability_status=outcome.status.value,
                failure_code=outcome.error.code.value
                if outcome.error is not None
                else None,
            )
            if self._sync_diagnostics is not None:
                self._sync_diagnostics.reset(diagnostic_token)
            return outcome

        try:
            deadline = self._budget_policy.deadline(
                trusted.origin,
                self._clock(),
                self._handler_timeout,
                trusted.deadline,
                module_id=trusted.module_id,
                capability_id=capability_id,
            )
            diagnostic(
                "core_start", budget_ms=max(0, int((deadline - self._clock()) * 1000))
            )
            scope = lifecycle.scope(trusted.module_id)

            async def recheck_queued_authority():
                try:
                    if owner:
                        await self._owner_authority.require_current(trusted)
                    elif capability.privacy_floor is PrivacyFloor.PRIVATE:
                        grant = await self._private_authorizer(trusted)
                        self._require_private_grant(grant, trusted)
                    if tool:
                        await self._issuer._check_message_source(trusted)
                except Exception as error:
                    raise _MessageSourceRejected() from error

            async def invoke_current():
                # TaskScope schedules this coroutine. Check in the actual task
                # entry after all admission/authorization awaits, not before
                # create_task where another source change could interleave.
                self._require_current(trusted, lease)
                if tool:
                    rejected = False
                    try:
                        self._issuer._require_message_current(trusted)
                    except (
                        OperationTimeout,
                        ServiceUnavailable,
                        AccessDenied,
                        InvalidInvocation,
                    ):
                        rejected = True
                    if rejected:
                        raise _MessageSourceRejected()
                diagnostic("handler_start")
                result = await handler.invoke(trusted, validated)
                diagnostic("handler_return")
                return result

            result = await scope.run(
                self._dispatch.run(
                    invoke_current,
                    background=False,
                    deadline=deadline,
                    clock=self._clock,
                    after_wait=recheck_queued_authority,
                ),
                name=f"gateway:{capability_id}",
                deadline_monotonic=deadline,
            )
        except asyncio.CancelledError:
            diagnostic("core_final", code="cancelled")
            if self._sync_diagnostics is not None:
                self._sync_diagnostics.reset(diagnostic_token)
            raise
        except Exception as error:
            code = (
                "stale"
                if isinstance(error, _MessageSourceRejected)
                else _publication_failure_code(error)
            )
            diagnostic("core_failure", code=code or "error")
            # A denied business operation intentionally shares the opaque
            # handler failure response. Trace classification is independent.
            unavailable = (
                isinstance(
                    error,
                    (
                        _MessageSourceRejected,
                        ScopeCancelled,
                        ScopeDeadlineExceeded,
                        ScopeStaleError,
                        LifecycleError,
                        AdmissionError,
                        InvalidInvocation,
                        OperationTimeout,
                    ),
                )
                or isinstance(error, AccessDenied)
                and error.code
                in {
                    "invalid_invocation",
                    "grant_expired",
                    "grant_revoked",
                    "source_revoked",
                    "origin_denied",
                }
                or isinstance(error, SourceHttpError)
                and error.code == "cancelled"
            )
            return finish(
                denied(
                    ErrorCode.MODULE_UNAVAILABLE if unavailable else ErrorCode.UNKNOWN
                ),
                "error",
            )

        diagnostic("publication")
        # Re-check both authority and static state after an await.  This closes
        # the release/disable race for handlers that complete late.
        try:
            self._require_current(trusted, lease)
            if tool:
                self._issuer._require_message_current(trusted)
            if owner:
                if self._owner_authority is None:
                    raise ValueError("owner proof authority is unavailable")
                await self._owner_authority.require_current(trusted)
                self._require_current(trusted, lease)
            elif capability.privacy_floor is PrivacyFloor.PRIVATE:
                grant = await self._private_authorizer(trusted)
                self._require_private_grant(grant, trusted)
                self._require_current(trusted, lease)
        except Exception as error:
            diagnostic("core_failure", code=_publication_failure_code(error) or "error")
            return finish(denied(ErrorCode.MODULE_UNAVAILABLE), "error")

        try:
            diagnostic("validate")
            privacy = Privacy.PRIVATE if private else Privacy.PUBLIC
            return finish(
                self._valid_result(
                    result,
                    expected_privacy=privacy,
                    root_command=trusted.origin is InvocationOrigin.COMMAND
                    and trusted.parent_id is None,
                )
            )
        except Exception:
            diagnostic("core_failure", code="validation_error")
            return finish(denied(ErrorCode.UNKNOWN), "error")

    def _require_current(self, view: InvocationView, lease: object) -> None:
        validate_contract(view)
        assert self._admission is not None and self._lifecycle is not None
        self._issuer.require(view)
        self._admission.check(lease)  # type: ignore[arg-type]
        self._lifecycle.guard(view.module_id, epoch=view.module_epoch, invocation=view)

    @staticmethod
    def _require_private_grant(grant: object, view: InvocationView) -> None:
        validate_contract(view)
        from .contracts.services import Grant, GrantStatus

        if (
            not isinstance(grant, Grant)
            or grant.status is not GrantStatus.ACTIVE
            or grant.grant_id != view.grant_id
            or grant.revision != view.grant_revision
            or grant.module_id != view.module_id
            or view.actor_id is None
            or grant.expires_at is not None
            and grant.expires_at <= datetime.now(UTC)
        ):
            raise ValueError("private authorization is not current")

    @staticmethod
    def _find_descriptor(
        manifest: ModuleManifest, target: object, *, tool: bool
    ) -> CommandDescriptor | ToolDescriptor | None:
        validate_contract(manifest)
        if not isinstance(target, str):
            return None
        descriptors = manifest.tools if tool else manifest.commands
        key = "name" if tool else "operation_path"
        return next(
            (item for item in descriptors if getattr(item, key) == target), None
        )

    @staticmethod
    def _map_parameters(
        mapping: Mapping[str, str], parameters: object
    ) -> Mapping[str, object]:
        if not isinstance(parameters, Mapping) or any(
            not isinstance(key, str) for key in parameters
        ):
            raise ParameterError("parameters must be an object")
        if set(parameters) - set(mapping):
            raise ParameterError("parameters contain unexpected fields")
        return {mapping[name]: parameters[name] for name in parameters}

    @staticmethod
    def _valid_public_result(result: object) -> CapabilityResult:
        from .public_result import public_fact_strings

        checked = Gateway._valid_result(result, expected_privacy=Privacy.PUBLIC)
        if checked.document is not None and len(checked.document.ordered_blocks) > 32:
            raise ValueError("public_document_exceed_limits")
        if checked.model_facts is not None:
            tuple(public_fact_strings(checked.model_facts))
        return checked

    @staticmethod
    def _valid_result(
        result: object, *, expected_privacy: Privacy, root_command: bool = False
    ) -> CapabilityResult:
        """Rebuild and re-run result invariants at the handler boundary."""

        validate_contract(expected_privacy)
        validate_contract(result)
        if type(result) is not CapabilityResult:
            raise TypeError("expected capability result")
        if not isinstance(result.status, ResultStatus):
            raise TypeError("malformed result status")
        if result.status is ResultStatus.HANDLED_NO_OUTPUT and not root_command:
            raise ValueError("handled_no_output requires a root command")
        if result.command_reply is not None and not root_command:
            raise ValueError("command replies require a root command")
        if not isinstance(result.privacy, Privacy):
            raise TypeError("malformed result privacy")
        if result.privacy is not expected_privacy:
            raise ValueError("handler result privacy exceeds its declaration")
        if not isinstance(result.provenance, tuple):
            raise TypeError("result provenance must be a tuple")
        if not isinstance(result.timestamps, tuple):
            raise TypeError("result timestamps must be a tuple")
        if not isinstance(result.warnings, tuple):
            raise TypeError("result warnings must be a tuple")

        # Core receiving validation checks the status and privacy matrix on
        # this deeply rebuilt result, including objects mutated after creation.
        checked_result = validate_contract(
            CapabilityResult(
                result_id=result.result_id,
                status=result.status,
                document=Gateway._rebuild_document(result.document),
                model_facts=Gateway._rebuild_facts(result.model_facts),
                provenance=result.provenance,
                timestamps=tuple(
                    Gateway._rebuild_time(item) for item in result.timestamps
                ),
                privacy=result.privacy,
                warnings=result.warnings,
                error=Gateway._rebuild_error(result.error),
                schema_version=result.schema_version,
                analysis_request=Gateway._rebuild_analysis(result.analysis_request),
                command_reply=Gateway._rebuild_command_reply(result.command_reply),
            )
        )
        document = checked_result.document
        if document is not None and document.privacy is not expected_privacy:
            raise ValueError("document privacy exceeds its declaration")
        return checked_result

    @staticmethod
    def _rebuild_command_reply(reply):
        from ..yomihime_game_link_sdk.results import CommandReply, ReplyPart

        if reply is None:
            return None
        if type(reply) is not CommandReply:
            raise TypeError("command reply must be the canonical SDK type")
        validate_contract(reply)

        def snapshot(part):
            data = part.data
            if part.kind == "forward":
                data = tuple(ReplyPart(child.kind, child.data) for child in data)
            return ReplyPart(part.kind, data, part.name)

        return validate_contract(
            CommandReply(
                tuple(tuple(snapshot(part) for part in frame) for frame in reply.frames)
            )
        )

    @staticmethod
    def _rebuild_analysis(request):
        from ..yomihime_game_link_sdk.results import AnalysisRequest

        if request is None:
            return None
        if type(request) is not AnalysisRequest:
            raise TypeError("analysis request must be the canonical SDK type")
        return validate_contract(
            AnalysisRequest(
                template_id=request.template_id,
                template_version=request.template_version,
                instructions=request.instructions,
                focus_key=request.focus_key,
                timeout_seconds=request.timeout_seconds,
                max_output_chars=request.max_output_chars,
            )
        )

    @staticmethod
    def _rebuild_value(value: object, depth: int = 0) -> object:
        """Rebuild every typed display value instead of trusting its fields."""

        if depth > 64:
            raise ValueError("nested display value is too deep")
        if isinstance(value, NumberValue):
            return validate_contract(
                NumberValue(value.value, value.unit, value.precision)
            )
        if isinstance(value, MoneyValue):
            return validate_contract(
                MoneyValue(value.value, value.currency, value.precision)
            )
        if isinstance(value, TimeValue):
            return Gateway._rebuild_time(value)
        if value is None or isinstance(value, (str, int, bool)):
            return value
        if isinstance(value, Decimal):
            if not value.is_finite():
                raise ValueError("display number is not finite")
            return value
        if isinstance(value, Mapping):
            if not isinstance(value, MappingProxyType):
                raise TypeError("display mappings must be immutable")
            rebuilt_mapping = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise TypeError("display mapping keys must be text")
                rebuilt_mapping[key] = Gateway._rebuild_value(item, depth + 1)
            return rebuilt_mapping
        if isinstance(value, tuple):
            return tuple(Gateway._rebuild_value(item, depth + 1) for item in value)
        raise TypeError("unsupported display value")

    @staticmethod
    def _rebuild_mapping(value: object) -> Mapping[str, object]:
        if not isinstance(value, MappingProxyType):
            raise TypeError("expected mapping")
        if not all(isinstance(key, str) for key in value):
            raise TypeError("mapping keys must be text")
        return {key: Gateway._rebuild_value(item) for key, item in value.items()}

    @staticmethod
    def _rebuild_time(value: object) -> TimeValue:
        if not isinstance(value, TimeValue):
            raise TypeError("expected time value")
        return validate_contract(TimeValue(value.value, value.timezone_name))

    @staticmethod
    def _rebuild_number(value: object) -> NumberValue | MoneyValue:
        rebuilt = Gateway._rebuild_value(value)
        if not isinstance(rebuilt, (NumberValue, MoneyValue)):
            raise TypeError("expected metric value")
        return rebuilt

    @staticmethod
    def _rebuild_link(value: object) -> Link:
        if not isinstance(value, Link):
            raise TypeError("expected link")
        return validate_contract(Link(value.label, value.url))

    @staticmethod
    def _rebuild_grid_item(value: object) -> GridItem:
        if not isinstance(value, GridItem):
            raise TypeError("expected grid item")
        if not isinstance(value.visibility, Privacy):
            raise TypeError("grid visibility must be Privacy")
        return validate_contract(
            GridItem(
                value.label,
                Gateway._rebuild_value(value.value),
                value.asset_id,
                value.visibility,
            )
        )

    @staticmethod
    def _rebuild_block(value: object) -> object:
        if isinstance(value, TextBlock):
            rebuilt = validate_contract(
                TextBlock(value.text, value.fallback_text, value.required)
            )
        elif isinstance(value, FieldsBlock):
            rebuilt = validate_contract(
                FieldsBlock(
                    Gateway._rebuild_mapping(value.fields),
                    value.fallback_text,
                    value.required,
                )
            )
        elif isinstance(value, MetricsBlock):
            metrics = Gateway._rebuild_mapping(value.metrics)
            rebuilt = validate_contract(
                MetricsBlock(
                    {
                        key: Gateway._rebuild_number(item)
                        for key, item in metrics.items()
                    },
                    value.fallback_text,
                    value.required,
                )
            )
        elif isinstance(value, TableBlock):
            if not isinstance(value.columns, tuple) or not isinstance(
                value.rows, tuple
            ):
                raise TypeError("table sequences must be tuples")
            if any(not isinstance(row, tuple) for row in value.rows):
                raise TypeError("table rows must be tuples")
            rows = tuple(
                tuple(Gateway._rebuild_value(item) for item in row)
                for row in value.rows
            )
            rebuilt = validate_contract(
                TableBlock(value.columns, rows, value.fallback_text, value.required)
            )
        elif isinstance(value, ItemGridBlock):
            if not isinstance(value.items, tuple):
                raise TypeError("grid items must be a tuple")
            rebuilt = validate_contract(
                ItemGridBlock(
                    tuple(Gateway._rebuild_grid_item(item) for item in value.items),
                    value.fallback_text,
                    value.required,
                )
            )
        elif isinstance(value, ImageBlock):
            if not isinstance(value.visibility, Privacy):
                raise TypeError("image visibility must be Privacy")
            rebuilt = validate_contract(
                ImageBlock(
                    value.asset_id,
                    value.alt_text,
                    value.visibility,
                    value.fallback_text,
                    value.required,
                )
            )
        elif isinstance(value, SeriesBlock):
            if not isinstance(value.points, tuple):
                raise TypeError("series points must be a tuple")
            if any(not isinstance(point, tuple) for point in value.points):
                raise TypeError("series points must be tuples")
            points = tuple(
                (Gateway._rebuild_time(point[0]), Gateway._rebuild_number(point[1]))
                for point in value.points
            )
            rebuilt = validate_contract(
                SeriesBlock(points, value.fallback_text, value.required)
            )
        elif isinstance(value, LinksBlock):
            if not isinstance(value.links, tuple):
                raise TypeError("links must be a tuple")
            rebuilt = validate_contract(
                LinksBlock(
                    tuple(Gateway._rebuild_link(link) for link in value.links),
                    value.fallback_text,
                    value.required,
                )
            )
        elif isinstance(value, CommandsBlock):
            if not isinstance(value.commands, tuple):
                raise TypeError("commands must be a tuple")
            rebuilt = validate_contract(
                CommandsBlock(value.commands, value.fallback_text, value.required)
            )
        elif isinstance(value, UnknownBlock):
            rebuilt = validate_contract(
                UnknownBlock(value.kind, value.required, value.fallback_text)
            )
        else:
            raise TypeError("unsupported display block")
        if rebuilt.kind != value.kind:
            raise ValueError("display block kind mismatch")
        return rebuilt

    @staticmethod
    def _rebuild_document(value: object) -> DisplayDocument | None:
        if value is None:
            return None
        if not isinstance(value, DisplayDocument):
            raise TypeError("expected display document")
        if not isinstance(value.ordered_blocks, tuple):
            raise TypeError("display blocks must be a tuple")
        if not isinstance(value.sources, tuple) or not isinstance(
            value.timestamps, tuple
        ):
            raise TypeError("display document sequences must be tuples")
        if not isinstance(value.privacy, Privacy):
            raise TypeError("document privacy must be Privacy")
        from .contracts.cards import rebuild_card

        blocks = tuple(Gateway._rebuild_block(item) for item in value.ordered_blocks)
        timestamps = tuple(Gateway._rebuild_time(item) for item in value.timestamps)
        return validate_contract(
            DisplayDocument(
                value.title,
                value.subject,
                blocks,
                value.sources,
                timestamps,
                value.privacy,
                value.schema_version,
                rebuild_card(value.card),
            )
        )

    @staticmethod
    def _rebuild_fact_value(value: object, depth: int = 0) -> object:
        """Detach facts' JSON floats without widening typed display rebuilding."""
        from math import isfinite

        if type(value) is float:
            if not isfinite(value):
                raise ValueError("fact number is not finite")
            return value
        if depth > 64:
            raise ValueError("nested fact value is too deep")
        if isinstance(value, Mapping):
            if not isinstance(value, MappingProxyType):
                raise TypeError("fact mappings must be immutable")
            if not all(isinstance(key, str) for key in value):
                raise TypeError("fact mapping keys must be text")
            return {
                key: Gateway._rebuild_fact_value(child, depth + 1)
                for key, child in value.items()
            }
        if isinstance(value, tuple):
            return tuple(
                Gateway._rebuild_fact_value(child, depth + 1) for child in value
            )
        return Gateway._rebuild_value(value, depth)

    @staticmethod
    def _rebuild_facts(value: object) -> FactDocument | None:
        if value is None:
            return None
        if not isinstance(value, FactDocument):
            raise TypeError("expected fact document")
        if not isinstance(value.sources, tuple):
            raise TypeError("fact sources must be a tuple")
        return validate_contract(
            FactDocument(
                Gateway._rebuild_fact_value(value.facts),
                value.sources,
                value.schema_version,
            )
        )

    @staticmethod
    def _rebuild_error(value: object) -> ErrorDetail | None:
        if value is None:
            return None
        if not isinstance(value, ErrorDetail):
            raise TypeError("expected error detail")
        if not isinstance(value.code, ErrorCode) or not isinstance(value.message, str):
            raise TypeError("malformed error detail")
        return validate_contract(
            ErrorDetail(value.code, value.message, value.retry_after_seconds)
        )

    @staticmethod
    def _current_view(snapshot, module: RegisteredModule, view: InvocationView) -> bool:
        validate_contract(view)
        return (
            module.module_id == view.module_id
            and module.epoch == view.module_epoch
            and module.enabled
        )


__all__ = ["Gateway"]
