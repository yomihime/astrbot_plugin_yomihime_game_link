"""Prepare delivery content without claiming, sending or finalizing an envelope."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
from dataclasses import replace

from ..core.contracts.subscriptions import (
    DigestMemberDisposition,
)
from ..core.contracts.validation_boundary import validate_contract
from ..yomihime_game_link_sdk.display import (
    DisplayOutput,
    Privacy,
    TextBlock,
)
from ..yomihime_game_link_sdk.storage import OwnershipKind
from ..yomihime_game_link_sdk.subscriptions import (
    ComposedPublicEvent,
)


def public_text_fallback(document, *, screenshot_available=False):
    """Keep a valid public event when an optional renderer fails."""
    from ..presentation.official_webpage import requested_url

    url = requested_url(document)
    if url is not None:
        parts = [document.title]
        if document.subject:
            parts.append(document.subject)
        parts.extend(
            block.text for block in document.ordered_blocks if type(block) is TextBlock
        )
        parts.append(f"官方原文: {url}")
        text = "\n".join(parts)
        if not screenshot_available:
            text += "\n网页截图暂不可用，请查看原文。"
        if len(text) > 8192:
            raise ValueError("public event text fallback exceeds bounds")
        return validate_contract(DisplayOutput(text))
    blocks = [
        block.text for block in document.ordered_blocks if type(block) is TextBlock
    ]
    if not blocks or document.privacy is not Privacy.PUBLIC:
        raise ValueError("public event has no deterministic text fallback")
    text = "排版不可用，以下为文字战报：\n" + document.title + "\n" + "\n".join(blocks)
    if len(text) > 8192:
        raise ValueError("public event text fallback exceeds bounds")
    return validate_contract(DisplayOutput(text))


async def compose_public_event(window_id, candidates, *, registry, windows, commentary):
    """Compose only this claimed recipient's surviving public contributions."""
    records = [check.record for _, _, check in candidates]
    events = [event for _, event, _ in candidates]
    first = events[0]
    if any(
        record is None or record.collection_key.scope.kind is not OwnershipKind.PUBLIC
        for record in records
    ):
        raise ValueError("aggregate members must have public observation scope")
    if any(
        event.recipient != first.recipient
        or event.event_key != first.event_key
        or event.grant is not None
        or event.display_data.privacy is not Privacy.PUBLIC
        or event.public_contribution is None
        for event in events
    ):
        raise ValueError("aggregate scope mismatch")
    module_id = records[0].module_id
    composer_id = first.public_contribution.composer_id
    if any(record.module_id != module_id for record in records) or any(
        event.public_contribution.composer_id != composer_id for event in events
    ):
        raise ValueError("aggregate module or composer mismatch")
    module = registry.snapshot().module(module_id)
    composer = module.handlers.event_composers.get(composer_id)
    if composer is None:
        raise ValueError("aggregate composer unavailable")
    contributions = {}
    for event in events:
        contribution = event.public_contribution
        if (
            contribution.contribution_key in contributions
            and contributions[contribution.contribution_key] != contribution
        ):
            raise ValueError("contradictory aggregate data")
        contributions[contribution.contribution_key] = contribution
    composed = composer.compose(
        tuple(contributions[key] for key in sorted(contributions))
    )
    if inspect.isawaitable(composed):
        if inspect.iscoroutine(composed):
            composed.close()
        raise ValueError("public event composition must be synchronous")
    if type(composed) is not ComposedPublicEvent:
        raise ValueError("invalid public event composition")
    validate_contract(composed)
    document = composed.display_data
    request = composed.commentary
    identities = tuple(sorted(event.idempotency_key for event in events))
    return await apply_commentary(
        document,
        request,
        repr((window_id, identities)),
        windows=windows,
        commentary=commentary,
    )


async def apply_commentary(document, request, identity, *, windows, commentary):
    if request is None or commentary is None:
        return document
    key = hashlib.sha256(
        repr(
            (
                identity,
                request.template_id,
                request.template_version,
                request.prompt,
            )
        ).encode("utf-8")
    ).hexdigest()
    begin, text = await windows.begin_commentary(key)
    if begin:
        try:
            async with asyncio.timeout(request.timeout_seconds):
                text = await commentary.generate(request)
            if (
                type(text) is not str
                or not text.strip()
                or len(text) > request.max_output_chars
            ):
                text = None
        except asyncio.CancelledError:
            # The STARTED row prevents a restart from spending this attempt again.
            raise
        except Exception:
            text = None
        await windows.complete_commentary(key, text)
    if text:
        document = replace(
            document,
            ordered_blocks=(
                *document.ordered_blocks,
                TextBlock("模型短评：" + text),
            ),
        )
    return document


def disposition(code: str | None) -> DigestMemberDisposition:
    if code == "subscription_cancelled":
        return DigestMemberDisposition.CANCELLED
    if code == "subscription_revision_changed":
        return DigestMemberDisposition.STALE_REVISION
    if code in ("grant_unavailable", "route_unavailable", "privacy_rejected"):
        return DigestMemberDisposition.UNAUTHORIZED
    return DigestMemberDisposition.MODULE_UNAVAILABLE
