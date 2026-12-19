"""Read only inline data or a WebChat upload on the exact accepted event."""

from __future__ import annotations

import asyncio
import base64
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from ...core.contracts.validation_boundary import validate_contract
from ...yomihime_game_link_sdk import (
    AccessDenied,
    CommandInput,
    MessageAttachment,
    MessageReference,
    ServiceUnavailable,
)
from ...yomihime_game_link_sdk.subscriptions import ConversationKind

_MAX_BYTES = 4 * 1024 * 1024
_MAX_FILES = 1024 * 1024


@dataclass(frozen=True, slots=True, repr=False)
class _Input:
    kind: str
    source: str
    name: str | None
    inline: bool


@dataclass(frozen=True, slots=True, repr=False)
class SealedInput:
    parts: tuple[_Input | MessageReference, ...]
    sender_name: str | None
    group_role: str | None
    text_offset: int = 0

    @property
    def has_media(self):
        return any(type(item) is _Input for item in self.parts)


def _label(value):
    if (
        type(value) is str
        and value.strip()
        and value.isprintable()
        and len(value) <= 256
    ):
        return value
    return None


def _sender(event, facts):
    """Never treat global bot administration or message text as a platform role."""
    _, actor, conversation, kind = facts
    message = getattr(event, "message_obj", None)
    author = getattr(message, "sender", None)
    name = None
    if author is not None and getattr(author, "user_id", None) == actor:
        name = _label(getattr(author, "nickname", None))
    group = getattr(message, "group", None)
    if kind is not ConversationKind.GROUP or group is None:
        return name, None
    from astrbot.core.platform.astrbot_message import Group

    if type(group) is not Group or group.group_id != conversation:
        return name, None
    if actor == group.group_owner:
        return name, "owner"
    if type(group.group_admins) is list and actor in group.group_admins:
        return name, "admin"
    return name, "member"


def capture_inputs(event, facts):
    """Seal descriptors, not arbitrary paths. Reading requires a separate live proof."""
    try:
        adapter = facts[0]
        sender, role = _sender(event, facts)
        getter = getattr(event, "get_messages", None)
        parts = getter() if callable(getter) else None
        if not parts:
            return SealedInput((), sender, role)
        from astrbot.api.message_components import (
            At,
            AtAll,
            File,
            Image,
            Plain,
            Record,
            Reply,
            Video,
        )

        kinds = {Image: "image", Record: "audio", Video: "video", File: "file"}
        inputs = []
        encoded = media = 0
        offset = None
        for part in parts:
            if type(part) is Plain:
                if offset is None and part.text.strip():
                    offset = len(inputs)
                continue
            if type(part) in (At, AtAll, Reply):
                if len(inputs) == 24:
                    return None
                quote = type(part) is Reply
                value = part.id if quote else part.qq
                if type(value) not in (str, int) or not _label(str(value)):
                    return None
                inputs.append(
                    MessageReference("reply" if quote else "mention", str(value))
                )
                continue
            kind = kinds.get(type(part))
            if not kind:
                continue
            if media == 8 or len(inputs) == 24:
                return None
            media += 1
            name = part.name if kind == "file" else None
            # File.file is a property that may download a URL. Read only
            # the host's original data field, before any conversion.
            source = part.file_ if kind == "file" else (part.path or part.file)
            if type(source) is not str or not source:
                return None
            inline = source.startswith("base64://")
            if inline:
                encoded += len(source)
                if encoded > 4 * ((_MAX_BYTES + 2) // 3) + 128:
                    return None
            elif adapter != "webchat" or len(source) > 4096:
                return None
            if kind == "file" and (type(name) is not str or not 0 < len(name) <= 255):
                return None
            inputs.append(_Input(kind, source, name, inline))
        return SealedInput(tuple(inputs), sender, role, offset or 0)
    except Exception:
        # Unavailable attachment data must not interfere with other handlers.
        # The attachment reader rejects this state explicitly.
        return None


def _upload(path, root, limit):
    path = Path(path)
    if (
        not path.is_absolute()
        or path.drive.startswith("\\\\")
        or path.parent != root
        or ":" in path.name
        or root.resolve() != root
        or path.resolve() != path
    ):
        raise AccessDenied()
    before = path.lstat()
    if (
        not stat.S_ISREG(before.st_mode)
        or before.st_nlink != 1
        or not 0 < before.st_size <= limit
        or getattr(before, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise AccessDenied()
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(before, opened):
            raise AccessDenied()
        content = stream.read(limit + 1)
        after = path.lstat()
        if (
            not os.path.samestat(before, after)
            or after.st_mtime_ns != before.st_mtime_ns
            or after.st_nlink != 1
            or len(content) != before.st_size
        ):
            raise AccessDenied()
    return content


def _read(inputs):
    total = _MAX_BYTES
    files = _MAX_FILES
    attachments = []
    for item in inputs:
        if type(item) is MessageReference:
            attachments.append(MessageReference(item.kind, item.value))
            continue
        limit = min(total, files) if item.kind == "file" else total
        if item.inline:
            payload = item.source.removeprefix("base64://")
            if len(payload) > 4 * ((limit + 2) // 3):
                raise AccessDenied()
            data = base64.b64decode(payload, validate=True)
            if len(data) > limit or base64.b64encode(data).decode("ascii") != payload:
                raise AccessDenied()
        else:
            from astrbot.core.utils.astrbot_path import get_astrbot_data_path

            data = _upload(
                item.source, Path(get_astrbot_data_path()) / "attachments", limit
            )
        total -= len(data)
        if item.kind == "file":
            files -= len(data)
        attachments.append(
            validate_contract(MessageAttachment(item.kind, data, item.name))
        )
    return tuple(attachments)


async def read_input(ingress, current):
    if not callable(current) or current(ingress) is not True:
        raise AccessDenied()
    inputs = ingress.evidence.command_input
    if type(inputs) is not SealedInput:
        raise ServiceUnavailable()
    try:
        parts = (
            await asyncio.to_thread(_read, inputs.parts)
            if inputs.has_media
            else _read(inputs.parts)
        )
        result = validate_contract(
            CommandInput(
                parts,
                ingress.evidence.message_id,
                inputs.sender_name,
                inputs.group_role,
                inputs.text_offset,
            )
        )
    except (OSError, ValueError, TypeError):
        raise ServiceUnavailable() from None
    if current(ingress) is not True:
        raise AccessDenied()
    return result
