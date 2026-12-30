"""Validate Host ingress and bind message proof to the admitted invocation."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable
from dataclasses import dataclass, field
from typing import Protocol

from ..core.contracts.contexts import valid_bot_self_id
from ..core.contracts.validation_boundary import validate_contract
from ..core.ports import (
    AdmissionLease,
)
from ..core.public_errors import public_boundary
from ..yomihime_game_link_sdk.contexts import (
    InvocationOrigin,
    MessageContext,
)
from ..yomihime_game_link_sdk.errors import AccessDenied, InvalidInvocation
from ..yomihime_game_link_sdk.storage import GrantReference
from ..yomihime_game_link_sdk.subscriptions import (
    ConversationKind,
    ConversationRef,
)


class HostIngressValidator(Protocol):
    def __call__(
        self, origin: InvocationOrigin, ingress: "HostIngress"
    ) -> bool | Awaitable[bool]: ...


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


class HostIngressUnavailable(RuntimeError):
    """Known capability refusal before any handler or output dispatch began.

    Only the admission call in trusted Host ingress creates this signal. It is
    not a failure classification for arbitrary exceptions after dispatch.
    """

    def __init__(self, *, dependency_missing=False):
        super().__init__("module_unavailable")
        self.dependency_missing = dependency_missing
