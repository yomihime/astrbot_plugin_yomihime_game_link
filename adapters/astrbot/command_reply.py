"""Prepare bounded, ordered replies for one exact host command."""

from __future__ import annotations

import asyncio
import base64
import tempfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from ...core.contracts.results import reply_parts
from ...core.contracts.validation_boundary import validate_contract
from ...core.ports import MessageReceipt, MessageStatus, MessageTarget
from ...infrastructure.sync_diagnostics import measure_stage
from ...yomihime_game_link_sdk.results import CommandReply
from ...yomihime_game_link_sdk.subscriptions import ConversationKind


def event_message_id(event):
    """Read only the adapter's message identity, never text supplied by a module."""
    raw = getattr(getattr(event, "message_obj", None), "message_id", None)
    if type(raw) not in (str, int):
        return None
    value = str(raw)
    return (
        value if value.strip() and value.isprintable() and len(value) <= 256 else None
    )


def platform_name(event):
    getter = getattr(event, "get_platform_name", None)
    if not callable(getter):
        return None
    try:
        value = getter()
    except Exception:
        return None
    return value if type(value) is str and value and len(value) <= 128 else None


def _stage(reply):
    """Verify all binary parts off the event loop before constructing a host chain."""
    temporary = None
    paths = {}
    pixels = 0
    try:
        for frame in reply.frames:
            for part in reply_parts(frame):
                if part.kind == "image":
                    from PIL import Image, ImageSequence

                    with Image.open(
                        BytesIO(part.data), formats=("PNG", "JPEG", "GIF", "WEBP")
                    ) as image:
                        for index, current in enumerate(ImageSequence.Iterator(image)):
                            pixels += current.width * current.height
                            if index >= 128 or pixels > 16_000_000:
                                raise ValueError("command images exceed decode limits")
                            current.load()
                elif part.kind == "file":
                    if temporary is None:
                        temporary = tempfile.TemporaryDirectory(prefix="ygl-reply-")
                    # The display name is never joined to a filesystem path.
                    path = Path(temporary.name) / f"part-{len(paths)}.bin"
                    path.write_bytes(part.data)
                    paths[id(part)] = str(path)
        return temporary, paths
    except BaseException:
        if temporary is not None:
            temporary.cleanup()
        raise


def _discard_staged(task):
    if not task.cancelled() and task.exception() is None:
        temporary, _ = task.result()
        if temporary is not None:
            temporary.cleanup()


def components(port, evidence, frame, paths):
    """WebChat stores each text or image component as an ordered chat entry."""
    for part in frame:
        if part.kind == "forward" and evidence.platform == "webchat":
            # The sealed forward contains only text and images from this bot.
            # WebChat ignores Nodes. Give it the original components in place,
            # preserving the enclosing send and the boundaries between entries.
            for child in part.data:
                yield _part(port, evidence, child, paths)
        else:
            yield _part(port, evidence, part, paths)


def _part(port, evidence, part, paths):
    if part.kind == "text":
        return port._plain_factory(part.data)
    if part.kind == "image":
        return port._image_factory(part.data)
    if part.kind == "file":
        return port._file_factory(part.name, paths[id(part)])
    if part.kind == "audio":
        return port._audio_factory(base64.b64encode(part.data).decode("ascii"))
    if part.kind in ("video", "forward"):
        # Both of these event implementations handle typed Nodes and Video.
        # Other senders (including WebChat) may silently discard either.
        if evidence.platform not in ("aiocqhttp", "satori"):
            raise ValueError("adapter cannot deliver this command component")
        if part.kind == "video":
            return port._video_factory(base64.b64encode(part.data).decode("ascii"))
        if not evidence.bot_self_id:
            raise ValueError("missing sender for forwarded content")
        entries = tuple(_part(port, evidence, child, paths) for child in part.data)
        return port._forward_factory(evidence.bot_self_id, entries)
    if evidence.conversation_kind is not ConversationKind.GROUP:
        raise ValueError("group references require a group event")
    if part.kind == "mention_sender":
        sender = evidence.sender_id
        if not sender or sender.strip().casefold() == "all":
            raise ValueError("invalid sender reference")
        return port._mention_factory(sender)
    if part.kind == "quote_command" and evidence.message_id:
        return port._quote_factory(evidence.message_id)
    raise ValueError("command reference unavailable")


async def prepare_reply(port, ingress, target, reply, *, prompt_index=None):
    """Snapshot every component. Only the approved dispatcher can send it."""
    if type(reply) is not CommandReply or type(target) is not MessageTarget:
        raise ValueError("invalid command reply")
    validate_contract(reply)
    route = target.conversation
    if (
        port._command_current is None
        or port._command_current(ingress) is not True
        or route is None
        or route.adapter_id != ingress.adapter_id
        or route.delivery_route != ingress.delivery_route
        or route.kind is not ingress.conversation_kind
        or route.conversation_id != ingress.conversation_id
        or target.conversation_id != ingress.conversation_id
        or target.recipient_id
        != (ingress.actor_id if route.kind is ConversationKind.DIRECT else None)
        or (target.authorized and route.kind is not ConversationKind.DIRECT)
        or (
            prompt_index is not None
            and (type(prompt_index) is not int or not 1 <= prompt_index <= 8)
        )
    ):
        raise ValueError("command reply route changed")
    event = ingress.evidence.event
    send = getattr(event, "send", None)
    chain = getattr(event, "chain_result", None)
    if not callable(send) or not callable(chain):
        raise ValueError("command reply event is unavailable")

    def current():
        if port._command_current(ingress) is not True:
            raise ValueError("command reply event expired")

    temporary, paths = await stage_media(reply)
    try:
        current()
        frames = tuple(
            chain(list(components(port, ingress.evidence, frame, paths)))
            for frame in reply.frames
        )
        if any(frame is None for frame in frames):
            raise ValueError("invalid command chain")
        current()
        return PreparedReply(event, frames, send, current, temporary, prompt_index)
    except BaseException:
        if temporary is not None:
            temporary.cleanup()
        raise


async def stage_media(reply):
    if not any(
        p.kind in ("image", "file")
        for frame in reply.frames
        for p in reply_parts(frame)
    ):
        return None, {}
    task = asyncio.create_task(asyncio.to_thread(_stage, reply))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        task.add_done_callback(_discard_staged)
        raise


@dataclass(slots=True, repr=False, eq=False)
class PreparedReply:
    event: object
    frames: tuple
    send: object
    check_current: object
    temporary: object
    prompt_index: int | None
    spent: bool = False

    def close(self):
        if self.temporary is not None:
            self.temporary.cleanup()
            self.temporary = None

    async def dispatch(self, *, require_active=None):
        """Never replay an unconfirmed frame or report a partial send as success."""
        started = unknown = False
        ordinary_returns = True
        try:
            self.check_current()
            if self.spent or hasattr(self.event, "_ygl_command_send_marker"):
                return MessageReceipt(MessageStatus.UNKNOWN)
            self.spent = True
            if self.prompt_index is None:
                self.event._ygl_command_send_marker = object()
            else:
                previous = getattr(self.event, "_ygl_command_prompt_index", 0)
                if type(previous) is not int or previous >= self.prompt_index:
                    return MessageReceipt(MessageStatus.UNKNOWN)
                self.event._ygl_command_prompt_index = self.prompt_index
            for frame in self.frames:
                if require_active is not None:
                    require_active()
                self.check_current()
                with measure_stage("host_event_send"):
                    sent = await self.send(frame)
                if sent is False:
                    return MessageReceipt(
                        MessageStatus.UNKNOWN if started else MessageStatus.FAILED
                    )
                started = True
                unknown |= sent is not True
                ordinary_returns &= sent is True or sent is None
        except Exception:
            return MessageReceipt(MessageStatus.UNKNOWN)
        return MessageReceipt(
            MessageStatus.UNKNOWN if unknown else MessageStatus.ACCEPTED,
            dispatched_without_ack=unknown and ordinary_returns,
        )
