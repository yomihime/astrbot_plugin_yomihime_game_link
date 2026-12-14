"""Delivery event claims, retries and receipt settlement."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from typing import Any

from ...core.contracts.subscriptions import (
    DeliveryAttempt,
    DeliveryEvent,
    DeliveryEventCursor,
    DeliveryState,
    DigestEnvelope,
    DigestMemberReceipt,
    SubscriptionStatus,
)
from ...core.ports import (
    RevisionConflict,
    UniqueConstraintViolation,
)
from ...yomihime_game_link_sdk.display import (
    DigestMember,
)
from . import history as delivery_history
from .database import SQLiteUnitOfWork
from .sub_rows import (
    Repository,
    StoredDateTime,
    dump_row,
    iso_time,
    load_row,
    public_event_retired,
    read_envelope,
    read_event,
    read_record,
    read_subscription_fence,
    route_key,
    row_fence,
    save_envelope,
    upsert_event,
    utc_instant,
)


def _immutable_digest_event_sql(event_alias: str) -> str:
    """Shared SQL identity check for events in immutable digest envelopes."""

    return (
        "EXISTS (SELECT 1 FROM b04_digest_members AS dm "
        "JOIN b04_digest_envelopes AS de ON de.window_id=dm.window_id "
        "AND de.recipient_key=dm.recipient_key "
        f"WHERE dm.event_key={event_alias}.event_key "
        f"AND dm.event_version={event_alias}.event_version "
        f"AND dm.subscription_id={event_alias}.subscription_id "
        f"AND dm.subscription_revision={event_alias}.subscription_revision "
        "AND de.state IN ('sending','unknown','sent'))"
    )


class SQLiteDeliveryRepository(Repository):
    async def prune_history(self, *, now: datetime) -> bool:
        """Prune one batch and report whether maintenance has more due work."""
        now = utc_instant(now, "now")

        def dump_member(key):
            event, version, subscription, revision = key
            return dump_row(DigestMember(subscription, revision, event, version))

        return await self.database.executor.run_transaction(
            lambda unit: delivery_history.prune(unit, now, dump_member),
            begin_mode="DEFERRED",
        )

    def _event_qualified(
        self, unit: SQLiteUnitOfWork, row: sqlite3.Row, event: DeliveryEvent
    ) -> bool:
        subscription_row = unit.execute(
            "SELECT record_json FROM b04_subscriptions WHERE subscription_id=?",
            (event.subscription_id,),
        ).fetchone()
        subscription = read_record(subscription_row)
        if (
            subscription is None
            or subscription.revision != event.subscription_revision
            or subscription.status is not SubscriptionStatus.ACTIVE
            or subscription.notification_mode != "instant"
            or subscription.recipient != event.recipient
            or public_event_retired(unit, event, subscription.module_id)
        ):
            return False
        current = read_subscription_fence(
            unit, self._subscription_gate_bindings.get(subscription.module_id)
        )
        return current is not None and row_fence(row) == current

    async def is_current_for_send(self, event: DeliveryEvent) -> bool:
        def _run(unit: SQLiteUnitOfWork) -> bool:
            result = self._event_for_update(
                unit,
                event.event_key,
                event.event_version,
                event.subscription_id,
                event.subscription_revision,
            )
            return (
                result is not None
                and result[1] == event
                and event.state is DeliveryState.SENDING
                and self._event_qualified(unit, result[0], event)
                and not self._has_immutable_digest_association(unit, event)
            )

        return await self.database.executor.run_read(_run)

    async def create_event(self, event: DeliveryEvent) -> DeliveryEvent:
        def _run(unit: SQLiteUnitOfWork) -> Any:
            existing = unit.execute(
                "SELECT event_json FROM b04_delivery_events WHERE event_key=? AND event_version=? AND subscription_id=? AND subscription_revision=?",
                (
                    event.event_key,
                    event.event_version,
                    event.subscription_id,
                    event.subscription_revision,
                ),
            ).fetchone()
            if existing is not None:
                value = read_event(existing)
                if value == event:
                    return value
                raise UniqueConstraintViolation("delivery-event")
            if event.public_contribution is not None:
                owner = unit.execute(
                    "SELECT json_extract(record_json,'$.fields.module_id') FROM b04_subscriptions WHERE subscription_id=?",
                    (event.subscription_id,),
                ).fetchone()
                if owner is not None and public_event_retired(unit, event, owner[0]):
                    raise UniqueConstraintViolation("delivery-event")
            upsert_event(unit, event)
            return event

        return await self.database.executor.run_transaction(
            _run, begin_mode="IMMEDIATE"
        )

    async def current_event(
        self,
        event_key: str,
        event_version: int,
        *,
        subscription_id: str,
        subscription_revision: int,
    ) -> DeliveryEvent | None:
        def _run(unit: SQLiteUnitOfWork) -> Any:
            row = unit.execute(
                "SELECT event_json FROM b04_delivery_events WHERE event_key=? AND event_version=? AND subscription_id=? AND subscription_revision=?",
                (event_key, event_version, subscription_id, subscription_revision),
            ).fetchone()
            return read_event(row)

        return await self.database.executor.run_read(_run)

    def _event_for_update(
        self,
        unit: SQLiteUnitOfWork,
        event_key: str,
        event_version: int,
        subscription_id: str,
        subscription_revision: int,
    ) -> tuple[sqlite3.Row, DeliveryEvent] | None:
        row = unit.execute(
            "SELECT rowid AS rid,* FROM b04_delivery_events WHERE event_key=? AND event_version=? AND subscription_id=? AND subscription_revision=?",
            (event_key, event_version, subscription_id, subscription_revision),
        ).fetchone()
        event = read_event(row)
        return None if event is None else (row, event)

    @staticmethod
    def _has_immutable_digest_association(
        unit: SQLiteUnitOfWork, event: DeliveryEvent
    ) -> bool:
        row = unit.execute(
            "SELECT "
            + _immutable_digest_event_sql("e")
            + " FROM b04_delivery_events AS e WHERE e.event_key=? AND "
            "e.event_version=? AND e.subscription_id=? AND e.subscription_revision=?",
            (
                event.event_key,
                event.event_version,
                event.subscription_id,
                event.subscription_revision,
            ),
        ).fetchone()
        return bool(row[0])

    async def record_attempt(
        self,
        event_key: str,
        event_version: int,
        attempt: DeliveryAttempt,
        *,
        subscription_id: str,
        subscription_revision: int,
        expected_state: DeliveryState,
        retry_at: datetime | None = None,
        completion_permit=None,
    ) -> DeliveryEvent:
        if retry_at is not None:
            retry_at = utc_instant(retry_at, "retry_at")
            if attempt.state is not DeliveryState.FAILED:
                raise ValueError("retry_at is only valid for a known FAILED attempt")

        def _run(unit: SQLiteUnitOfWork) -> Any:
            result = self._event_for_update(
                unit,
                event_key,
                event_version,
                subscription_id,
                subscription_revision,
            )
            if result is None:
                raise KeyError("delivery event does not exist")
            row, event = result
            next_attempt = (
                int(row["attempt_number"])
                if expected_state is DeliveryState.SENDING
                else int(row["attempt_number"]) + 1
            )
            if (
                event.state is not expected_state
                or attempt.idempotency_key != event.idempotency_key
                or attempt.attempt_number != next_attempt
                or expected_state is DeliveryState.SENDING
                and (
                    event.attempt is None
                    or event.attempt.state is not DeliveryState.SENDING
                    or attempt.started_at != event.attempt.started_at
                )
                or attempt.state
                not in (
                    DeliveryState.SENT,
                    DeliveryState.FAILED,
                    DeliveryState.UNKNOWN,
                    DeliveryState.CANCELLED,
                )
            ):
                raise RevisionConflict(
                    "delivery-event", int(row["attempt_number"]), attempt.attempt_number
                )
            if self._has_immutable_digest_association(unit, event) and (
                expected_state in (DeliveryState.PENDING, DeliveryState.FAILED)
                or attempt.state is DeliveryState.CANCELLED
            ):
                raise RevisionConflict(
                    "delivery-event", int(row["attempt_number"]), attempt.attempt_number
                )
            updated = DeliveryEvent(
                event.event_key,
                event.event_version,
                event.subscription_id,
                event.subscription_revision,
                event.owner_id,
                event.grant,
                event.recipient,
                event.display_data,
                event.idempotency_key,
                attempt.state,
                attempt,
                retry_at,
                public_contribution=event.public_contribution,
                commentary=event.commentary,
            )
            cursor = unit.execute(
                "UPDATE b04_delivery_events SET state=?,attempt_number=?,retry_at=?,event_json=? WHERE event_key=? AND event_version=? AND subscription_id=? AND subscription_revision=? AND state=? AND attempt_number=?",
                (
                    updated.state.value,
                    attempt.attempt_number,
                    None if retry_at is None else iso_time(retry_at),
                    dump_row(updated),
                    event.event_key,
                    event.event_version,
                    event.subscription_id,
                    event.subscription_revision,
                    expected_state.value,
                    row["attempt_number"],
                ),
            )
            if cursor.rowcount != 1:
                raise RevisionConflict(
                    "delivery-event", int(row["attempt_number"]), attempt.attempt_number
                )
            if expected_state is DeliveryState.SENDING:
                ledger = unit.execute(
                    "UPDATE b04_delivery_attempts SET state=?,attempt_json=? WHERE event_key=? AND event_version=? AND subscription_id=? AND subscription_revision=? AND attempt_number=? AND state='sending' AND attempt_json=?",
                    (
                        attempt.state.value,
                        dump_row(attempt),
                        event.event_key,
                        event.event_version,
                        event.subscription_id,
                        event.subscription_revision,
                        attempt.attempt_number,
                        dump_row(event.attempt),
                    ),
                )
                if ledger.rowcount != 1:
                    raise RevisionConflict(
                        "delivery-attempt",
                        attempt.attempt_number,
                        attempt.attempt_number,
                    )
            else:
                unit.execute(
                    "INSERT INTO b04_delivery_attempts(event_key,event_version,subscription_id,subscription_revision,attempt_number,state,attempt_json) VALUES (?,?,?,?,?,?,?)",
                    (
                        event.event_key,
                        event.event_version,
                        event.subscription_id,
                        event.subscription_revision,
                        attempt.attempt_number,
                        attempt.state.value,
                        dump_row(attempt),
                    ),
                )
            return updated

        if completion_permit is not None:
            from ...services.delivery_settlement import event_completion_identity

            if expected_state is not DeliveryState.SENDING or attempt.state not in (
                DeliveryState.SENT,
                DeliveryState.FAILED,
                DeliveryState.UNKNOWN,
            ):
                raise ValueError("completion permit permits terminal SENDING only")
            identity = event_completion_identity(
                event_key,
                event_version,
                subscription_id,
                subscription_revision,
                attempt.attempt_number,
                attempt.started_at,
                attempt.idempotency_key,
            )
            return await self.database.executor.run_delivery_completion(
                _run, permit=completion_permit, identity=identity
            )
        return await self.database.executor.run_transaction(
            _run, begin_mode="IMMEDIATE"
        )

    async def list_due_events(
        self,
        *,
        now: datetime,
        limit: int,
        after_cursor: DeliveryEventCursor | None = None,
    ) -> tuple[DeliveryEvent, ...]:
        now = utc_instant(now, "now")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be a positive integer")

        def _run(unit: SQLiteUnitOfWork) -> Any:
            sql = (
                "SELECT e.event_json FROM b04_delivery_events AS e WHERE "
                "(e.state='pending' OR (e.state='failed' AND e.retry_at IS NOT NULL AND e.retry_at<=?)) "
                "AND json_extract(e.event_json,'$.fields.public_contribution') IS NULL "
                "AND (NOT EXISTS (SELECT 1 FROM b04_subscriptions AS s "
                "WHERE s.subscription_id=e.subscription_id AND s.revision=e.subscription_revision AND s.status='active') "
                "OR EXISTS (SELECT 1 FROM b04_subscriptions AS s "
                "WHERE s.subscription_id=e.subscription_id AND s.revision=e.subscription_revision AND s.status='active' "
                "AND json_extract(s.record_json,'$.fields.notification_mode')='instant')) "
                "AND NOT " + _immutable_digest_event_sql("e")
            )
            parameters: list[object] = [iso_time(now)]
            if after_cursor is not None:
                sql += (
                    " AND (e.event_key,e.event_version,e.subscription_id,e.subscription_revision) "
                    "> (?,?,?,?)"
                )
                parameters.extend(
                    (
                        after_cursor.event_key,
                        after_cursor.event_version,
                        after_cursor.subscription_id,
                        after_cursor.subscription_revision,
                    )
                )
            sql += " ORDER BY e.event_key,e.event_version,e.subscription_id,e.subscription_revision LIMIT ?"
            parameters.append(limit)
            rows = unit.execute(sql, tuple(parameters)).fetchall()
            return tuple(load_row(row[0]) for row in rows)

        return await self.database.executor.run_read(_run)

    async def claim_sending(
        self,
        event_key: str,
        event_version: int,
        *,
        subscription_id: str,
        subscription_revision: int,
        expected_state: DeliveryState,
        attempt_number: int,
        started_at: datetime,
        now: datetime,
    ) -> DeliveryEvent | None:
        started_at = utc_instant(started_at, "started_at")
        now = utc_instant(now, "now")
        if started_at > now:
            raise ValueError("started_at cannot be later than now")

        def _run(unit: SQLiteUnitOfWork) -> Any:
            result = self._event_for_update(
                unit,
                event_key,
                event_version,
                subscription_id,
                subscription_revision,
            )
            if result is None:
                return None
            row, event = result
            if not self._event_qualified(unit, row, event):
                return None
            if self._has_immutable_digest_association(unit, event):
                return None
            subscription_row = unit.execute(
                "SELECT revision,status,record_json FROM b04_subscriptions WHERE subscription_id=?",
                (subscription_id,),
            ).fetchone()
            if (
                subscription_row is None
                or int(subscription_row["revision"]) != subscription_revision
                or subscription_row["status"] != SubscriptionStatus.ACTIVE.value
            ):
                return None
            subscription = read_record(subscription_row)
            if (
                subscription is None
                or subscription.subscription_id != subscription_id
                or subscription.revision != subscription_revision
                or subscription.status is not SubscriptionStatus.ACTIVE
                or subscription.notification_mode != "instant"
            ):
                return None
            if (
                event.state is not expected_state
                or expected_state not in (DeliveryState.PENDING, DeliveryState.FAILED)
                or attempt_number != int(row["attempt_number"]) + 1
                or expected_state is DeliveryState.FAILED
                and (
                    event.retry_at is None
                    or event.retry_at > now
                    or row["retry_at"] is None
                    or StoredDateTime.fromisoformat(row["retry_at"]) > now
                )
            ):
                return None
            attempt = DeliveryAttempt(
                attempt_number, DeliveryState.SENDING, event.idempotency_key, started_at
            )
            updated = DeliveryEvent(
                event.event_key,
                event.event_version,
                event.subscription_id,
                event.subscription_revision,
                event.owner_id,
                event.grant,
                event.recipient,
                event.display_data,
                event.idempotency_key,
                DeliveryState.SENDING,
                attempt,
                public_contribution=event.public_contribution,
                commentary=event.commentary,
            )
            cur = unit.execute(
                "UPDATE b04_delivery_events SET state='sending',attempt_number=?,retry_at=NULL,event_json=? WHERE event_key=? AND event_version=? AND subscription_id=? AND subscription_revision=? AND state=? AND attempt_number=?",
                (
                    attempt_number,
                    dump_row(updated),
                    event.event_key,
                    event.event_version,
                    event.subscription_id,
                    event.subscription_revision,
                    expected_state.value,
                    row["attempt_number"],
                ),
            )
            if cur.rowcount != 1:
                return None
            unit.execute(
                "INSERT INTO b04_delivery_attempts(event_key,event_version,subscription_id,subscription_revision,attempt_number,state,attempt_json) VALUES (?,?,?,?,?,?,?)",
                (
                    event.event_key,
                    event.event_version,
                    event.subscription_id,
                    event.subscription_revision,
                    attempt_number,
                    DeliveryState.SENDING.value,
                    dump_row(attempt),
                ),
            )
            return updated

        return await self.database.executor.run_transaction(
            _run, begin_mode="IMMEDIATE"
        )

    async def mark_sending_unknown(
        self,
        event_key: str,
        event_version: int,
        *,
        subscription_id: str,
        subscription_revision: int,
        expected_attempt_number: int,
        expected_started_at: datetime,
        completed_at: datetime,
    ) -> DeliveryEvent | None:
        completed_at = completed_at.astimezone(UTC)

        def _run(unit: SQLiteUnitOfWork) -> Any:
            result = self._event_for_update(
                unit,
                event_key,
                event_version,
                subscription_id,
                subscription_revision,
            )
            if result is None:
                return None
            row, event = result
            old = event.attempt
            if (
                event.state is not DeliveryState.SENDING
                or old is None
                or old.attempt_number != expected_attempt_number
                or old.started_at != expected_started_at
                or completed_at < old.started_at
            ):
                return None
            attempt = DeliveryAttempt(
                old.attempt_number,
                DeliveryState.UNKNOWN,
                old.idempotency_key,
                old.started_at,
                completed_at,
                None,
                old.platform_message_id,
            )
            updated = DeliveryEvent(
                event.event_key,
                event.event_version,
                event.subscription_id,
                event.subscription_revision,
                event.owner_id,
                event.grant,
                event.recipient,
                event.display_data,
                event.idempotency_key,
                DeliveryState.UNKNOWN,
                attempt,
                public_contribution=event.public_contribution,
                commentary=event.commentary,
            )
            cur = unit.execute(
                "UPDATE b04_delivery_events SET state='unknown',retry_at=NULL,event_json=? WHERE event_key=? AND event_version=? AND subscription_id=? AND subscription_revision=? AND state='sending' AND attempt_number=?",
                (
                    dump_row(updated),
                    event.event_key,
                    event.event_version,
                    event.subscription_id,
                    event.subscription_revision,
                    expected_attempt_number,
                ),
            )
            if cur.rowcount != 1:
                return None
            ledger = unit.execute(
                "UPDATE b04_delivery_attempts SET state='unknown',attempt_json=? WHERE event_key=? AND event_version=? AND subscription_id=? AND subscription_revision=? AND attempt_number=? AND state='sending'",
                (
                    dump_row(attempt),
                    event.event_key,
                    event.event_version,
                    event.subscription_id,
                    event.subscription_revision,
                    expected_attempt_number,
                ),
            )
            if ledger.rowcount != 1:
                raise RevisionConflict(
                    "delivery-attempt", expected_attempt_number, expected_attempt_number
                )
            return updated

        return await self.database.executor.run_transaction(
            _run, begin_mode="IMMEDIATE"
        )

    async def create_envelope(self, envelope: DigestEnvelope) -> DigestEnvelope:
        def _run(unit: SQLiteUnitOfWork) -> Any:
            row = unit.execute(
                "SELECT envelope_json FROM b04_digest_envelopes WHERE window_id=? AND recipient_key=?",
                (envelope.window_id, route_key(envelope.recipient)),
            ).fetchone()
            if row is not None:
                existing = load_row(row[0])
                if existing == envelope:
                    return existing
                raise UniqueConstraintViolation("digest-envelope")
            if unit.execute(
                "SELECT 1 FROM b04_retired_public_events WHERE window_id=? AND recipient_key=?",
                (envelope.window_id, route_key(envelope.recipient)),
            ).fetchone():
                raise UniqueConstraintViolation("digest-envelope")
            if envelope.window_id.startswith("public-event:v1:"):
                for item in envelope.member_associations:
                    event = item.event
                    owner = unit.execute(
                        "SELECT json_extract(record_json,'$.fields.module_id') FROM b04_subscriptions "
                        "WHERE subscription_id=?",
                        (event.subscription_id,),
                    ).fetchone()
                    if owner is not None and event.public_contribution is not None:
                        business_key = dump_row(
                            (owner[0], event.recipient, event.event_key)
                        )
                        unit.execute(
                            "INSERT OR IGNORE INTO b04_public_event_identity VALUES (?,?)",
                            (business_key, envelope.window_id),
                        )
                        saved = unit.execute(
                            "SELECT window_id FROM b04_public_event_identity WHERE business_key=?",
                            (business_key,),
                        ).fetchone()
                        if saved[0] != envelope.window_id:
                            raise UniqueConstraintViolation("digest-envelope")
            save_envelope(unit, envelope)
            members = set(envelope.members)
            members.update(receipt.member for receipt in envelope.member_receipts)
            for member in members:
                unit.execute(
                    "INSERT INTO b04_history_envelope_refs VALUES (?,?)",
                    (envelope.envelope_id, dump_row(member)),
                )
            return envelope

        return await self.database.executor.run_transaction(
            _run, begin_mode="IMMEDIATE"
        )

    async def record_member_receipt(
        self, envelope_id: str, receipt: DigestMemberReceipt
    ) -> None:
        def _run(unit: SQLiteUnitOfWork) -> Any:
            row = unit.execute(
                "SELECT envelope_json FROM b04_digest_envelopes WHERE envelope_id=?",
                (envelope_id,),
            ).fetchone()
            current = read_envelope(row)
            if current is None or receipt.member not in current.members:
                raise KeyError("digest member does not exist")
            unit.execute(
                "INSERT OR REPLACE INTO b04_digest_member_receipts VALUES (?,?,?,?,?,?,?)",
                (
                    envelope_id,
                    receipt.member.subscription_id,
                    receipt.member.subscription_revision,
                    receipt.member.event_key,
                    receipt.member.event_version,
                    receipt.disposition.value,
                    dump_row(receipt),
                ),
            )
            receipts = tuple(
                item
                for item in current.member_receipts
                if item.member != receipt.member
            ) + (receipt,)
            updated = DigestEnvelope(
                current.envelope_id,
                current.window_id,
                current.recipient,
                current.members,
                current.revision + 1,
                current.state,
                receipts,
                current.member_associations,
                current.delivery_attempts,
                current.claim_token,
                current.claimed_at,
                current.claim_expires_at,
            )
            save_envelope(unit, updated, expected_revision=current.revision)

        return await self.database.executor.run_transaction(
            _run, begin_mode="IMMEDIATE"
        )

    async def recover_stale_sending(
        self, *, before: datetime
    ) -> tuple[DeliveryEvent, ...]:
        before = before.astimezone(UTC)
        candidates = []

        def _run(unit: SQLiteUnitOfWork) -> Any:
            rows = unit.execute(
                "SELECT event_json FROM b04_delivery_events WHERE state='sending' ORDER BY event_key,event_version,subscription_id"
            ).fetchall()
            for row in rows:
                event = load_row(row[0])
                if event.attempt is not None and event.attempt.started_at <= before:
                    candidates.append(event)
            recovered = []
            for event in candidates:
                attempt = event.attempt
                unknown = DeliveryAttempt(
                    attempt.attempt_number,
                    DeliveryState.UNKNOWN,
                    attempt.idempotency_key,
                    attempt.started_at,
                    before,
                    None,
                    attempt.platform_message_id,
                )
                updated = DeliveryEvent(
                    event.event_key,
                    event.event_version,
                    event.subscription_id,
                    event.subscription_revision,
                    event.owner_id,
                    event.grant,
                    event.recipient,
                    event.display_data,
                    event.idempotency_key,
                    DeliveryState.UNKNOWN,
                    unknown,
                    public_contribution=event.public_contribution,
                    commentary=event.commentary,
                )
                changed = unit.execute(
                    "UPDATE b04_delivery_events SET state='unknown',retry_at=NULL,event_json=? WHERE event_key=? AND event_version=? AND subscription_id=? AND subscription_revision=? AND state='sending' AND attempt_number=?",
                    (
                        dump_row(updated),
                        event.event_key,
                        event.event_version,
                        event.subscription_id,
                        event.subscription_revision,
                        attempt.attempt_number,
                    ),
                )
                if changed.rowcount != 1:
                    continue
                ledger = unit.execute(
                    "UPDATE b04_delivery_attempts SET state='unknown',attempt_json=? WHERE event_key=? AND event_version=? AND subscription_id=? AND subscription_revision=? AND attempt_number=? AND state='sending'",
                    (
                        dump_row(unknown),
                        event.event_key,
                        event.event_version,
                        event.subscription_id,
                        event.subscription_revision,
                        attempt.attempt_number,
                    ),
                )
                if ledger.rowcount != 1:
                    raise RevisionConflict(
                        "delivery-attempt",
                        attempt.attempt_number,
                        attempt.attempt_number,
                    )
                recovered.append(updated)
            return tuple(recovered)

        return await self.database.executor.run_transaction(
            _run, begin_mode="IMMEDIATE"
        )
