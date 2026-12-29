"""Contract validation and exact-event dispatch using a local adapter."""

import asyncio
import base64
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ygl_test_subject.adapters.astrbot.command_input import _upload
from ygl_test_subject.adapters.astrbot.message_port import AstrBotMessagePort
from ygl_test_subject.adapters.astrbot.runtime import (
    AstrBotRuntime,
    _AstrBotMessageIngress,
    _MessageReceipts,
)
from ygl_test_subject.core.contracts.validation_boundary import validate_contract
from ygl_test_subject.core.invocation import Gateway
from ygl_test_subject.core.ports import MessageStatus, MessageTarget

from tests.host.test_command_images import _Context, _Event
from yomihime_game_link_sdk import (
    AccessDenied,
    CapabilityResult,
    CommandInput,
    CommandReply,
    InvocationOrigin,
    MessageAttachment,
    MessageContext,
    MessageReference,
    Privacy,
    ReplyPart,
    ResultStatus,
    ServiceUnavailable,
)
from yomihime_game_link_sdk.subscriptions import ConversationKind, ConversationRef


def text(value="ok"):
    return ReplyPart("text", value)


def reply(*parts):
    return CommandReply((parts,))


class CommandContractTests(unittest.TestCase):
    def test_command_only_exclusive_payload_rebuilt_at_boundary(self):
        original = reply(text("before"), ReplyPart("file", b"body", "名前.txt"))
        result = CapabilityResult(
            "result", ResultStatus.SUCCESS, command_reply=original
        )
        self.assertNotIn("body", repr(original))
        with self.assertRaises(ValueError):
            Gateway._valid_result(result, expected_privacy=Privacy.PUBLIC)
        with self.assertRaises(ValueError):
            Gateway._valid_result(
                result, expected_privacy=Privacy.PRIVATE, root_command=True
            )
        for change in (
            dict(warnings=("extra",)),
            dict(status=ResultStatus.HANDLED_NO_OUTPUT),
            dict(provenance=("source",)),
            dict(status=ResultStatus.PARTIAL_SUCCESS),
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_contract(replace(result, **change))
        checked = Gateway._valid_result(
            result, expected_privacy=Privacy.PUBLIC, root_command=True
        )
        object.__setattr__(original.frames[0][0], "data", "after")
        self.assertEqual(checked.command_reply.frames[0][0].data, "before")

    def test_reject_unsupported_ambiguous_and_excessive_segments(self):
        for invalid in (
            CommandReply(()),
            CommandReply(((),)),
            CommandReply(((text(),),) * 33),
            reply(text(" ")),
            reply(text("a\0b")),
            reply(text("a" * 16385)),
            reply(ReplyPart("image", b"")),
            reply(ReplyPart("file", b"x", "../f")),
            reply(ReplyPart("file", b"x", "CON.txt")),
            reply(ReplyPart("file", b"x", "f.")),
            reply(ReplyPart("audio", "https://example.invalid")),
            reply(ReplyPart("image", b"x", "f")),
            reply(ReplyPart("video", b"")),
            reply(ReplyPart("forward", ())),
            reply(ReplyPart("forward", (text(" "),))),
            reply(ReplyPart("forward", (ReplyPart("file", b"x", "a"),))),
            reply(ReplyPart("forward", (ReplyPart("forward", (text(),)),))),
            reply(ReplyPart("forward", (text(),) * 31), text()),
            reply(ReplyPart("forward", (text("ygls1_"), text("a" * 64)))),
            reply(ReplyPart("mention_sender")),
            reply(ReplyPart("quote_command", "supplied"), text()),
            reply(ReplyPart("at", "someone"), text()),
            reply(
                ReplyPart("file", b"x" * 600000, "one"),
                ReplyPart("file", b"x" * 600000, "two"),
            ),
            reply(ReplyPart("image", b"x" * 4194304), ReplyPart("audio", b"b")),
            reply(text("ygls1_"), text("a" * 64)),
            reply(ReplyPart("file", b"yglc1_" + b"0" * 64, "file")),
        ):
            with (
                self.subTest(invalid=invalid),
                self.assertRaises((TypeError, ValueError)),
            ):
                validate_contract(invalid)

    def test_inbound_attachment_types_and_aggregate_limits(self):
        item = MessageAttachment("file", b"content", "test.txt")
        context = MessageContext("hello", "event", CommandInput((item,)))
        self.assertIs(validate_contract(context), context)
        self.assertNotIn("content", repr(context))
        for invalid in (
            (replace(item, name="a/b"),),
            (replace(item, kind="unknown"),),
            (replace(item, data=b""),),
            (item,) * 9,
            (replace(item, data=b"x" * 600000),) * 2,
        ):
            with (
                self.subTest(invalid=invalid),
                self.assertRaises((ValueError, TypeError)),
            ):
                validate_contract(replace(context, command_input=CommandInput(invalid)))
        for invalid in (
            CommandInput(group_role="master"),
            CommandInput((MessageReference("invalid", "id"),)),
            CommandInput(text_offset=1),
            CommandInput((MessageReference("mention", "user"),), text_offset=True),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_contract(invalid)


class CommandHostTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.receiver = _AstrBotMessageIngress(
            object(), _MessageReceipts(), lambda _: True
        )
        self.event = _Event(returned=True)
        self.event.message_obj = SimpleNamespace(message_id="original")
        self.event.get_message_type = lambda: "GroupMessage"
        self.ingress = self.receiver.make(self.event)
        self.target = MessageTarget(
            "conversation",
            None,
            ConversationRef(
                "adapter", ConversationKind.GROUP, "conversation", "adapter"
            ),
        )
        self.port = AstrBotMessagePort(
            _Context(),
            plain_factory=lambda value: ("plain", value),
            file_factory=lambda name, path: ("file", name, Path(path)),
            audio_factory=lambda value: ("audio", base64.b64decode(value)),
            video_factory=lambda value: ("video", base64.b64decode(value)),
            forward_factory=lambda sender, entries: ("nodes", sender, entries),
            mention_factory=lambda value: ("mention", value),
            quote_factory=lambda value: ("quote", value),
            command_current=lambda item: self.receiver.validate(
                InvocationOrigin.COMMAND, item
            ),
        )

    async def prepare(self, payload, index=None):
        prepared = await self.port.prepare_reply(
            self.ingress, self.target, payload, prompt_index=index
        )
        self.addCleanup(prepared.close)
        return prepared

    async def test_answers_suppress_provider_fallback_even_without_an_output(self):
        submitted = []

        async def submit(ingress):
            submitted.append(ingress)
            return len(submitted) == 1

        runtime = SimpleNamespace(
            _config_error=None,
            _trusted_bundle=True,
            _ready=True,
            _bridge=object(),
            _core=SimpleNamespace(command_dialogues=SimpleNamespace(submit=submit)),
            _make_ingress=self.receiver.make,
        )
        self.event.message = "/ygl !0123456789abcdef answer"
        self.event.should_call_llm = lambda flag: setattr(self.event, "call_llm", flag)
        for accepted in (True, False):
            self.event.call_llm = False
            result = await AstrBotRuntime.handle_event(runtime, self.event)
            self.assertEqual(result is None, accepted)
            # The default host provider runs only if not event.call_llm.
            self.assertIs(self.event.call_llm, True)
        self.assertEqual(len(submitted), 2)

    async def test_files_remain_available_until_completed_and_never_use_supplied_path(
        self,
    ):
        prepared = await self.prepare(
            CommandReply(
                (
                    (ReplyPart("quote_command"), ReplyPart("mention_sender"), text()),
                    (
                        ReplyPart("file", b"sample", "original.txt"),
                        ReplyPart("audio", b"audio"),
                    ),
                )
            )
        )
        self.assertFalse(self.event.calls)
        self.assertIs((await prepared.dispatch()).status, MessageStatus.ACCEPTED)
        first, second = self.event.calls
        self.assertEqual(
            first.chain, [("quote", "original"), ("mention", "user"), ("plain", "ok")]
        )
        kind, name, path = second.chain[0]
        self.assertEqual(
            (kind, name, path.read_bytes()), ("file", "original.txt", b"sample")
        )
        self.assertNotEqual(path.name, name)
        self.assertEqual(second.chain[1], ("audio", b"audio"))
        prepared.close()
        self.assertFalse(path.exists())
        self.assertIs((await prepared.dispatch()).status, MessageStatus.UNKNOWN)
        self.assertEqual(len(self.event.calls), 2)

    async def test_webchat_preserves_each_forward_entry_in_its_original_frame(self):
        from io import BytesIO

        from PIL import Image

        output = BytesIO()
        Image.new("RGB", (2, 3), "red").save(output, "PNG")
        image = ReplyPart("image", output.getvalue())
        forward = ReplyPart("forward", (text("first"), image, text("last")))
        content = CommandReply(((text("before"), forward), (text("after"),)))
        self.port._image_factory = lambda data: ("image", data)
        with self.assertRaises(ValueError):
            await self.prepare(content)
        self.event.get_platform_name = lambda: "webchat"
        self.ingress = self.receiver.make(self.event)
        receipt = await (await self.prepare(content)).dispatch()
        self.assertIs(receipt.status, MessageStatus.ACCEPTED)
        self.assertEqual(
            [message.chain for message in self.event.calls],
            [
                [
                    ("plain", "before"),
                    ("plain", "first"),
                    ("image", output.getvalue()),
                    ("plain", "last"),
                ],
                [("plain", "after")],
            ],
        )

    async def test_video_and_forward_require_a_supported_current_platform(self):
        message = CommandReply(
            (
                (ReplyPart("forward", (text("one"), text("two"))),),
                (ReplyPart("video", b"sample"),),
            )
        )
        self.event.get_self_id = lambda: "bot"
        for platform in ("webchat", "satori"):
            self.event.get_platform_name = lambda: platform
            self.ingress = self.receiver.make(self.event)
            if platform == "webchat":
                with self.assertRaises(ValueError):
                    await self.prepare(message)
            else:
                prepared = await self.prepare(message)
        self.event.get_platform_name = lambda: "webchat"
        self.assertIs((await prepared.dispatch()).status, MessageStatus.UNKNOWN)
        self.assertFalse(self.event.calls)
        self.event.get_platform_name = lambda: "aiocqhttp"
        self.ingress = self.receiver.make(self.event)
        receipt = await (await self.prepare(message)).dispatch()
        self.assertIs(receipt.status, MessageStatus.ACCEPTED)
        self.assertEqual(
            self.event.calls[0].chain,
            [("nodes", "bot", (("plain", "one"), ("plain", "two")))],
        )
        self.assertEqual(self.event.calls[1].chain, [("video", b"sample")])

    async def test_image_budget_counts_all_frames_in_forwarded_entries(self):
        from io import BytesIO

        from PIL import Image

        self.event.get_self_id = lambda: "bot"
        self.event.get_platform_name = lambda: "aiocqhttp"
        self.ingress = self.receiver.make(self.event)
        self.port._image_factory = lambda raw: raw

        def animation(count):
            out = BytesIO()
            images = [Image.new("RGB", (2, 1), (i, 0, 0)) for i in range(count)]
            images[0].save(
                out, "GIF", save_all=True, append_images=images[1:], optimize=False
            )
            return out.getvalue()

        small = animation(2)
        large = animation(129)
        with self.assertRaises(ValueError):
            await self.prepare(
                reply(ReplyPart("forward", (ReplyPart("image", large),)))
            )
        self.assertFalse(self.event.calls)
        prepared = await self.prepare(reply(ReplyPart("image", small)))
        self.assertIs((await prepared.dispatch()).status, MessageStatus.ACCEPTED)
        self.assertEqual(self.event.calls[0].chain, [small])

    async def test_invalid_later_image_rejects_all_frames_before_send(self):
        payload = CommandReply(
            (
                (text(),),
                (ReplyPart("file", b"data", "f"),),
                (ReplyPart("image", b"bad"),),
            )
        )
        with self.assertRaises((OSError, ValueError)):
            await self.prepare(payload)
        self.assertFalse(self.event.calls)

    async def test_unconfirmed_and_partially_failed_sends_do_not_replay(self):
        for decisions, status, count, complete in (
            ((False,), MessageStatus.FAILED, 1, False),
            ((True, False), MessageStatus.UNKNOWN, 2, False),
            ((None, True), MessageStatus.UNKNOWN, 2, True),
            ((None, None), MessageStatus.UNKNOWN, 2, True),
            ((None, False), MessageStatus.UNKNOWN, 2, False),
            ((None, "bad"), MessageStatus.UNKNOWN, 2, False),
        ):
            with self.subTest(decisions=decisions):
                calls = []

                async def send(chain):
                    calls.append(chain)
                    return decisions[len(calls) - 1]

                self.event = _Event()
                self.event.get_message_type = lambda: "GroupMessage"
                self.event.send = send
                self.ingress = self.receiver.make(self.event)
                prepared = await self.prepare(CommandReply(((text(),), (text(),))))
                receipt = await prepared.dispatch()
                self.assertIs(receipt.status, status)
                self.assertIs(receipt.dispatched_without_ack, complete)
                self.assertIs(
                    (await (await self.prepare(reply(text()))).dispatch()).status,
                    MessageStatus.UNKNOWN,
                )
                self.assertEqual(len(calls), count)

    async def test_route_change_and_generation_retirement_between_frames(self):
        bad_route = replace(self.target.conversation, delivery_route="other")
        with self.assertRaises(ValueError):
            await self.port.prepare_reply(
                self.ingress,
                replace(self.target, conversation=bad_route),
                reply(text()),
            )
        prepared = await self.prepare(reply(text()))
        self.event.message_obj.message_id = "changed"
        self.assertIs((await prepared.dispatch()).status, MessageStatus.UNKNOWN)
        self.assertFalse(self.event.calls)
        self.event.message_obj.message_id = "original"

        def require_active():
            if self.event.calls:
                raise PermissionError("retired")

        prepared = await self.prepare(CommandReply(((text(),), (text(),))))
        partial = await prepared.dispatch(require_active=require_active)
        self.assertIs(partial.status, MessageStatus.UNKNOWN)
        self.assertFalse(partial.dispatched_without_ack)
        self.assertEqual(len(self.event.calls), 1)

    async def test_prompt_and_final_markers_are_monotonic(self):
        for index, expected in (
            (1, MessageStatus.ACCEPTED),
            (1, MessageStatus.UNKNOWN),
            (2, MessageStatus.ACCEPTED),
            (None, MessageStatus.ACCEPTED),
            (3, MessageStatus.UNKNOWN),
        ):
            prepared = await self.prepare(reply(text()), index)
            self.assertIs((await prepared.dispatch()).status, expected)
        self.assertEqual(len(self.event.calls), 3)

    async def test_cancellation_closes_staging_after_thread_finishes(self):
        import threading

        from ygl_test_subject.adapters.astrbot import command_reply

        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        paths = []
        real_stage = command_reply._stage

        def blocked(payload):
            staged = real_stage(payload)
            paths.extend(Path(value) for value in staged[1].values())
            loop.call_soon_threadsafe(entered.set)
            release.wait(3)
            return staged

        with patch.object(command_reply, "_stage", blocked):
            task = asyncio.create_task(
                self.prepare(reply(ReplyPart("file", b"sample", "f")))
            )
            try:
                await asyncio.wait_for(entered.wait(), 3)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            finally:
                release.set()
            self.assertEqual(len(paths), 1)
            async with asyncio.timeout(3):
                while paths[0].exists():
                    await asyncio.sleep(0.01)
        self.assertFalse(self.event.calls)

    async def test_read_only_sealed_inline_attachments_never_invoke_file_getter(self):
        class File:
            name = "test.txt"
            file_ = "base64://aGk="

            @property
            def file(self):
                raise AssertionError("must not trigger a download")

        types = SimpleNamespace(
            File=File,
            **{
                name: type(name, (), {})
                for name in (
                    "Record",
                    "Image",
                    "Video",
                    "At",
                    "AtAll",
                    "Reply",
                    "Plain",
                )
            },
        )
        part = File()
        self.event.get_messages = lambda: [part]
        with patch.dict(sys.modules, {"astrbot.api.message_components": types}):
            ingress = self.receiver.make(self.event)
            self.assertEqual(
                await self.port.read_input(ingress),
                CommandInput(
                    (MessageAttachment("file", b"hi", "test.txt"),), "original"
                ),
            )
            part.file_ = "https://example.invalid/file"
            with self.assertRaises(AccessDenied):
                await self.port.read_input(ingress)
            with self.assertRaises(ServiceUnavailable):
                await self.port.read_input(self.receiver.make(self.event))

    async def test_group_role_requires_bound_platform_membership_and_is_revalidated(
        self,
    ):
        class Group:
            group_id = "conversation"
            group_owner = "other"
            group_admins = ["user"]

        self.event.role = "admin"
        self.assertIsNone((await self.port.read_input(self.ingress)).group_role)
        self.event.message_obj.group = group = Group()
        self.event.message_obj.sender = SimpleNamespace(
            user_id="user", nickname="friend"
        )
        with patch.dict(
            sys.modules,
            {"astrbot.core.platform.astrbot_message": SimpleNamespace(Group=Group)},
        ):
            ingress = self.receiver.make(self.event)
            result = await self.port.read_input(ingress)
            self.assertEqual(
                (result.group_role, result.sender_name), ("admin", "friend")
            )
            group.group_admins = []
            with self.assertRaises(AccessDenied):
                await self.port.read_input(ingress)
            group.group_owner = "user"
            self.assertEqual(
                (await self.port.read_input(self.receiver.make(self.event))).group_role,
                "owner",
            )
            group.group_id = "other"
            self.assertIsNone(
                (await self.port.read_input(self.receiver.make(self.event))).group_role
            )
            self.event.get_message_type = lambda: "FriendMessage"
            group.group_id = "conversation"
            self.assertIsNone(
                (await self.port.read_input(self.receiver.make(self.event))).group_role
            )

    def test_upload_reader_confines_regular_files_and_checks_size(self):
        with tempfile.TemporaryDirectory() as temp:
            parent = Path(temp).resolve()
            root = parent / "attachments"
            root.mkdir()
            path = root / "upload"
            path.write_bytes(b"contents")
            self.assertEqual(_upload(path, root, 8), b"contents")
            with self.assertRaises(AccessDenied):
                _upload(path, root, 7)
            outside = parent / "outside"
            outside.write_bytes(b"outside")
            with self.assertRaises(AccessDenied):
                _upload(outside, root, 8)
            alias = root / "alias"
            alias.hardlink_to(outside)
            with self.assertRaises(AccessDenied):
                _upload(alias, root, 8)
