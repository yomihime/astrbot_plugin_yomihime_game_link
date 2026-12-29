"""Read-only invocation information supplied to module handlers.

``InvocationView`` is descriptive data, not an authority token.  The core
issuer keeps the corresponding private scope handle and checks it separately.
"""

from __future__ import annotations

import math
import re

from ...yomihime_game_link_sdk.contexts import CommandInput as CommandInput
from ...yomihime_game_link_sdk.contexts import (
    InvocationConversationKind as InvocationConversationKind,
)
from ...yomihime_game_link_sdk.contexts import InvocationOrigin as InvocationOrigin
from ...yomihime_game_link_sdk.contexts import (
    InvocationSubscriptionScope as InvocationSubscriptionScope,
)
from ...yomihime_game_link_sdk.contexts import InvocationView as InvocationView
from ...yomihime_game_link_sdk.contexts import MessageAttachment as MessageAttachment
from ...yomihime_game_link_sdk.contexts import MessageContext as MessageContext
from ...yomihime_game_link_sdk.contexts import MessageReference as MessageReference

_IDENTIFIER = re.compile("[a-z][a-z0-9_]*(?:[.-][a-z0-9_]+)*\\Z")
_GLOBAL_MODULE_ID = re.compile(
    "[a-z][a-z0-9_]*(?:[.-][a-z0-9_]+)*/[a-z][a-z0-9_]*(?:[.-][a-z0-9_]+)*\\Z"
)


def _require_identifier(value: str, field: str) -> None:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValueError(f"{field} must be a lowercase, dotted identifier")


def _require_opaque_id(value: str, field: str) -> None:
    if not isinstance(value, str) or not value or len(value) > 256:
        raise ValueError(
            f"{field} must be non-empty text no longer than 256 characters"
        )
    if any((ord(character) < 32 or ord(character) == 127 for character in value)):
        raise ValueError(f"{field} must not contain control characters")


def _require_optional_opaque_id(value: str | None, field: str) -> None:
    if value is not None:
        _require_opaque_id(value, field)


def _require_optional_adapter_id(value: str | None) -> None:
    if value is not None:
        if type(value) is not str:
            raise TypeError("adapter_id must be a built-in string")
        _require_opaque_id(value, "adapter_id")


def valid_bot_self_id(value: object) -> bool:
    return (
        type(value) is str
        and 0 < len(value) <= 256
        and value.isprintable()
        and bool(value.strip())
    )


def _require_optional_capability_id(value: str | None) -> None:
    if value is not None and (
        type(value) is not str or not _IDENTIFIER.fullmatch(value)
    ):
        raise ValueError("capability_id must be a lowercase identifier")


def _require_global_module_id(value: str) -> None:
    if not isinstance(value, str) or not _GLOBAL_MODULE_ID.fullmatch(value):
        raise ValueError("module_id must be a global package/module identifier")


def check_InvocationView(self) -> None:
    _require_opaque_id(self.invocation_id, "invocation_id")
    if not isinstance(self.origin, InvocationOrigin):
        raise TypeError("origin must be an InvocationOrigin")
    _require_optional_opaque_id(self.actor_id, "actor_id")
    _require_optional_opaque_id(self.public_session_id, "public_session_id")
    if (
        self.public_session_id is not None
        and self.origin is not InvocationOrigin.WEB_PUBLIC
    ):
        raise ValueError("public_session_id requires WEB_PUBLIC origin")
    _require_optional_opaque_id(self.conversation_id, "conversation_id")
    _require_global_module_id(self.module_id)
    _require_optional_opaque_id(self.parent_id, "parent_id")
    _require_optional_opaque_id(self.grant_id, "grant_id")
    _require_optional_opaque_id(self.subscription_id, "subscription_id")
    _require_optional_adapter_id(self.adapter_id)
    if self.bot_self_id is not None and (
        not valid_bot_self_id(self.bot_self_id)
        or self.origin is not InvocationOrigin.COMMAND
        or self.parent_id is not None
        or self.adapter_id is None
        or self.actor_id is None
        or self.conversation_id is None
        or self.conversation_kind is None
    ):
        raise ValueError("bot_self_id requires a verified root chat command")
    _require_optional_opaque_id(self.delivery_route, "delivery_route")
    if self.conversation_kind is not None and (
        not isinstance(self.conversation_kind, InvocationConversationKind)
    ):
        raise TypeError("conversation_kind must be an InvocationConversationKind")
    if self.subscription_scope is not None and (
        not isinstance(self.subscription_scope, InvocationSubscriptionScope)
    ):
        raise TypeError("subscription_scope must be an InvocationSubscriptionScope")
    _require_optional_capability_id(self.capability_id)
    _require_positive_int(self.module_epoch, "module_epoch")
    _require_positive_int(self.registry_revision, "registry_revision")
    _require_paired_revision(self.grant_id, self.grant_revision, "grant")
    _require_paired_revision(
        self.subscription_id, self.subscription_revision, "subscription"
    )
    if self.deadline is not None:
        if isinstance(self.deadline, bool) or not isinstance(
            self.deadline, (int, float)
        ):
            raise TypeError("deadline must be a finite monotonic timestamp")
        if not math.isfinite(float(self.deadline)) or self.deadline <= 0:
            raise ValueError("deadline must be a finite positive monotonic timestamp")
        object.__setattr__(self, "deadline", float(self.deadline))


def _require_positive_int(value: int, field: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field} must be an integer")
    if value < 1:
        raise ValueError(f"{field} must be positive")


def _require_paired_revision(
    identifier: str | None, revision: int | None, field: str
) -> None:
    if (identifier is None) != (revision is None):
        raise ValueError(f"{field}_id and {field}_revision must be supplied together")
    if revision is not None:
        _require_positive_int(revision, f"{field}_revision")


def check_MessageContext(self) -> None:
    if type(self.text) is not str or len(self.text) > 16384:
        raise ValueError("message text exceeds limits")
    if len(self.text.encode("utf-8")) > 65536:
        raise ValueError("message text exceeds limits")
    if type(self.event_ref) is not str:
        raise TypeError("message reference must be text")
    _require_opaque_id(self.event_ref, "event_ref")
    if self.command_input is not None and type(self.command_input) is not CommandInput:
        raise TypeError("invalid command input")


def check_MessageAttachment(self) -> None:
    from .results import ReplyPart, check_ReplyPart

    if type(self.kind) is not str or self.kind not in (
        "image",
        "file",
        "audio",
        "video",
    ):
        raise ValueError("invalid message attachment")
    check_ReplyPart(ReplyPart(self.kind, self.data, self.name))
    if not self.data:
        raise ValueError("empty message attachment")


def _input_text(value):
    return (
        type(value) is str
        and bool(value.strip())
        and value.isprintable()
        and len(value) <= 256
    )


def check_MessageReference(self):
    if (
        type(self.kind) is not str
        or self.kind not in ("mention", "reply")
        or not _input_text(self.value)
    ):
        raise ValueError("invalid command reference")


def check_CommandInput(self):
    if type(self.parts) is not tuple or len(self.parts) > 24:
        raise ValueError("too many command segments")
    if type(self.text_offset) is not int or not 0 <= self.text_offset <= len(
        self.parts
    ):
        raise ValueError("invalid command text position")
    for value in (self.sender_name, self.message_ref):
        if value is not None and not _input_text(value):
            raise ValueError("invalid sender or message reference")
    if self.group_role is not None and (
        type(self.group_role) is not str
        or self.group_role not in ("owner", "admin", "member")
    ):
        raise ValueError("invalid group role")
    total = files = count = 0
    for item in self.parts:
        if type(item) is MessageReference:
            continue
        if type(item) is not MessageAttachment:
            raise TypeError("invalid message attachment")
        count += 1
        total += len(item.data)
        if item.kind == "file":
            files += len(item.data)
    if count > 8 or total > 4 * 1024 * 1024 or files > 1024 * 1024:
        raise ValueError("attachments exceed command budget")
