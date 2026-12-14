"""Digest windows, members and claim recovery."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import replace
from datetime import datetime
from typing import Any, Callable

from ...core.contracts.subscriptions import (
    DeliveryAttempt,
    DeliveryState,
    DigestEnvelope,
    DigestEnvelopeClaim,
    DigestEnvelopeState,
    DigestMemberDisposition,
    DigestMemberReceipt,
    DigestRouteCandidate,
    DigestRouteCursor,
    DigestWindow,
    DigestWindowSelector,
    SubscriptionStatus,
    digest_envelope_idempotency_key,
)
from ...core.contracts.validation_boundary import validate_contract
from ...core.ports import (
    PublicGroupRoute,
    RevisionConflict,
    UniqueConstraintViolation,
)
from ...yomihime_game_link_sdk.display import (
    DigestMember,
)
from ...yomihime_game_link_sdk.subscriptions import (
    ConversationKind,
    ConversationRef,
)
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
    read_subscription_admission,
    route_key,
    row_fence,
    save_envelope,
    suppress_public_event,
    utc_instant,
)


def _project_public_attempt(unit, envelope, attempt):
    """Expose aggregate in-flight/known-unsent states on every original key."""
    if not envelope.window_id.startswith("public-event:v1:"):
        return
    for association in envelope.member_associations:
        event = association.event
        member_attempt = replace(attempt, idempotency_key=event.idempotency_key)
        member_event = replace(event, state=attempt.state, attempt=member_attempt)
        unit.execute(
            "UPDATE b04_delivery_events SET state=?,attempt_number=?,retry_at=NULL,event_json=? WHERE event_key=? AND event_version=? AND subscription_id=? AND subscription_revision=?",
            (
                attempt.state.value,
                attempt.attempt_number,
                dump_row(member_event),
                event.event_key,
                event.event_version,
                event.subscription_id,
                event.subscription_revision,
            ),
        )
        unit.execute(
            "INSERT OR REPLACE INTO b04_delivery_attempts VALUES (?,?,?,?,?,?,?)",
            (
                event.event_key,
                event.event_version,
                event.subscription_id,
                event.subscription_revision,
                attempt.attempt_number,
                attempt.state.value,
                dump_row(member_attempt),
            ),
        )


class SQLiteDigestWindowRepository(Repository):
    def _public_group_attempt(
        self,
        unit: SQLiteUnitOfWork,
        envelope: DigestEnvelope,
        resolve: Callable[[str], str],
    ) -> DeliveryState | None:
        """Check physical destination aliases without changing exact saved routes."""
        destination = resolve(envelope.recipient.conversation_id)
        if not destination:
            return None
        event = envelope.member_associations[0].event
        prior_routes = unit.execute(
            "SELECT conversation_id FROM b04_retired_public_groups WHERE module_id=("
            "SELECT json_extract(record_json,'$.fields.module_id') FROM b04_subscriptions WHERE subscription_id=?) "
            "AND event_key=? AND adapter_id=? AND delivery_route=?",
            (
                event.subscription_id,
                event.event_key,
                envelope.recipient.adapter_id,
                envelope.recipient.delivery_route,
            ),
        )
        if envelope.recipient.kind is ConversationKind.GROUP and any(
            resolve(row[0]) == destination for row in prior_routes
        ):
            return DeliveryState.SENT
        # The business event key includes the content revision. This matches
        # the public event identity table, independent of payload format version.
        rows = unit.execute(
            "SELECT e.event_json, json_extract(s.record_json,'$.fields.module_id') "
            "FROM b04_delivery_events e "
            "JOIN b04_subscriptions s ON e.subscription_id=s.subscription_id "
            "WHERE e.event_key=? AND e.state IN ('sending','sent','unknown') "
            "AND json_extract(e.event_json,'$.fields.public_contribution') IS NOT NULL "
            "AND json_extract(e.event_json,'$.fields.recipient.fields.adapter_id')=? "
            "AND json_extract(s.record_json,'$.fields.module_id')=( "
            "SELECT json_extract(record_json,'$.fields.module_id') FROM b04_subscriptions "
            "WHERE subscription_id=?) "
            "ORDER BY e.state='sending'",
            (event.event_key, envelope.recipient.adapter_id, event.subscription_id),
        ).fetchall()
        in_flight = False
        for row in rows:
            prior = load_row(row[0])
            if (
                prior.recipient.delivery_route != envelope.recipient.delivery_route
                or prior.recipient.kind is not envelope.recipient.kind
                or resolve(prior.recipient.conversation_id) != destination
            ):
                continue
            if prior.state is not DeliveryState.SENDING:
                return prior.state
            # Earlier recovery could leave the member projection SENDING
            # after marking its envelope UNKNOWN. The envelope owns the claim.
            recovered = unit.execute(
                "SELECT e.state FROM b04_public_event_identity i "
                "JOIN b04_digest_envelopes e ON e.window_id=i.window_id "
                "WHERE i.business_key=? AND e.recipient_key=?",
                (
                    dump_row((row[1], prior.recipient, prior.event_key)),
                    route_key(prior.recipient),
                ),
            ).fetchone()
            if (
                recovered is not None
                and recovered[0] == DigestEnvelopeState.UNKNOWN.value
            ):
                return DeliveryState.UNKNOWN
            in_flight = True
        return DeliveryState.SENDING if in_flight else None

    async def begin_commentary(self, key: str) -> tuple[bool, str | None]:
        """One persisted model attempt; a crashed STARTED attempt falls back."""

        def _run(unit):
            saved = unit.execute(
                "SELECT state,text FROM b04_event_commentary WHERE commentary_key=?",
                (key,),
            ).fetchone()
            if saved is not None:
                return False, saved["text"] if saved["state"] == "complete" else None
            unit.execute(
                "INSERT INTO b04_event_commentary VALUES (?,'started',NULL)", (key,)
            )
            return True, None

        return await self.database.executor.run_transaction(
            _run, begin_mode="IMMEDIATE"
        )

    async def complete_commentary(self, key: str, text: str | None) -> None:
        if text is not None and (
            type(text) is not str or not text.strip() or len(text) > 1000
        ):
            raise ValueError("invalid bounded commentary")

        def _run(unit):
            unit.execute(
                "UPDATE b04_event_commentary SET state=?,text=? WHERE commentary_key=? AND state='started'",
                ("complete" if text else "fallback", text, key),
            )

        await self.database.executor.run_transaction(_run, begin_mode="IMMEDIATE")

    async def create(self, window: DigestWindow) -> DigestWindow:
        def _run(unit: SQLiteUnitOfWork) -> Any:
            row = unit.execute(
                "SELECT window_json FROM b04_digest_windows WHERE window_id=?",
                (window.window_id,),
            ).fetchone()
            if row is not None:
                existing = load_row(row[0])
                if existing.window_id != window.window_id or any(
                    getattr(existing, name) != getattr(window, name)
                    for name in (
                        "timezone_name",
                        "local_schedule_key",
                        "utc_start",
                        "utc_end",
                        "due_at",
                        "fold_policy",
                        "gap_policy",
                        "policy_revision",
                        "schedule_profile",
                        "schedule_recipient",
                    )
                ):
                    raise UniqueConstraintViolation("digest-window")
                return self._window_with_members(unit, existing)
            persisted = DigestWindow(
                window.window_id,
                window.timezone_name,
                window.local_schedule_key,
                window.utc_start,
                window.utc_end,
                window.due_at,
                window.fold_policy,
                window.gap_policy,
                (),
                window.policy_revision,
                window.schedule_profile,
                window.schedule_recipient,
            )
            unit.execute(
                "INSERT INTO b04_digest_windows VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    window.window_id,
                    window.timezone_name,
                    window.local_schedule_key,
                    iso_time(window.utc_start),
                    iso_time(window.utc_end),
                    iso_time(window.due_at),
                    window.fold_policy.value,
                    window.gap_policy.value,
                    window.policy_revision,
                    dump_row(persisted),
                ),
            )
            for member in window.members:
                unit.execute(
                    "INSERT INTO b04_digest_window_members(window_id,member_json) VALUES (?,?)",
                    (window.window_id, dump_row(member)),
                )
            return window

        return await self.database.executor.run_transaction(
            _run, begin_mode="IMMEDIATE"
        )

    def _window_with_members(
        self, unit: SQLiteUnitOfWork, window: DigestWindow
    ) -> DigestWindow:
        rows = unit.execute(
            "SELECT member_json FROM b04_digest_window_members WHERE window_id=? ORDER BY rowid",
            (window.window_id,),
        ).fetchall()
        relational = tuple(load_row(row[0]) for row in rows)
        assoc_rows = unit.execute(
            "SELECT association_json FROM b04_digest_members WHERE window_id=? ORDER BY rowid",
            (window.window_id,),
        ).fetchall()
        associated = tuple(load_row(row[0]).member for row in assoc_rows)
        members = tuple(dict.fromkeys((*relational, *associated)))
        return DigestWindow(
            window.window_id,
            window.timezone_name,
            window.local_schedule_key,
            window.utc_start,
            window.utc_end,
            window.due_at,
            window.fold_policy,
            window.gap_policy,
            members,
            window.policy_revision,
            window.schedule_profile,
            window.schedule_recipient,
        )

    async def get(self, window_id: str) -> DigestWindow | None:
        def _run(unit: SQLiteUnitOfWork) -> Any:
            row = unit.execute(
                "SELECT window_json FROM b04_digest_windows WHERE window_id=?",
                (window_id,),
            ).fetchone()
            return (
                None
                if row is None
                else self._window_with_members(unit, load_row(row[0]))
            )

        return await self.database.executor.run_read(_run)

    async def for_schedule(self, selector: DigestWindowSelector) -> DigestWindow | None:
        def _run(unit: SQLiteUnitOfWork) -> Any:
            rows = unit.execute(
                "SELECT window_json FROM b04_digest_windows WHERE utc_start<=? AND utc_end>? ORDER BY utc_end,window_id",
                (iso_time(selector.event_at), iso_time(selector.event_at)),
            ).fetchall()
            for row in rows:
                window = load_row(row[0])
                if (
                    window.schedule_profile == selector.profile
                    and window.schedule_recipient == selector.recipient
                ):
                    return self._window_with_members(unit, window)
            return None

        return await self.database.executor.run_read(_run)

    async def list_due_routes(
        self,
        *,
        now: datetime,
        limit: int,
        after_cursor: DigestRouteCursor | None = None,
    ) -> tuple[DigestRouteCandidate, ...]:
        now = utc_instant(now, "now")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be a positive integer")

        def _run(unit: SQLiteUnitOfWork) -> Any:
            sql = (
                "SELECT w.window_id,w.due_at,m.recipient_key,"
                "MIN(m.association_json) AS association_json "
                "FROM b04_digest_windows w JOIN b04_digest_members m USING(window_id) "
                "LEFT JOIN b04_digest_envelopes e ON e.window_id=w.window_id AND e.recipient_key=m.recipient_key "
                "WHERE w.due_at<=? AND NOT EXISTS (SELECT 1 FROM b04_retired_public_events r "
                "WHERE r.window_id=w.window_id AND r.recipient_key=m.recipient_key) "
                "AND (e.envelope_id IS NULL OR e.state='ready' "
                "OR (e.state='failed' AND e.retry_at IS NOT NULL AND e.retry_at<=?))"
            )
            parameters = [iso_time(now), iso_time(now)]
            if after_cursor is not None:
                sql += (
                    " AND (w.due_at>? OR (w.due_at=? AND "
                    "(w.window_id>? OR (w.window_id=? AND m.recipient_key>?))))"
                )
                parameters.extend(
                    (
                        iso_time(after_cursor.due_at),
                        iso_time(after_cursor.due_at),
                        after_cursor.window_id,
                        after_cursor.window_id,
                        after_cursor.recipient_key,
                    )
                )
            sql += (
                " GROUP BY w.window_id,m.recipient_key "
                "ORDER BY w.due_at,w.window_id,m.recipient_key LIMIT ?"
            )
            parameters.append(limit)
            rows = unit.execute(sql, tuple(parameters)).fetchall()
            return tuple(
                DigestRouteCandidate(
                    row["window_id"],
                    load_row(row["association_json"]).recipient,
                    StoredDateTime.fromisoformat(row["due_at"]),
                    row["recipient_key"],
                )
                for row in rows
            )

        return await self.database.executor.run_read(_run)

    async def current_envelope(
        self, window_id: str, recipient: ConversationRef
    ) -> DigestEnvelope | None:
        validate_contract(recipient)
        if not isinstance(recipient, ConversationRef):
            raise TypeError("recipient must be a ConversationRef")

        def _run(unit: SQLiteUnitOfWork) -> Any:
            row = unit.execute(
                "SELECT envelope_json FROM b04_digest_envelopes WHERE window_id=? AND recipient_key=?",
                (window_id, route_key(recipient)),
            ).fetchone()
            return read_envelope(row)

        return await self.database.executor.run_read(_run)

    async def add_members(
        self, window_id: str, members: tuple[DigestMember, ...]
    ) -> DigestWindow:
        validate_contract(members)

        def _run(unit: SQLiteUnitOfWork) -> Any:
            row = unit.execute(
                "SELECT window_json FROM b04_digest_windows WHERE window_id=?",
                (window_id,),
            ).fetchone()
            if row is None:
                raise KeyError("digest window does not exist")
            existing = self._window_with_members(unit, load_row(row[0]))
            combined = tuple(dict.fromkeys((*existing.members, *members)))
            for member in members:
                unit.execute(
                    "INSERT OR IGNORE INTO b04_digest_window_members(window_id,member_json) VALUES (?,?)",
                    (window_id, dump_row(member)),
                )
            return DigestWindow(
                existing.window_id,
                existing.timezone_name,
                existing.local_schedule_key,
                existing.utc_start,
                existing.utc_end,
                existing.due_at,
                existing.fold_policy,
                existing.gap_policy,
                combined,
                existing.policy_revision,
                existing.schedule_profile,
                existing.schedule_recipient,
            )

        return await self.database.executor.run_transaction(
            _run, begin_mode="IMMEDIATE"
        )

    async def claim_due_envelope(
        self,
        window_id: str,
        recipient: object,
        *,
        now: datetime,
        lease_expires_at: datetime,
    ) -> DigestEnvelopeClaim | None:
        if not isinstance(recipient, ConversationRef):
            raise TypeError("recipient must be a ConversationRef")
        now = utc_instant(now, "now")
        lease_expires_at = utc_instant(lease_expires_at, "lease_expires_at")

        def _run(unit: SQLiteUnitOfWork) -> Any:
            window = unit.execute(
                "SELECT due_at FROM b04_digest_windows WHERE window_id=?", (window_id,)
            ).fetchone()
            if (
                window is None
                or StoredDateTime.fromisoformat(window["due_at"]) > now
                or lease_expires_at <= now
            ):
                return None
            route = route_key(recipient)
            if unit.execute(
                "SELECT 1 FROM b04_retired_public_events WHERE window_id=? AND recipient_key=?",
                (window_id, route),
            ).fetchone():
                return None
            row = unit.execute(
                "SELECT * FROM b04_digest_envelopes WHERE window_id=? AND recipient_key=?",
                (window_id, route),
            ).fetchone()
            if row is None:
                rows = unit.execute(
                    "SELECT association_json FROM b04_digest_members WHERE window_id=? AND recipient_key=? ORDER BY rowid",
                    (window_id, route),
                ).fetchall()
                associations = tuple(load_row(item[0]) for item in rows)
                if not associations:
                    return None
                members = tuple(item.member for item in associations)
                if not any(
                    self._current_member_disposition(unit, member, recipient, window_id)
                    is DigestMemberDisposition.INCLUDED
                    for member in members
                ):
                    return None
                eid = (
                    "digest-"
                    + hashlib.sha256(f"{window_id}:{route}".encode()).hexdigest()[:40]
                )
                envelope = DigestEnvelope(
                    eid, window_id, recipient, members, member_associations=associations
                )
                save_envelope(unit, envelope)
                row = unit.execute(
                    "SELECT * FROM b04_digest_envelopes WHERE envelope_id=?", (eid,)
                ).fetchone()
            envelope = read_envelope(row)
            if envelope is None or envelope.state is not DigestEnvelopeState.READY:
                return None
            if not any(
                self._current_member_disposition(
                    unit, member, envelope.recipient, envelope.window_id
                )
                is DigestMemberDisposition.INCLUDED
                for member in envelope.members
            ):
                return None
            token = secrets.token_urlsafe(24).replace("/", "_")
            claimed = DigestEnvelope(
                envelope.envelope_id,
                envelope.window_id,
                envelope.recipient,
                envelope.members,
                envelope.revision + 1,
                DigestEnvelopeState.CLAIMED,
                envelope.member_receipts,
                envelope.member_associations,
                envelope.delivery_attempts,
                token,
                now,
                lease_expires_at,
            )
            if not save_envelope(unit, claimed, expected_revision=envelope.revision):
                return None
            return DigestEnvelopeClaim(token, claimed, now, lease_expires_at)

        return await self.database.executor.run_transaction(
            _run, begin_mode="IMMEDIATE"
        )

    def _claim_current(
        self, unit: SQLiteUnitOfWork, claim: DigestEnvelopeClaim, expected_revision: int
    ) -> DigestEnvelope | None:
        row = unit.execute(
            "SELECT envelope_json FROM b04_digest_envelopes WHERE envelope_id=?",
            (claim.envelope.envelope_id,),
        ).fetchone()
        current = read_envelope(row)
        if (
            current is None
            or current.revision != expected_revision
            or current.claim_token != claim.claim_token
        ):
            return None
        return current

    def _current_member_disposition(
        self,
        unit: SQLiteUnitOfWork,
        member: DigestMember,
        recipient: ConversationRef,
        window_id: str,
    ) -> DigestMemberDisposition:
        validate_contract(member)
        validate_contract(recipient)
        row = unit.execute(
            "SELECT revision,status,record_json FROM b04_subscriptions WHERE subscription_id=?",
            (member.subscription_id,),
        ).fetchone()
        if row is None or row["status"] != SubscriptionStatus.ACTIVE.value:
            return DigestMemberDisposition.CANCELLED
        if int(row["revision"]) != member.subscription_revision:
            return DigestMemberDisposition.STALE_REVISION
        record = load_row(row["record_json"])
        if record.status is not SubscriptionStatus.ACTIVE:
            return DigestMemberDisposition.CANCELLED
        if record.recipient != recipient:
            return DigestMemberDisposition.UNAUTHORIZED
        admission = read_subscription_admission(
            unit, self._subscription_gate_bindings.get(record.module_id)
        )
        event = unit.execute(
            "SELECT gate_revision,intent_revision,event_json FROM b04_delivery_events WHERE event_key=? AND event_version=? AND subscription_id=? AND subscription_revision=?",
            (
                member.event_key,
                member.event_version,
                member.subscription_id,
                member.subscription_revision,
            ),
        ).fetchone()
        window = unit.execute(
            "SELECT due_at FROM b04_digest_windows WHERE window_id=?", (window_id,)
        ).fetchone()
        if admission is None or row_fence(event) != admission[0] or window is None:
            return DigestMemberDisposition.UNAUTHORIZED
        saved_event = read_event(event)
        if saved_event is None or saved_event.recipient != recipient:
            return DigestMemberDisposition.UNAUTHORIZED
        if public_event_retired(unit, saved_event, record.module_id):
            return DigestMemberDisposition.CANCELLED
        try:
            due = utc_instant(
                StoredDateTime.fromisoformat(window["due_at"]), "digest due"
            )
        except (TypeError, ValueError, OverflowError):
            return DigestMemberDisposition.UNAUTHORIZED
        if due <= admission[1]:
            return DigestMemberDisposition.UNAUTHORIZED
        return DigestMemberDisposition.INCLUDED

    async def reconcile_envelope_members(
        self,
        claim: DigestEnvelopeClaim,
        receipts: tuple[DigestMemberReceipt, ...],
        *,
        expected_revision: int,
    ) -> DigestEnvelope:
        def _run(unit: SQLiteUnitOfWork) -> Any:
            current = self._claim_current(unit, claim, expected_revision)
            if current is None or current.state is not DigestEnvelopeState.CLAIMED:
                raise RevisionConflict(
                    "digest-envelope",
                    expected_revision,
                    expected_revision if current is None else current.revision,
                )
            if tuple(item.member for item in receipts) != current.members:
                raise ValueError(
                    "receipts must cover the current ordered envelope members"
                )
            effective_receipts = []
            for receipt in receipts:
                if receipt.disposition is DigestMemberDisposition.INCLUDED:
                    disposition = self._current_member_disposition(
                        unit, receipt.member, current.recipient, current.window_id
                    )
                    if disposition is not DigestMemberDisposition.INCLUDED:
                        receipt = DigestMemberReceipt(receipt.member, disposition)
                effective_receipts.append(receipt)
                member = receipt.member
                unit.execute(
                    "INSERT OR REPLACE INTO b04_digest_member_receipts VALUES (?,?,?,?,?,?,?)",
                    (
                        current.envelope_id,
                        member.subscription_id,
                        member.subscription_revision,
                        member.event_key,
                        member.event_version,
                        receipt.disposition.value,
                        dump_row(receipt),
                    ),
                )
            included = tuple(
                item.member
                for item in effective_receipts
                if item.disposition is DigestMemberDisposition.INCLUDED
            )
            effective_receipts = tuple(effective_receipts)
            receipts_by_member = {item.member: item for item in current.member_receipts}
            for receipt in effective_receipts:
                receipts_by_member[receipt.member] = receipt
            current_receipts = tuple(receipts_by_member.values())
            associations = tuple(
                item for item in current.member_associations if item.member in included
            )
            state = (
                DigestEnvelopeState.CANCELLED
                if not included
                else DigestEnvelopeState.CLAIMED
            )
            updated = DigestEnvelope(
                current.envelope_id,
                current.window_id,
                current.recipient,
                included,
                current.revision + 1,
                state,
                current_receipts,
                associations,
                current.delivery_attempts,
                current.claim_token if included else None,
                current.claimed_at if included else None,
                current.claim_expires_at if included else None,
            )
            if not save_envelope(unit, updated, expected_revision=expected_revision):
                raise RevisionConflict(
                    "digest-envelope", expected_revision, expected_revision + 1
                )
            return updated

        return await self.database.executor.run_transaction(
            _run, begin_mode="IMMEDIATE"
        )

    async def begin_envelope_send(
        self,
        claim: DigestEnvelopeClaim,
        *,
        expected_revision: int,
        attempt_number: int,
        started_at: datetime,
        group_route: PublicGroupRoute | None = None,
    ) -> DigestEnvelope | None:
        started_at = utc_instant(started_at, "started_at")
        # The Host snapshot is taken on the calling loop. The SQLite worker
        # receives only a pure projection when that adapter has group aliases.
        if not claim.envelope.window_id.startswith("public-event:v1:"):
            group_route = None
        project = group_route.project_session_id if group_route is not None else None

        def _run(unit: SQLiteUnitOfWork) -> Any:
            current = self._claim_current(unit, claim, expected_revision)
            if (
                current is None
                or current.state is not DigestEnvelopeState.CLAIMED
                or current.claim_expires_at is None
                or started_at >= current.claim_expires_at
            ):
                return None
            if any(
                self._current_member_disposition(
                    unit, member, current.recipient, current.window_id
                )
                is not DigestMemberDisposition.INCLUDED
                for member in current.members
            ):
                return None
            key = digest_envelope_idempotency_key(current.window_id, current.recipient)
            attempt = DeliveryAttempt(
                attempt_number, DeliveryState.SENDING, key, started_at
            )
            if attempt_number != len(current.delivery_attempts) + 1:
                return None
            previous_group_attempt = (
                self._public_group_attempt(unit, current, project)
                if project is not None and current.recipient == claim.envelope.recipient
                else None
            )
            if previous_group_attempt is not None:
                # Let a concurrent attempt settle. A known unsent attempt does
                # not reserve the group, but an ambiguous attempt does.
                defer = previous_group_attempt is DeliveryState.SENDING
                updated = replace(
                    current,
                    revision=current.revision + 1,
                    state=(
                        DigestEnvelopeState.READY
                        if defer
                        else DigestEnvelopeState.CANCELLED
                    ),
                    members=current.members if defer else (),
                    member_associations=(current.member_associations if defer else ()),
                    claim_token=None,
                    claimed_at=None,
                    claim_expires_at=None,
                )
                if (
                    save_envelope(unit, updated, expected_revision=expected_revision)
                    and not defer
                ):
                    for item in current.member_associations:
                        suppress_public_event(
                            unit,
                            current.window_id,
                            item.event,
                            "group_destination_already_attempted",
                            started_at,
                        )
                return None
            updated = DigestEnvelope(
                current.envelope_id,
                current.window_id,
                current.recipient,
                current.members,
                current.revision + 1,
                DigestEnvelopeState.SENDING,
                current.member_receipts,
                current.member_associations,
                (*current.delivery_attempts, attempt),
                current.claim_token,
                current.claimed_at,
                current.claim_expires_at,
            )
            if not save_envelope(unit, updated, expected_revision=expected_revision):
                return None
            _project_public_attempt(unit, current, attempt)
            return updated

        return await self.database.executor.run_transaction(
            _run, begin_mode="IMMEDIATE"
        )

    async def is_current_for_send(
        self, claim: DigestEnvelopeClaim, envelope: DigestEnvelope, *, now: datetime
    ) -> bool:
        now = utc_instant(now, "now")

        def _run(unit: SQLiteUnitOfWork) -> bool:
            current = self._claim_current(unit, claim, envelope.revision)
            return (
                current == envelope
                and envelope.state is DigestEnvelopeState.SENDING
                and envelope.claimed_at == claim.claimed_at
                and envelope.claim_expires_at == claim.expires_at
                and now < claim.expires_at
                and bool(envelope.members)
                and all(
                    self._current_member_disposition(
                        unit, member, envelope.recipient, envelope.window_id
                    )
                    is DigestMemberDisposition.INCLUDED
                    for member in envelope.members
                )
            )

        return await self.database.executor.run_read(_run)

    async def complete_envelope_send(
        self,
        claim: DigestEnvelopeClaim,
        attempt: DeliveryAttempt,
        *,
        expected_revision: int,
        retry_at: datetime | None = None,
        completion_permit=None,
    ) -> DigestEnvelope | None:
        if retry_at is not None:
            retry_at = utc_instant(retry_at, "retry_at")
            if attempt.state is not DeliveryState.FAILED:
                raise ValueError("retry_at is only valid for a known FAILED attempt")

        def _run(unit: SQLiteUnitOfWork) -> Any:
            current = self._claim_current(unit, claim, expected_revision)
            if (
                current is None
                or current.state is not DigestEnvelopeState.SENDING
                or current.claimed_at != claim.claimed_at
                or current.claim_expires_at != claim.expires_at
                or not current.delivery_attempts
            ):
                return None
            prior = current.delivery_attempts[-1]
            if (
                attempt.state
                not in (DeliveryState.SENT, DeliveryState.FAILED, DeliveryState.UNKNOWN)
                or attempt.attempt_number != prior.attempt_number
                or attempt.idempotency_key != prior.idempotency_key
                or attempt.started_at != prior.started_at
                or attempt.completed_at is None
                or attempt.completed_at < attempt.started_at
            ):
                return None
            state = {
                DeliveryState.SENT: DigestEnvelopeState.SENT,
                DeliveryState.FAILED: DigestEnvelopeState.FAILED,
                DeliveryState.UNKNOWN: DigestEnvelopeState.UNKNOWN,
            }[attempt.state]
            updated = DigestEnvelope(
                current.envelope_id,
                current.window_id,
                current.recipient,
                current.members,
                current.revision + 1,
                state,
                current.member_receipts,
                current.member_associations,
                (*current.delivery_attempts[:-1], attempt),
                retry_at=retry_at,
            )
            if not save_envelope(unit, updated, expected_revision=expected_revision):
                return None
            if current.window_id.startswith("public-event:v1:"):
                # Aggregate receipts retain every original subscriber identity.
                for association in current.member_associations:
                    event = association.event
                    member_attempt = DeliveryAttempt(
                        attempt.attempt_number,
                        attempt.state,
                        event.idempotency_key,
                        attempt.started_at,
                        attempt.completed_at,
                        attempt.error_code,
                        attempt.platform_message_id,
                    )
                    member_event = replace(
                        event,
                        state=attempt.state,
                        attempt=member_attempt,
                        retry_at=retry_at,
                    )
                    unit.execute(
                        "UPDATE b04_delivery_events SET state=?,attempt_number=?,retry_at=?,event_json=? WHERE event_key=? AND event_version=? AND subscription_id=? AND subscription_revision=?",
                        (
                            attempt.state.value,
                            attempt.attempt_number,
                            None if retry_at is None else iso_time(retry_at),
                            dump_row(member_event),
                            event.event_key,
                            event.event_version,
                            event.subscription_id,
                            event.subscription_revision,
                        ),
                    )
                    unit.execute(
                        "INSERT OR REPLACE INTO b04_delivery_attempts VALUES (?,?,?,?,?,?,?)",
                        (
                            event.event_key,
                            event.event_version,
                            event.subscription_id,
                            event.subscription_revision,
                            attempt.attempt_number,
                            attempt.state.value,
                            dump_row(member_attempt),
                        ),
                    )
            return updated

        if completion_permit is not None:
            from ...services.delivery_settlement import digest_completion_identity

            identity = digest_completion_identity(
                claim.envelope.window_id,
                claim.envelope.recipient,
                claim.claim_token,
                claim.claimed_at,
                claim.expires_at,
                expected_revision,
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

    async def abort_envelope_send(
        self,
        claim: DigestEnvelopeClaim,
        attempt: DeliveryAttempt,
        *,
        expected_revision: int,
    ) -> DigestEnvelope | None:
        if (
            not isinstance(attempt, DeliveryAttempt)
            or attempt.state is not DeliveryState.FAILED
            or attempt.error_code != "cancelled_before_dispatch"
            or attempt.platform_message_id is not None
        ):
            return None

        def _run(unit: SQLiteUnitOfWork) -> DigestEnvelope | None:
            current = self._claim_current(unit, claim, expected_revision)
            if (
                current is None
                or current.state is not DigestEnvelopeState.SENDING
                or current.claimed_at != claim.claimed_at
                or current.claim_expires_at != claim.expires_at
                or not current.delivery_attempts
            ):
                return None
            prior = current.delivery_attempts[-1]
            if (
                prior.state is not DeliveryState.SENDING
                or attempt.attempt_number != prior.attempt_number
                or attempt.idempotency_key != prior.idempotency_key
                or attempt.started_at != prior.started_at
                or attempt.completed_at is None
                or attempt.completed_at < attempt.started_at
            ):
                return None
            state = (
                DigestEnvelopeState.READY
                if current.members
                else DigestEnvelopeState.CANCELLED
            )
            updated = DigestEnvelope(
                current.envelope_id,
                current.window_id,
                current.recipient,
                current.members,
                current.revision + 1,
                state,
                current.member_receipts,
                current.member_associations,
                (*current.delivery_attempts[:-1], attempt),
            )
            if not save_envelope(unit, updated, expected_revision=expected_revision):
                return None
            _project_public_attempt(unit, current, attempt)
            return updated

        return await self.database.executor.run_transaction(
            _run, begin_mode="IMMEDIATE"
        )

    async def recover_expired_envelope_claims(
        self, *, before: datetime, recovered_at: datetime, restart: bool = False
    ) -> tuple[DigestEnvelope, ...]:
        before = utc_instant(before, "before")
        recovered_at = utc_instant(recovered_at, "recovered_at")
        if recovered_at < before:
            raise ValueError("recovered_at must not precede the recovery cutoff")
        changed = []
        where = "state IN ('claimed','sending')"
        parameters = ()
        if not restart:
            where += " AND claim_expires_at<=?"
            parameters = (iso_time(before),)
            pending = await self.database.executor.run_read(
                lambda unit: unit.execute(
                    f"SELECT 1 FROM b04_digest_envelopes WHERE {where} LIMIT 1",
                    parameters,
                ).fetchone()
                is not None
            )
            if not pending:
                return ()

        def _run(unit: SQLiteUnitOfWork) -> Any:
            rows = unit.execute(
                f"SELECT envelope_json FROM b04_digest_envelopes WHERE {where} ORDER BY envelope_id",
                parameters,
            ).fetchall()
            for row in rows:
                current = load_row(row[0])
                if current.state is DigestEnvelopeState.CLAIMED:
                    state = (
                        DigestEnvelopeState.READY
                        if current.members
                        else DigestEnvelopeState.CANCELLED
                    )
                    updated = DigestEnvelope(
                        current.envelope_id,
                        current.window_id,
                        current.recipient,
                        current.members,
                        current.revision + 1,
                        state,
                        current.member_receipts,
                        current.member_associations,
                        current.delivery_attempts,
                    )
                else:
                    prior = current.delivery_attempts[-1]
                    attempt = DeliveryAttempt(
                        prior.attempt_number,
                        DeliveryState.UNKNOWN,
                        prior.idempotency_key,
                        prior.started_at,
                        recovered_at,
                        None,
                        prior.platform_message_id,
                    )
                    updated = DigestEnvelope(
                        current.envelope_id,
                        current.window_id,
                        current.recipient,
                        current.members,
                        current.revision + 1,
                        DigestEnvelopeState.UNKNOWN,
                        current.member_receipts,
                        current.member_associations,
                        (*current.delivery_attempts[:-1], attempt),
                    )
                save_envelope(unit, updated, expected_revision=current.revision)
                changed.append(updated)

        await self.database.executor.run_transaction(_run, begin_mode="IMMEDIATE")
        return tuple(changed)

    async def retry_failed_envelope(
        self, envelope_id: str, *, expected_revision: int, now: datetime
    ) -> DigestEnvelope | None:
        now = utc_instant(now, "now")

        def _run(unit: SQLiteUnitOfWork) -> Any:
            row = unit.execute(
                "SELECT envelope_json,retry_at FROM b04_digest_envelopes WHERE envelope_id=?",
                (envelope_id,),
            ).fetchone()
            current = read_envelope(row)
            if (
                current is None
                or current.revision != expected_revision
                or current.state is not DigestEnvelopeState.FAILED
                or current.retry_at is None
                or current.retry_at > now
                or row["retry_at"] is None
                or StoredDateTime.fromisoformat(row["retry_at"]) > now
            ):
                return None
            if not any(
                self._current_member_disposition(
                    unit, member, current.recipient, current.window_id
                )
                is DigestMemberDisposition.INCLUDED
                for member in current.members
            ):
                return None
            updated = DigestEnvelope(
                current.envelope_id,
                current.window_id,
                current.recipient,
                current.members,
                current.revision + 1,
                DigestEnvelopeState.READY,
                current.member_receipts,
                current.member_associations,
                current.delivery_attempts,
            )
            save_envelope(unit, updated, expected_revision=expected_revision)
            return updated

        return await self.database.executor.run_transaction(
            _run, begin_mode="IMMEDIATE"
        )
