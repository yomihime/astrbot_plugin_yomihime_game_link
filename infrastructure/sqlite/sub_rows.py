"""Shared SQLite row codecs, lease fences and writes within a caller-owned transaction."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import fields, is_dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

from ...core.contracts.subscriptions import (
    ActiveDigestSchedule,
    DeliveryAttempt,
    DeliveryEvent,
    DeliveryEventCursor,
    DeliveryState,
    DigestEnvelope,
    DigestEnvelopeState,
    DigestMemberAssociation,
    DigestMemberDisposition,
    DigestMemberReceipt,
    DigestRouteCandidate,
    DigestRouteCursor,
    DigestWindow,
    DigestWindowSelector,
    DueCollectionJob,
    DueJobCursor,
    ObservationCursor,
    ObservationEvaluationCommit,
    SubscriptionEvaluationCommit,
    SubscriptionEvaluationSnapshot,
    SubscriptionJobAssociation,
    SubscriptionRecord,
    SubscriptionStatus,
)
from ...core.contracts.validation_boundary import validate_contract
from ...core.contracts.version import CONTRACT_VERSION
from ...core.ports import (
    CollectionRunRequest,
    SubscriptionFence,
    SubscriptionGateBinding,
    UniqueConstraintViolation,
)
from ...yomihime_game_link_sdk.display import (
    CommandsBlock,
    DigestMember,
    DisplayDocument,
    FieldsBlock,
    GridItem,
    ImageBlock,
    ItemGridBlock,
    Link,
    LinksBlock,
    MetricsBlock,
    MoneyValue,
    NumberValue,
    Privacy,
    SeriesBlock,
    TableBlock,
    TextBlock,
    TimeValue,
    UnknownBlock,
)
from ...yomihime_game_link_sdk.storage import GrantReference, OwnerScope, OwnershipKind
from ...yomihime_game_link_sdk.subscriptions import (
    CollectionKey,
    CommentaryRequest,
    ConversationKind,
    ConversationRef,
    DigestScheduleProfile,
    DstFoldPolicy,
    DstGapPolicy,
    EvaluationState,
    NormalizedInput,
    Observation,
    ObservationCompleteness,
    PublicEventContribution,
)
from .database import SQLiteDatabase, SQLiteUnitOfWork

StoredDateTime = datetime


_DATACLASSES = {
    cls.__name__: cls
    for cls in (
        CollectionKey,
        CommentaryRequest,
        PublicEventContribution,
        ActiveDigestSchedule,
        NormalizedInput,
        OwnerScope,
        GrantReference,
        ConversationRef,
        SubscriptionRecord,
        SubscriptionJobAssociation,
        DigestMember,
        DigestWindow,
        DigestWindowSelector,
        DigestRouteCandidate,
        DigestRouteCursor,
        DigestScheduleProfile,
        DeliveryEventCursor,
        DueJobCursor,
        DueCollectionJob,
        DigestMemberAssociation,
        DigestMemberReceipt,
        DigestEnvelope,
        DeliveryAttempt,
        DeliveryEvent,
        EvaluationState,
        Observation,
        ObservationCursor,
        ObservationEvaluationCommit,
        SubscriptionEvaluationCommit,
        SubscriptionEvaluationSnapshot,
        DisplayDocument,
        TextBlock,
        FieldsBlock,
        MetricsBlock,
        TableBlock,
        ItemGridBlock,
        GridItem,
        ImageBlock,
        SeriesBlock,
        LinksBlock,
        CommandsBlock,
        Link,
        UnknownBlock,
        NumberValue,
        MoneyValue,
        TimeValue,
    )
}
_ENUMS = {
    cls.__name__: cls
    for cls in (
        OwnershipKind,
        ConversationKind,
        SubscriptionStatus,
        ObservationCompleteness,
        DstFoldPolicy,
        DstGapPolicy,
        DigestMemberDisposition,
        DigestEnvelopeState,
        DeliveryState,
        Privacy,
    )
}


def _encode(value: Any) -> Any:
    from ...core.contracts.cards import encode_card
    from ...yomihime_game_link_sdk.cards import Document as CardDocument

    if type(value) is CardDocument:
        return {"$type": "cards.Document.v1", "fields": encode_card(value)}
    if isinstance(value, Enum):
        return {"$enum": type(value).__name__, "value": value.value}
    if isinstance(value, datetime):
        return {"$datetime": value.isoformat()}
    if isinstance(value, date):
        return {"$date": value.isoformat()}
    if isinstance(value, Decimal):
        return {"$decimal": str(value)}
    if is_dataclass(value):
        return {
            "$type": type(value).__name__,
            "fields": {
                item.name: _encode(getattr(value, item.name))
                for item in fields(value)
                if item.init
                and not (
                    type(value) is DisplayDocument
                    and item.name == "card"
                    and value.card is None
                )
            },
        }
    if isinstance(value, Mapping):
        return {str(key): _encode(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_encode(item) for item in value]
    if value is None or type(value) in (str, int, float, bool):
        return value
    raise TypeError("value cannot be stored as B04 JSON")


def _decode(value: Any) -> Any:
    if isinstance(value, list):
        return tuple(_decode(item) for item in value)
    if isinstance(value, dict):
        if "$enum" in value:
            return _ENUMS[value["$enum"]](value["value"])
        if "$datetime" in value:
            return StoredDateTime.fromisoformat(value["$datetime"])
        if "$date" in value:
            return date.fromisoformat(value["$date"])
        if "$decimal" in value:
            return Decimal(value["$decimal"])
        if "$type" in value:
            if value["$type"] == "cards.Document.v1":
                from ...core.contracts.cards import decode_card

                if set(value) != {"$type", "fields"}:
                    raise ValueError("invalid stored card wrapper")
                return decode_card(value["fields"])
            cls = _DATACLASSES[value["$type"]]
            stored_fields = value["fields"]
            if cls is DisplayDocument:
                # Only the frozen 1.7 document shape is wire-compatible with
                # 1.8. Reconstruct current DTOs here, leaving public SDK and
                # renderer version checks strict and persisted bytes untouched.
                version = stored_fields["schema_version"]
                if version == "1.7.0" and CONTRACT_VERSION == "1.8.0":
                    if set(stored_fields) != {
                        "title",
                        "subject",
                        "ordered_blocks",
                        "sources",
                        "timestamps",
                        "privacy",
                        "schema_version",
                    }:
                        raise ValueError("invalid stored 1.7 display shape")
                    stored_fields = {
                        **stored_fields,
                        "schema_version": CONTRACT_VERSION,
                    }
            return validate_contract(
                cls(**{key: _decode(item) for key, item in stored_fields.items()})
            )
        return {key: _decode(item) for key, item in value.items()}
    return value


def dump_row(value: Any) -> str:
    return json.dumps(
        _encode(value),
        ensure_ascii=False,
        sort_keys=True,
        allow_nan=False,
        separators=(",", ":"),
    )


def load_row(value: str) -> Any:
    try:
        return _decode(json.loads(value))
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        raise ValueError("stored B04 record is invalid") from None


def key_json(key: CollectionKey) -> str:
    validate_contract(key)
    return dump_row(key)


def job_key(key: CollectionKey) -> str:
    validate_contract(key)
    return hashlib.sha256(key_json(key).encode("utf-8")).hexdigest()


def route_key(recipient: object) -> str:
    return hashlib.sha256(dump_row(recipient).encode("utf-8")).hexdigest()


def public_event_retired(unit, event, module_id):
    if event.public_contribution is None:
        return False
    return (
        unit.execute(
            "SELECT 1 FROM b04_public_event_identity i JOIN b04_retired_public_events r "
            "ON r.window_id=i.window_id AND r.recipient_key=? WHERE i.business_key=?",
            (
                route_key(event.recipient),
                dump_row((module_id, event.recipient, event.event_key)),
            ),
        ).fetchone()
        is not None
    )


def iso_time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def suppress_public_event(unit, window_id, event, reason, when):
    key = (
        event.event_key,
        event.event_version,
        event.subscription_id,
        event.subscription_revision,
    )
    unit.execute(
        "INSERT OR IGNORE INTO b04_public_event_suppressed VALUES (?,?,?,?,?,?,?)",
        (
            window_id,
            event.subscription_id,
            event.subscription_revision,
            event.event_key,
            event.event_version,
            reason,
            iso_time(when),
        ),
    )
    # Both callers provide the original pending snapshot, not a receipt.
    cancelled = replace(event, state=DeliveryState.CANCELLED)
    unit.execute(
        "UPDATE b04_delivery_events SET state='cancelled',retry_at=NULL,event_json=? WHERE event_key=? AND event_version=? AND subscription_id=? AND subscription_revision=?",
        (dump_row(cancelled), *key),
    )


def utc_instant(value: datetime, field: str) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValueError(f"{field} must be a UTC instant")
    if value.utcoffset().total_seconds() != 0:
        raise ValueError(f"{field} must be a UTC instant")
    return value.astimezone(UTC)


class StaleEvaluationCommit(Exception):
    """Internal rollback signal for a commit that lost a revision race."""


def _db(value: SQLiteDatabase | str | Path) -> SQLiteDatabase:
    if isinstance(value, SQLiteDatabase):
        return value
    if isinstance(value, (str, Path)):
        return SQLiteDatabase(value)
    raise TypeError("database must be a SQLiteDatabase or path")


class Repository:
    def __init__(
        self,
        database: SQLiteDatabase | str | Path,
        *,
        subscription_gate_bindings: Mapping[str, SubscriptionGateBinding] | None = None,
    ) -> None:
        self.database = _db(database)
        bindings = dict(subscription_gate_bindings or {})
        if any(
            type(value) is not SubscriptionGateBinding or key != value.target.module_id
            for key, value in bindings.items()
        ):
            raise ValueError("subscription gate binding map is invalid")
        self._subscription_gate_bindings = MappingProxyType(bindings)


def row_fence(row: sqlite3.Row | None) -> SubscriptionFence | None:
    if row is None:
        return None
    try:
        return SubscriptionFence(row["gate_revision"], row["intent_revision"])
    except (TypeError, ValueError):
        return None


def read_subscription_admission(
    unit: SQLiteUnitOfWork, binding: SubscriptionGateBinding | None
) -> tuple[SubscriptionFence, datetime] | None:
    """Read only the exact ordinary gate and intent in the caller's transaction."""
    if binding is None:
        return None
    if (
        binding.declared
        and unit.execute(
            "SELECT 1 FROM b04_declared_subscription_gate_registrations WHERE principal_id=? AND module_id=? AND field=?",
            (binding.target.principal_id, binding.target.module_id, binding.field),
        ).fetchone()
        is None
    ):
        return None
    if not binding.declared:
        phase = unit.execute(
            "SELECT phase FROM subscription_gate_bootstrap WHERE singleton=1"
        ).fetchone()
        if phase is None or phase[0] != "complete":
            return None
    marker_table = (
        "b04_declared_subscription_gates"
        if binding.declared
        else "subscription_gate_initializations"
    )
    marker = unit.execute(
        f"SELECT 1 FROM {marker_table} WHERE principal_id=? AND module_id=? AND field=?",
        (binding.target.principal_id, binding.target.module_id, binding.field),
    ).fetchone()
    gate = unit.execute(
        "SELECT value_json,revision,subscription_transition_at FROM config_entries WHERE principal_id=? AND module_id=? AND field=?",
        (binding.target.principal_id, binding.target.module_id, binding.field),
    ).fetchone()
    intent = unit.execute(
        "SELECT desired_enabled,intent_revision,updated_at FROM module_runtime_intents WHERE package_id=? AND module_id=?",
        (binding.package_id, binding.module_id),
    ).fetchone()
    if marker is None or gate is None or intent is None:
        return None
    try:
        if (
            json.loads(gate["value_json"]) is not True
            or type(intent["desired_enabled"]) is not int
            or intent["desired_enabled"] != 1
        ):
            return None
        gate_cutoff = utc_instant(
            StoredDateTime.fromisoformat(gate["subscription_transition_at"]),
            "gate cutoff",
        )
        intent_cutoff = utc_instant(
            StoredDateTime.fromisoformat(intent["updated_at"]), "intent cutoff"
        )
        return (
            SubscriptionFence(gate["revision"], intent["intent_revision"]),
            max(gate_cutoff, intent_cutoff),
        )
    except (TypeError, ValueError, OverflowError):
        return None


def read_subscription_fence(
    unit: SQLiteUnitOfWork, binding: SubscriptionGateBinding | None
) -> SubscriptionFence | None:
    admission = read_subscription_admission(unit, binding)
    return None if admission is None else admission[0]


def scope_values(
    record: SubscriptionRecord,
) -> tuple[str, str | None, str | None, int | None]:
    scope = record.collection_key.scope
    grant = scope.grant
    return (
        scope.kind.value,
        scope.user_id,
        None if grant is None else grant.grant_id,
        None if grant is None else grant.revision,
    )


def put_job(
    unit: SQLiteUnitOfWork,
    key: CollectionKey,
    initial_run: CollectionRunRequest | None = None,
) -> str:
    validate_contract(key)
    if initial_run is not None:
        if not isinstance(initial_run, CollectionRunRequest):
            raise TypeError("initial_run must be a CollectionRunRequest")
        initial_run.__post_init__()
        if initial_run.key != key:
            raise ValueError("initial_run must match the collection key")
    identity = job_key(key)
    scope = key.scope
    grant = scope.grant
    unit.execute(
        "INSERT OR IGNORE INTO b04_collection_jobs(job_key,key_json,scope_kind,owner_id,grant_id,grant_revision,due_at,cadence_seconds,config_revision,module_epoch,registry_revision) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            identity,
            key_json(key),
            scope.kind.value,
            scope.user_id,
            None if grant is None else grant.grant_id,
            None if grant is None else grant.revision,
            None if initial_run is None else iso_time(initial_run.due_at),
            None if initial_run is None else initial_run.cadence_seconds,
            None if initial_run is None else initial_run.config_revision,
            None if initial_run is None else initial_run.module_epoch,
            None if initial_run is None else initial_run.registry_revision,
        ),
    )
    row = unit.execute(
        "SELECT key_json,due_at,cadence_seconds,config_revision,module_epoch,registry_revision,lease_token,lease_expires_at FROM b04_collection_jobs WHERE job_key=?",
        (identity,),
    ).fetchone()
    if row is None or row[0] != key_json(key):
        raise ValueError("collection key digest collision")
    if initial_run is not None:
        schedule = tuple(
            row[name]
            for name in (
                "due_at",
                "cadence_seconds",
                "config_revision",
                "module_epoch",
                "registry_revision",
            )
        )
        if all(value is None for value in schedule):
            if row["lease_token"] is not None or row["lease_expires_at"] is not None:
                raise ValueError("unarmed collection job cannot retain a lease")
            cursor = unit.execute(
                "UPDATE b04_collection_jobs SET due_at=?,cadence_seconds=?,config_revision=?,module_epoch=?,registry_revision=? WHERE job_key=? AND due_at IS NULL AND cadence_seconds IS NULL AND config_revision IS NULL AND module_epoch IS NULL AND registry_revision IS NULL AND lease_token IS NULL AND lease_expires_at IS NULL",
                (
                    iso_time(initial_run.due_at),
                    initial_run.cadence_seconds,
                    initial_run.config_revision,
                    initial_run.module_epoch,
                    initial_run.registry_revision,
                    identity,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError("collection job schedule changed during arm")
        elif any(value is None for value in schedule):
            raise ValueError("collection job schedule is incomplete")
    return identity


def record_row(unit: SQLiteUnitOfWork, record: SubscriptionRecord) -> None:
    scope_kind, scope_user, grant_id, grant_revision = scope_values(record)
    unit.execute(
        "INSERT INTO b04_subscriptions(subscription_id,revision,owner_id,scope_kind,scope_user,grant_id,grant_revision,status,record_json) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            record.subscription_id,
            record.revision,
            record.owner_id,
            scope_kind,
            scope_user,
            grant_id,
            grant_revision,
            record.status.value,
            dump_row(record),
        ),
    )


def read_record(row: sqlite3.Row | None) -> SubscriptionRecord | None:
    return None if row is None else load_row(row["record_json"])


def read_event(row: sqlite3.Row | None) -> DeliveryEvent | None:
    return None if row is None else load_row(row["event_json"])


def upsert_event(
    unit: SQLiteUnitOfWork,
    event: DeliveryEvent,
    *,
    fence: SubscriptionFence | None = None,
) -> DeliveryEvent:
    if fence is not None:
        old = unit.execute(
            "SELECT gate_revision,intent_revision FROM b04_delivery_events WHERE event_key=? AND event_version=? AND subscription_id=? AND subscription_revision=?",
            (
                event.event_key,
                event.event_version,
                event.subscription_id,
                event.subscription_revision,
            ),
        ).fetchone()
        if old is not None and row_fence(old) != fence:
            raise StaleEvaluationCommit
    try:
        unit.execute(
            "INSERT INTO b04_delivery_events(event_key,event_version,subscription_id,subscription_revision,owner_id,grant_id,grant_revision,idempotency_key,state,attempt_number,retry_at,event_json,gate_revision,intent_revision) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                event.event_key,
                event.event_version,
                event.subscription_id,
                event.subscription_revision,
                event.owner_id,
                None if event.grant is None else event.grant.grant_id,
                None if event.grant is None else event.grant.revision,
                event.idempotency_key,
                event.state.value,
                0 if event.attempt is None else event.attempt.attempt_number,
                None if event.retry_at is None else iso_time(event.retry_at),
                dump_row(event),
                None if fence is None else fence.gate_revision,
                None if fence is None else fence.intent_revision,
            ),
        )
    except Exception as exc:
        if isinstance(exc, UniqueConstraintViolation):
            raise
        row = unit.execute(
            "SELECT event_json,gate_revision,intent_revision FROM b04_delivery_events WHERE event_key=? AND event_version=? AND subscription_id=? AND subscription_revision=?",
            (
                event.event_key,
                event.event_version,
                event.subscription_id,
                event.subscription_revision,
            ),
        ).fetchone()
        existing = read_event(row)
        if row is not None and fence is not None and row_fence(row) != fence:
            raise StaleEvaluationCommit from None
        if existing == event:
            return existing
        raise
    if event.attempt is not None:
        unit.execute(
            "INSERT INTO b04_delivery_attempts(event_key,event_version,subscription_id,subscription_revision,attempt_number,state,attempt_json) VALUES (?,?,?,?,?,?,?)",
            (
                event.event_key,
                event.event_version,
                event.subscription_id,
                event.subscription_revision,
                event.attempt.attempt_number,
                event.attempt.state.value,
                dump_row(event.attempt),
            ),
        )
    return event


def insert_digest_member(
    unit: SQLiteUnitOfWork, association: DigestMemberAssociation
) -> None:
    recipient_key = route_key(association.recipient)
    member = association.member
    unit.execute(
        "INSERT INTO b04_digest_members VALUES (?,?,?,?,?,?,?)",
        (
            association.window_id,
            recipient_key,
            member.subscription_id,
            member.subscription_revision,
            member.event_key,
            member.event_version,
            dump_row(association),
        ),
    )


def envelope_values(envelope: DigestEnvelope) -> tuple[object, ...]:
    return (
        envelope.envelope_id,
        envelope.window_id,
        route_key(envelope.recipient),
        envelope.state.value,
        envelope.revision,
        envelope.claim_token,
        None if envelope.claimed_at is None else iso_time(envelope.claimed_at),
        None
        if envelope.claim_expires_at is None
        else iso_time(envelope.claim_expires_at),
        None if envelope.retry_at is None else iso_time(envelope.retry_at),
        dump_row(envelope),
    )


def read_envelope(row: sqlite3.Row | None) -> DigestEnvelope | None:
    return None if row is None else load_row(row["envelope_json"])


def save_envelope(
    unit: SQLiteUnitOfWork,
    envelope: DigestEnvelope,
    *,
    expected_revision: int | None = None,
) -> bool:
    if expected_revision is None:
        unit.execute(
            "INSERT INTO b04_digest_envelopes VALUES (?,?,?,?,?,?,?,?,?,?)",
            envelope_values(envelope),
        )
        return True
    values = envelope_values(envelope)
    cursor = unit.execute(
        "UPDATE b04_digest_envelopes SET window_id=?,recipient_key=?,state=?,revision=?,claim_token=?,claimed_at=?,claim_expires_at=?,retry_at=?,envelope_json=? WHERE envelope_id=? AND revision=?",
        (*values[1:], values[0], expected_revision),
    )
    return cursor.rowcount == 1
