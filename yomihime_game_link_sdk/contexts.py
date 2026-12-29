from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class InvocationOrigin(StrEnum):
    """The trusted bridge that created an invocation."""

    COMMAND = "command"
    WEB_PUBLIC = "web_public"
    LLM_TOOL = "llm_tool"
    SCHEDULER = "scheduler"
    SUBSCRIPTION = "subscription"
    ADMIN = "admin"
    JOB = "job"


class InvocationConversationKind(StrEnum):
    """Trusted route kind attached only to subscription invocations."""

    DIRECT = "direct"
    GROUP = "group"


class InvocationSubscriptionScope(StrEnum):
    """Persisted subscription data scope supplied by the trusted host."""

    PUBLIC = "public"
    USER = "user"
    AUTHORIZED = "authorized"


@dataclass(frozen=True, slots=True)
class InvocationView:
    """An immutable, non-authorizing view of one capability invocation."""

    invocation_id: str
    origin: InvocationOrigin
    actor_id: str | None
    conversation_id: str | None
    module_id: str
    module_epoch: int
    registry_revision: int
    deadline: float | None = None
    parent_id: str | None = None
    grant_id: str | None = None
    grant_revision: int | None = None
    subscription_id: str | None = None
    subscription_revision: int | None = None
    adapter_id: str | None = None
    capability_id: str | None = None
    delivery_route: str | None = None
    conversation_kind: InvocationConversationKind | None = None
    subscription_scope: InvocationSubscriptionScope | None = None
    public_session_id: str | None = None
    # Receiver reported by the chat adapter for this root command, when available.
    bot_self_id: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class MessageAttachment:
    """Host-snapshotted image, audio, video or named file. Never a URL or local path."""

    kind: str
    data: bytes = field(repr=False)
    name: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class MessageReference:
    """A mention or quote on the incoming message, never a delivery grant."""

    kind: str
    value: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class CommandInput:
    """Adapter facts from a live command. Roles describe this group only."""

    parts: tuple[MessageAttachment | MessageReference, ...] = field(
        default=(), repr=False
    )
    message_ref: str | None = field(default=None, repr=False)
    sender_name: str | None = field(default=None, repr=False)
    group_role: str | None = None
    # Position of the command's first text component among non-text parts.
    text_offset: int = 0


@dataclass(frozen=True, slots=True)
class MessageContext:
    """Necessary message data from a bound read; never an authority proof."""

    text: str = field(repr=False)
    event_ref: str = field(repr=False)
    command_input: CommandInput | None = field(default=None, repr=False)
