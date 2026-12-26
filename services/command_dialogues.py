"""Command prompts and single-use, host-validated replies."""

from __future__ import annotations

import asyncio
import math
import re
import secrets
from dataclasses import dataclass

from ..core.contracts.validation_boundary import validate_contract
from ..yomihime_game_link_sdk import (
    AccessDenied,
    CapabilityResult,
    CommandInput,
    CommandReply,
    DisplayDocument,
    InvocationConversationKind,
    InvocationOrigin,
    MessageContext,
    NotificationStatus,
    ParameterError,
    Privacy,
    PrivacyFloor,
    ReplyPart,
    ResultStatus,
    ServiceUnavailable,
    TextBlock,
)
from .output import OutputStatus

_REPLY = re.compile(r"\s*/?ygl\s+!([a-f0-9]{16})(?:\s+(.+))?", re.DOTALL)


@dataclass(slots=True, repr=False)
class _Turn:
    invocation: object
    future: asyncio.Future
    owner: asyncio.Task


class CommandDialogues:
    """Each prompt belongs to an exact command, scoped by actor, receiver and chat."""

    def __init__(self, runtime):
        self.runtime = runtime
        self.pending = {}
        self.turns = {}

    def close(self, view):
        state = self.turns.pop(view.invocation_id, None)
        if state is not None:
            turn = self.pending.pop(state[1], None)
            if turn is not None:
                turn.future.cancel()
                if turn.owner is not asyncio.current_task() and not turn.owner.done():
                    turn.owner.cancel()

    def _check(self, view):
        core = self.runtime
        core._require_accepting_ingress()
        owned = core._command_ingresses.get(view.invocation_id)
        if (
            view.invocation_id not in core.issuer._command_inputs
            or not owned
            or owned[0] is not view
            or view.origin is not InvocationOrigin.COMMAND
            or view.parent_id is not None
            or view.grant_id is not None
            or view.conversation_kind
            not in (InvocationConversationKind.DIRECT, InvocationConversationKind.GROUP)
            or not view.actor_id
        ):
            raise AccessDenied()
        core.issuer.require(view)
        core.lifecycle.admission.check(core.issuer.lease_for(view))
        return owned[1]

    async def _authorize(self, view, ingress):
        core = self.runtime
        capability = core.output._require_current_module(view)
        if capability is None:
            raise AccessDenied()
        if capability.privacy_floor is PrivacyFloor.OWNER:
            if view.conversation_kind is not InvocationConversationKind.DIRECT:
                raise AccessDenied()
            await core.owner_authority.require_current(view)
            privacy = Privacy.PRIVATE
        elif capability.privacy_floor is PrivacyFloor.PUBLIC:
            privacy = Privacy.PUBLIC
        else:
            raise AccessDenied()
        await core._host_ingress(InvocationOrigin.COMMAND, ingress)
        if self._check(view) is not ingress:
            raise AccessDenied()
        return privacy

    async def _read_input(self, view, ingress):
        reader = getattr(self.runtime._command_message_port, "read_input", None)
        if not callable(reader):
            raise ServiceUnavailable()
        await self.runtime._host_ingress(InvocationOrigin.COMMAND, ingress)
        self._check(view)
        data = validate_contract(await reader(ingress))
        if type(data) is not CommandInput:
            raise ServiceUnavailable()
        if (
            data.group_role is not None
            and view.conversation_kind is not InvocationConversationKind.GROUP
        ):
            raise AccessDenied()
        await self.runtime._host_ingress(InvocationOrigin.COMMAND, ingress)
        self._check(view)
        return data

    async def command_input(self, view):
        ingress = self._check(view)
        await self._authorize(view, ingress)
        items = await self._read_input(view, ingress)
        await self._authorize(view, ingress)
        return items

    @staticmethod
    def _prompt(view, prompt, code, privacy):
        instruction = f"请在当前私聊发送 /ygl !{code} 你的回答"
        if view.conversation_kind is InvocationConversationKind.GROUP:
            instruction = f"请在当前群聊发送 /ygl !{code} 你的回答"
        if (
            type(prompt) is CommandReply
            or privacy is Privacy.PUBLIC
            or not prompt.strip()
        ):
            frames = (
                prompt.frames
                if type(prompt) is CommandReply
                else (((ReplyPart("text", prompt),),) if prompt.strip() else ())
            )
            return validate_contract(
                CapabilityResult(
                    "command-prompt",
                    ResultStatus.SUCCESS,
                    privacy=privacy,
                    command_reply=CommandReply(
                        (*frames, (ReplyPart("text", instruction),))
                    ),
                )
            )
        document = DisplayDocument(
            "等待回复",
            view.module_id,
            (
                *(TextBlock(line) for line in prompt.splitlines() if line.strip()),
                TextBlock(instruction),
            ),
            privacy=privacy,
        )
        return validate_contract(
            CapabilityResult(
                "command-prompt", ResultStatus.SUCCESS, document, privacy=privacy
            )
        )

    def _next_turn(self, view):
        index, active = self.turns.get(view.invocation_id, (0, None))
        if active is not None or index >= 8:
            raise AccessDenied()
        return index + 1

    async def send_reply(self, view, reply):
        """Use the command output gate, with no prompt or follow-up capability."""
        from ..core.invocation import Gateway

        ingress = self._check(view)
        key = view.invocation_id
        if not view.bot_self_id or key not in self.runtime.issuer._command_replies:
            raise AccessDenied()
        if type(reply) is not CommandReply:
            raise ParameterError("invalid command reply")
        reply = Gateway._rebuild_command_reply(validate_contract(reply))
        privacy = await self._authorize(view, ingress)
        result = validate_contract(
            CapabilityResult(
                "command-reply",
                ResultStatus.SUCCESS,
                privacy=privacy,
                command_reply=reply,
            )
        )
        index = self._next_turn(view)
        # An empty marker reserves the turn without allocating a reply code.
        self.turns[key] = (index, "")
        try:
            outcome = await self.runtime.output.send_prompt(view, result, index)
            self._check(view)
            if outcome.status is OutputStatus.SENT:
                return NotificationStatus.ACCEPTED
            if outcome.status is OutputStatus.FAILED and outcome.receipt is None:
                return NotificationStatus.REJECTED
            return NotificationStatus.UNKNOWN
        finally:
            if key in self.turns:
                self.turns[key] = (index, None)

    async def ask(self, view, prompt, timeout):
        ingress = self._check(view)
        if (
            not view.bot_self_id
            or view.invocation_id not in self.runtime.issuer._command_prompts
        ):
            raise AccessDenied()
        if type(prompt) is CommandReply:
            from ..core.invocation import Gateway

            prompt = Gateway._rebuild_command_reply(validate_contract(prompt))
        elif (
            type(prompt) is not str
            or len(prompt) > 2048
            or len(prompt.splitlines()) > 32
        ):
            raise ParameterError("invalid prompt")
        if (
            type(timeout) not in (int, float)
            or not 0 <= timeout <= 300
            or not math.isfinite(timeout)
        ):
            raise ParameterError("invalid prompt")
        privacy = await self._authorize(view, ingress)
        index = self._next_turn(view)
        code = secrets.token_hex(8)
        if code in self.pending or self.runtime.notifications.reserved(code):
            raise ServiceUnavailable()
        pending = _Turn(
            view, asyncio.get_running_loop().create_future(), asyncio.current_task()
        )
        self.turns[view.invocation_id] = (index, code)
        self.pending[code] = pending
        try:
            result = self._prompt(view, prompt, code, privacy)
            outcome = await self.runtime.output.send_prompt(view, result, index)
            # Some adapters return None even after queueing an exact-event chain.
            # Never resend. Only a matching user reply can confirm that turn.
            unconfirmed = (
                outcome.receipt if outcome.status is OutputStatus.UNKNOWN else None
            )
            if outcome.status is not OutputStatus.SENT and unconfirmed is None:
                raise ServiceUnavailable()
            self._check(view)
            try:
                reply, text = await asyncio.wait_for(pending.future, timeout)
            except TimeoutError:
                await self._authorize(view, ingress)
                # A void adapter can finish every call without a platform
                # acknowledgement. No answer is a timeout in that case. A
                # partial send or exception gives no such evidence.
                if unconfirmed is not None and (
                    not unconfirmed.dispatched_without_ack
                    or outcome.error_code is not None
                ):
                    raise ServiceUnavailable() from None
                return None
            await self._authorize(view, ingress)
            await self.runtime._host_ingress(InvocationOrigin.COMMAND, reply)
            self._check(view)
            items = await self._read_input(view, reply)
            await self._authorize(view, ingress)
            return validate_contract(MessageContext(text, secrets.token_hex(16), items))
        finally:
            self.pending.pop(code, None)
            pending.future.cancel()
            if view.invocation_id in self.turns:
                self.turns[view.invocation_id] = (index, None)

    async def submit(self, ingress):
        """Called only by the host adapter with the text from its sealed event."""
        command = getattr(ingress.evidence, "command_text", None)
        if type(command) is not str or len(command) > 16384:
            return False
        match = _REPLY.fullmatch(command)
        if not match:
            return False
        answer = match[2] or ""
        if not answer.strip() and not getattr(
            getattr(ingress.evidence, "command_input", None), "has_media", False
        ):
            return False
        pending = self.pending.get(match[1])
        if pending is None and answer.strip() == "取消":
            return await self.runtime.notifications.revoke(match[1], ingress)
        if pending is None or pending.future.done():
            return False
        view = pending.invocation
        initial = self._check(view)
        if (
            ingress is initial
            or ingress.evidence is initial.evidence
            or ingress.grant_reference is not None
            or any(
                getattr(ingress, name) != getattr(initial, name)
                for name in (
                    "actor_id",
                    "adapter_id",
                    "bot_self_id",
                    "conversation_id",
                    "conversation_kind",
                    "delivery_route",
                )
            )
        ):
            return False
        await self.runtime._host_ingress(InvocationOrigin.COMMAND, ingress)
        self._check(view)
        if ingress.evidence.command_text != command:
            return False
        if pending.future.done() or self.pending.get(match[1]) is not pending:
            return False
        pending.future.set_result((ingress, answer))
        return True
