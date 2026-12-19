"""Stable capability result and model-fact contracts."""

from __future__ import annotations

import ntpath
import re
from datetime import datetime
from math import isfinite
from pathlib import PureWindowsPath
from types import MappingProxyType
from typing import Mapping

from ...yomihime_game_link_sdk.display import DisplayDocument as DisplayDocument
from ...yomihime_game_link_sdk.display import Privacy as Privacy
from ...yomihime_game_link_sdk.display import TimeValue as TimeValue
from ...yomihime_game_link_sdk.results import AnalysisRequest as AnalysisRequest
from ...yomihime_game_link_sdk.results import CapabilityResult as CapabilityResult
from ...yomihime_game_link_sdk.results import CommandReply as CommandReply
from ...yomihime_game_link_sdk.results import ErrorCode as ErrorCode
from ...yomihime_game_link_sdk.results import ErrorDetail as ErrorDetail
from ...yomihime_game_link_sdk.results import FactDocument as FactDocument
from ...yomihime_game_link_sdk.results import ReplyPart as ReplyPart
from ...yomihime_game_link_sdk.results import ResultStatus as ResultStatus
from .display import _text as _text
from .display import _valid_value as _valid_value
from .validation_boundary import validate_contract
from .version import CONTRACT_VERSION as CONTRACT_VERSION


def check_ErrorDetail(self) -> None:
    if isinstance(self.code, str):
        object.__setattr__(self, "code", validate_contract(ErrorCode(self.code)))
    elif not isinstance(self.code, ErrorCode):
        raise TypeError("code must be ErrorCode")
    _text(self.message, "error message")
    if self.retry_after_seconds is not None and (
        type(self.retry_after_seconds) is not int
        or not 0 <= self.retry_after_seconds <= 86400
    ):
        raise ValueError("retry hint must be bounded whole seconds")


def _valid_fact_value(value):
    """Facts add finite JSON floats; display typed values keep their own domain."""
    if type(value) is float:
        if not isfinite(value):
            raise ValueError("fact numbers must be finite")
        return value
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise TypeError("fact mapping keys must be text")
        return MappingProxyType(
            {key: _valid_fact_value(child) for key, child in value.items()}
        )
    if isinstance(value, (tuple, list)):
        return tuple(_valid_fact_value(child) for child in value)
    return _valid_value(value)


def check_FactDocument(self) -> None:
    if self.schema_version != "1.8.0":
        raise ValueError("unsupported fact contract version")
    if not isinstance(self.facts, Mapping):
        raise TypeError("facts must be a mapping")
    object.__setattr__(self, "facts", _valid_fact_value(self.facts))
    object.__setattr__(
        self, "sources", tuple((_text(x, "source") for x in self.sources))
    )


def check_AnalysisRequest(self) -> None:
    for name in ("template_id", "focus_key"):
        value = getattr(self, name)
        if (
            type(value) is not str
            or not 1 <= len(value) <= 256
            or any(ord(c) < 32 for c in value)
        ):
            raise ValueError("invalid analysis identity")
    if type(self.template_version) is not int or self.template_version < 1:
        raise ValueError("invalid analysis template version")
    if type(self.instructions) is not str or not 1 <= len(self.instructions) <= 4096:
        raise ValueError("analysis instructions exceed budget")
    if (
        type(self.timeout_seconds) not in (int, float)
        or not isfinite(self.timeout_seconds)
        or not 0 < self.timeout_seconds <= 60
    ):
        raise ValueError("analysis timeout exceeds budget")
    if (
        type(self.max_output_chars) is not int
        or not 128 <= self.max_output_chars <= 12000
    ):
        raise ValueError("analysis output exceeds budget")


_PRIVATE_HANDLE = re.compile(rb"ygl[scl]1_[0-9a-f]{64}")


def check_ReplyPart(self) -> None:
    kind, data, name = self.kind, self.data, self.name
    if type(kind) is not str or (name is not None and kind != "file"):
        raise ValueError("invalid command part")
    if kind in ("mention_sender", "quote_command"):
        if data is not None:
            raise ValueError("command references cannot select an identity")
    elif kind == "text":
        if type(data) is not str or not 0 < len(data) <= 16384 or "\0" in data:
            raise ValueError("invalid command text")
        data.encode("utf-8")
    elif kind == "forward":
        if type(data) is not tuple or not 1 <= len(data) < 32:
            raise ValueError("invalid forwarded message")
        for child in data:
            if type(child) is not ReplyPart or child.kind not in ("text", "image"):
                raise ValueError("unsupported forward content")
            if child.kind == "text" and not child.data.strip():
                raise ValueError("empty forward entry")
    elif kind in ("image", "audio", "video", "file"):
        if type(data) is not bytes or len(data) > 4 * 1024 * 1024:
            raise ValueError("invalid command bytes")
        if kind == "file":
            if (
                type(name) is not str
                or not name.isprintable()
                or name != name.strip()
                or not 0 < len(name.encode("utf-8")) <= 255
                or name.endswith(".")
                or any(c in '<>:"/\\|?*' for c in name)
                or (
                    ntpath.isreserved(name)
                    if hasattr(ntpath, "isreserved")
                    else PureWindowsPath(name).is_reserved()
                )
            ):
                raise ValueError("invalid command filename")
        elif not data:
            raise ValueError("empty command media")
    else:
        raise ValueError("unsupported command part")


def reply_parts(frame):
    """Include the forward envelope and each entry in the command budget."""
    for part in frame:
        if type(part) is not ReplyPart:
            raise TypeError("expected a command part")
        yield part
        if part.kind == "forward":
            yield from part.data


def check_CommandReply(self) -> None:
    if type(self.frames) is not tuple or not 1 <= len(self.frames) <= 32:
        raise ValueError("invalid command frames")
    total = files = count = characters = 0
    visible = bytearray()
    for frame in self.frames:
        if type(frame) is not tuple or not 1 <= len(frame) <= 32:
            raise ValueError("invalid command frame")
        content = False
        for part in reply_parts(frame):
            count += 1
            if part.kind == "text":
                characters += len(part.data)
                visible.extend(part.data.encode("utf-8"))
                content |= bool(part.data.strip())
            elif part.kind in ("file", "image", "audio", "video"):
                content = True
                total += len(part.data)
                if part.kind == "file":
                    files += len(part.data)
                    visible.extend(part.name.encode("utf-8"))
                if _PRIVATE_HANDLE.search(part.data):
                    raise ValueError("private reference in command content")
            if (
                count > 32
                or characters > 16384
                or total > 4 * 1024 * 1024
                or files > 1024 * 1024
            ):
                raise ValueError("command reply exceeds limits")
        if not content:
            raise ValueError("empty command frame")
    if _PRIVATE_HANDLE.search(visible):
        raise ValueError("private reference in command reply")


def check_CapabilityResult(self) -> None:
    if self.analysis_request is not None:
        if (
            type(self.analysis_request) is not AnalysisRequest
            or self.model_facts is None
        ):
            raise ValueError("analysis requires an exact request and public facts")
    if self.schema_version != "1.8.0":
        raise ValueError("unsupported result contract version")
    _text(self.result_id, "result_id")
    if isinstance(self.status, str):
        object.__setattr__(self, "status", validate_contract(ResultStatus(self.status)))
    elif not isinstance(self.status, ResultStatus):
        raise TypeError("status must be ResultStatus")
    if isinstance(self.privacy, str):
        object.__setattr__(self, "privacy", validate_contract(Privacy(self.privacy)))
    elif not isinstance(self.privacy, Privacy):
        raise TypeError("privacy must be Privacy")
    object.__setattr__(
        self, "provenance", tuple((_text(x, "provenance") for x in self.provenance))
    )
    timestamps = tuple(self.timestamps)
    if any(
        (
            not isinstance(x, TimeValue) or not isinstance(x.value, datetime)
            for x in timestamps
        )
    ):
        raise TypeError("result timestamps require timezone-aware TimeValue datetimes")
    object.__setattr__(self, "timestamps", timestamps)
    object.__setattr__(
        self, "warnings", tuple((_text(x, "warning") for x in self.warnings))
    )
    for name, expected in (
        ("document", DisplayDocument),
        ("model_facts", FactDocument),
        ("error", ErrorDetail),
        ("analysis_request", AnalysisRequest),
    ):
        value = getattr(self, name)
        if value is not None and (not isinstance(value, expected)):
            raise TypeError(f"{name} must be {expected.__name__}")
    if self.document is not None and self.document.privacy != self.privacy:
        raise ValueError("result and document privacy must match")
    if self.model_facts is not None and self.privacy is Privacy.PRIVATE:
        raise ValueError("private results cannot contain model facts")
    if self.command_reply is not None and (
        type(self.command_reply) is not CommandReply
        or self.status is not ResultStatus.SUCCESS
        or self.document is not None
        or self.model_facts is not None
        or self.analysis_request is not None
        or self.warnings
        or self.provenance
        or self.timestamps
    ):
        raise ValueError("command replies require an exclusive successful payload")
    if self.status is ResultStatus.HANDLED_NO_OUTPUT and (
        self.document is not None
        or self.model_facts is not None
        or self.analysis_request is not None
        or self.error is not None
        or self.warnings
        or self.provenance
        or self.timestamps
    ):
        raise ValueError("handled_no_output cannot carry a payload")
    if (
        self.status in (ResultStatus.SUCCESS, ResultStatus.PARTIAL_SUCCESS)
        and self.document is None
        and self.command_reply is None
    ):
        raise ValueError("successful results require a document or command reply")
    if self.status is ResultStatus.ERROR and self.document is not None:
        raise ValueError("error results cannot contain a document")
    if (
        self.status is ResultStatus.ERROR
        and self.model_facts is not None
        and (
            self.schema_version not in ("1.6.0", "1.7.0", "1.8.0")
            or self.model_facts.schema_version not in ("1.6.0", "1.7.0", "1.8.0")
            or self.privacy is not Privacy.PUBLIC
        )
    ):
        raise ValueError("error results cannot contain model facts")
    if self.status is ResultStatus.NEEDS_SELECTION and self.document is None:
        raise ValueError("selection results require a candidate document")
    if self.status is ResultStatus.ERROR and self.error is None:
        raise ValueError("error results require stable error detail")
    if self.status is not ResultStatus.ERROR and self.error is not None:
        raise ValueError("only error results may contain error detail")
    if self.status is ResultStatus.ERROR and self.model_facts is not None:
        from ..public_result import preflight_error_facts

        preflight_error_facts(self)
