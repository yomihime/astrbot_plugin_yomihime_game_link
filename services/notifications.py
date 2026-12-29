"""Revocable notification addresses issued only after a verified chat opt-in."""

from __future__ import annotations

import asyncio
import secrets
from contextvars import Context
from dataclasses import dataclass

from ..core.invocation import Gateway
from ..core.ports import NotificationLease, SendApproval
from ..yomihime_game_link_sdk import (
    AccessDenied,
    CapabilityEffect,
    CommandReply,
    InvocationConversationKind,
    InvocationOrigin,
    InvocationPolicy,
    NotificationStatus,
    ParameterError,
    Privacy,
    ServiceUnavailable,
)


@dataclass(slots=True, eq=False, repr=False)
class _Consent:
    lease: NotificationLease
    actor: str
    principal: str
    receiver: str
    route: object
    adapter: object
    expires: float
    timer: asyncio.TimerHandle
    lock: asyncio.Lock
    queued: int = 0


class _Channel:
    """The module receives neither a conversation selector nor an ingress object."""

    __slots__ = ("__hub", "__code")

    def __init__(self, hub, code):
        self.__hub = hub
        self.__code = code

    @property
    def active(self):
        return self.__hub.active(self.__code)

    def close(self):
        self.__hub.drop(self.__code)

    async def send(self, reply):
        return await self.__hub.send(self.__code, reply)


class NotificationChannels:
    """Consent expires with the module run. No durable retry or mailbox."""

    def __init__(self, runtime, namespace):
        self._core = runtime
        self._namespace = namespace
        self._grants: dict[str, _Consent] = {}
        self._pending: set[str] = set()
        # Keep transport pressure separate from command handler admission.
        self._outbound = asyncio.Semaphore(4)

    def reserved(self, code):
        return code in self._grants or code in self._pending

    def drop(self, code):
        grant = self._grants.pop(code, None)
        if grant is not None:
            grant.timer.cancel()
            self._core.lifecycle.admission.release(grant.lease)

    def close(self):
        for code in tuple(self._grants):
            self.drop(code)

    def active(self, code):
        grant = self._grants.get(code)
        if grant is None:
            return False
        try:
            self._core._require_accepting_ingress()
            self._core.lifecycle.admission.check(grant.lease)
            if (
                self._core._monotonic_clock() < grant.expires
                and grant.adapter.current()
            ):
                return True
        except Exception:
            pass
        self.drop(code)
        return False

    async def request(self, view):
        core = self._core
        dialogue = core.command_dialogues
        ingress = dialogue._check(view)
        privacy = await dialogue._authorize(view, ingress)
        capability = core.output._require_current_module(view)
        if (
            not view.bot_self_id
            or capability is None
            or capability.effect is not CapabilityEffect.WRITE
            or capability.invocation_policy is not InvocationPolicy.COMMAND_ONLY
        ):
            raise AccessDenied()
        group = view.conversation_kind is InvocationConversationKind.GROUP
        if group:
            if privacy is not Privacy.PUBLIC:
                raise AccessDenied()
            facts = await dialogue.command_input(view)
            if facts.group_role not in ("admin", "owner"):
                raise AccessDenied()
        elif privacy is not Privacy.PRIVATE:
            raise AccessDenied()

        bind = getattr(core._command_message_port, "notification_route", None)
        if not callable(bind):
            raise ServiceUnavailable()
        adapter = bind(ingress)
        route = await core._conversation_resolver.resolve(view)
        principal = await core.principal_resolver.principal_id(view)
        if (
            route is None
            or route.kind is not ingress.conversation_kind
            or route.delivery_route != ingress.delivery_route
            or not adapter.current()
        ):
            raise AccessDenied()
        for key in tuple(self._grants):
            self.active(key)
        if len(self._grants) >= 1024:
            raise ServiceUnavailable()
        code = secrets.token_hex(8)
        if self.reserved(code) or code in dialogue.pending:
            raise ServiceUnavailable()
        place = "本群" if group else "当前私聊"
        prompt = (
            f"模块 {view.module_id} 请求在{place}发送通知。"
            "授权最长 24 小时，模块停用或重载后失效。\n"
            f"同意请回答「允许」。随时发送 /ygl !{code} 取消 即可撤销。"
        )
        self._pending.add(code)
        try:
            response = await dialogue.ask(view, prompt, 60)
        finally:
            self._pending.discard(code)
        if response is None or response.text.strip() != "允许":
            return None
        if group and (
            response.command_input is None
            or response.command_input.group_role not in ("admin", "owner")
        ):
            raise AccessDenied()
        await dialogue._authorize(view, ingress)
        if (
            await core._conversation_resolver.resolve(view) != route
            or await core.principal_resolver.principal_id(view) != principal
            or dialogue._check(view) is not ingress
            or not adapter.current()
            or self.reserved(code)
            or code in dialogue.pending
            or len(self._grants) >= 1024
        ):
            raise AccessDenied()
        lease = core.lifecycle.admission.admit_notifications(
            core.issuer.lease_for(view), lambda: self.drop(code)
        )
        # Keep only scalar identities, the transport binding and a send lease.
        # Never retain the original message or access to its owner records.
        ttl = 24 * 60 * 60
        self._grants[code] = _Consent(
            lease,
            view.actor_id,
            principal,
            view.bot_self_id,
            route,
            adapter,
            core._monotonic_clock() + ttl,
            asyncio.get_running_loop().call_later(
                ttl, self.drop, code, context=Context()
            ),
            asyncio.Lock(),
        )
        return _Channel(self, code)

    async def revoke(self, code, ingress):
        grant = self._grants.get(code)
        if grant is None or ingress.grant_reference is not None:
            return False
        await self._core._host_ingress(InvocationOrigin.COMMAND, ingress)
        if (
            self._grants.get(code) is not grant
            or ingress.actor_id != grant.actor
            or ingress.bot_self_id != grant.receiver
            or ingress.conversation_kind is not grant.route.kind
            or ingress.conversation_id != grant.route.conversation_id
            or ingress.adapter_id != grant.route.adapter_id
            or ingress.delivery_route != grant.route.delivery_route
        ):
            return False
        self.drop(code)
        return True

    async def _current(self, code, grant):
        if self._grants.get(code) is not grant or not self.active(code):
            raise AccessDenied("grant_revoked")
        repos = self._core.repositories
        current = await repos.identities.find_principal(self._namespace, grant.actor)
        route = await repos.conversations.current(
            grant.route.adapter_id, grant.route.conversation_id
        )
        if (
            current is None
            or current.principal_id != grant.principal
            or current.external_user_id != grant.actor
            or current.identity_namespace != self._namespace
            or route != grant.route
            or not self.active(code)
        ):
            self.drop(code)
            raise AccessDenied("grant_revoked")

    async def send(self, code, reply):
        if not self.active(code):
            raise AccessDenied("grant_revoked")
        grant = self._grants[code]
        if grant.queued >= 8:
            raise ServiceUnavailable()
        if type(reply) is not CommandReply:
            raise ParameterError("expected an ordered notification")
        try:
            snapshot = Gateway._rebuild_command_reply(reply)
        except (ValueError, TypeError):
            raise ParameterError("invalid notification content") from None
        if any(
            p.kind in ("quote_command", "mention_sender")
            for frame in snapshot.frames
            for p in frame
        ):
            raise ParameterError("no original message for a notification")
        grant.queued += 1
        try:
            async with asyncio.timeout(30), grant.lock, self._outbound:
                await self._current(code, grant)
                return await self._dispatch(code, grant, snapshot)
        except (AccessDenied, asyncio.CancelledError):
            raise
        except TimeoutError:
            return NotificationStatus.UNKNOWN
        except Exception:
            raise ServiceUnavailable() from None
        finally:
            grant.queued -= 1

    async def _dispatch(self, code, grant, reply):
        scheduler = self._core.send_scheduler
        gate = self._core.lifecycle.admission
        name = "notify-" + secrets.token_hex(16)
        outcome = asyncio.get_running_loop().create_future()
        running = None
        started = False

        async def approve():
            await self._current(code, grant)
            return SendApproval(name, ())

        async def abort(approval, reason):
            if not outcome.done():
                outcome.set_result(NotificationStatus.REJECTED)

        async def check():
            if outcome.done():
                raise AccessDenied()
            await self._current(code, grant)
            if outcome.done() or asyncio.current_task().cancelling():
                raise AccessDenied()

        async def dispatch(permit):
            nonlocal running, started
            running = asyncio.current_task()
            if permit.lease_id != grant.lease.lease_id or outcome.done():
                return NotificationStatus.REJECTED
            await check()
            started = True
            return await grant.adapter.dispatch(reply, check)

        def completed(task):
            if outcome.done():
                return
            status = (
                NotificationStatus.UNKNOWN if started else NotificationStatus.REJECTED
            )
            if task is not None and not task.cancelled() and task.exception() is None:
                if type(task.result()) is NotificationStatus:
                    status = task.result()
            outcome.set_result(status)

        scheduler.observe_completion(name, completed)
        try:
            permit = await gate.approve_and_schedule_send(
                grant.lease,
                name=name,
                final_check=approve,
                sender=dispatch,
                scheduler=scheduler,
                abort_before_dispatch=abort,
            )
            if permit is None:
                return NotificationStatus.REJECTED
            return await outcome
        finally:
            scheduler.clear_completion_observer(name)
            if not outcome.done():
                outcome.cancel()
            if outcome.cancelled() and running is not None and not running.done():
                running.cancel()
