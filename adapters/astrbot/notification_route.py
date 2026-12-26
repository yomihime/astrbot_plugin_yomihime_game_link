"""Live, session-bound AstrBot notification transport without an event reference."""

from dataclasses import dataclass

from ...yomihime_game_link_sdk import ConversationKind, NotificationStatus
from .command_reply import components, stage_media


@dataclass(frozen=True, slots=True, repr=False)
class NotificationRoute:
    port: object
    instance: object
    platform: str
    adapter_id: str
    bot_self_id: str
    conversation_id: str
    conversation_kind: ConversationKind

    def current(self):
        lookup = getattr(self.port._context, "get_platform_inst", None)
        instance, name = self.port._platform(lookup, self.adapter_id)
        if instance is not self.instance or name != self.platform:
            return False
        meta = instance.meta()
        if meta.id != self.adapter_id or meta.support_proactive_message is not True:
            return False
        # WebChat has a single fixed bot identity. A multi-account adapter
        # must identify its sending account independently of the original event.
        if self.platform == "webchat":
            return self.bot_self_id == "webchat"
        receiver = getattr(instance, "self_id", None)
        return type(receiver) in (int, str) and str(receiver) == self.bot_self_id

    async def dispatch(self, reply, check):
        """Preflight the entire chain. Ambiguous or partial dispatch is final."""
        started = False
        temporary = None
        try:
            kind = {
                ConversationKind.DIRECT: "FriendMessage",
                ConversationKind.GROUP: "GroupMessage",
            }[self.conversation_kind]
            session = f"{self.adapter_id}:{kind}:{self.conversation_id}"
            temporary, paths = await stage_media(reply)
            chains = tuple(
                self.port._chain_factory(
                    tuple(components(self.port, self, frame, paths))
                )
                for frame in reply.frames
            )
            if not chains or any(chain is None for chain in chains):
                return NotificationStatus.REJECTED
            for i, chain in enumerate(chains):
                await check()
                if not self.current():
                    return (
                        NotificationStatus.UNKNOWN
                        if started
                        else NotificationStatus.REJECTED
                    )
                started = True
                dispatched = await self.port._context.send_message(session, chain)
                if dispatched is not True:
                    if i == 0 and dispatched is False:
                        return NotificationStatus.REJECTED
                    return NotificationStatus.UNKNOWN
            return NotificationStatus.ACCEPTED
        except Exception:
            return (
                NotificationStatus.UNKNOWN if started else NotificationStatus.REJECTED
            )
        finally:
            if temporary is not None:
                temporary.cleanup()
