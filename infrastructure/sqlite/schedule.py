"""Atomic collection claims, evaluation commits and scheduler checkpoints."""

from __future__ import annotations

import hashlib
import json
import secrets
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping

from ...core.contracts.subscriptions import (
    DigestMemberAssociation,
    DigestWindow,
    DueCollectionJob,
    DueJobCursor,
    ObservationCursor,
    ObservationEvaluationCommit,
    SubscriptionEvaluationSnapshot,
    SubscriptionRecord,
)
from ...core.contracts.validation_boundary import validate_contract
from ...core.ports import (
    BackgroundFence,
    BackgroundJob,
    CollectionRunRequest,
    EvaluationCheckpoint,
    ExecutionLease,
    SubscriptionGateBinding,
)
from ...yomihime_game_link_sdk.display import (
    DigestMember,
    Privacy,
)
from ...yomihime_game_link_sdk.storage import OwnershipKind
from ...yomihime_game_link_sdk.subscriptions import (
    CollectionKey,
    DstFoldPolicy,
    DstGapPolicy,
    Observation,
    ObservationCompleteness,
)
from . import snapshots as collection_snapshots
from .database import SQLiteDatabase, SQLiteUnitOfWork
from .sub_rows import (
    Repository,
    StaleEvaluationCommit,
    StoredDateTime,
    dump_row,
    insert_digest_member,
    iso_time,
    job_key,
    key_json,
    load_row,
    put_job,
    read_record,
    read_subscription_fence,
    route_key,
    row_fence,
    suppress_public_event,
    upsert_event,
    utc_instant,
)


def _attach_public_event(unit, event, record, collected_at):
    """Attach an exact event in the same observation transaction as its state."""
    contribution = event.public_contribution
    if contribution is None:
        return
    if (
        record.collection_key.scope.kind is not OwnershipKind.PUBLIC
        or event.display_data.privacy is not Privacy.PUBLIC
        or event.grant is not None
    ):
        raise ValueError("public aggregate cannot include private observations")
    identity = dump_row((record.module_id, event.recipient, event.event_key))
    prior_identity = unit.execute(
        "SELECT window_id FROM b04_public_event_identity WHERE business_key=?",
        (identity,),
    ).fetchone()
    window_id = (
        prior_identity[0]
        if prior_identity is not None
        else ("public-event:v1:" + hashlib.sha256(identity.encode("utf-8")).hexdigest())
    )
    route = route_key(event.recipient)
    if unit.execute(
        "SELECT 1 FROM b04_retired_public_events WHERE window_id=? AND recipient_key=?",
        (window_id, route),
    ).fetchone():
        suppress_public_event(unit, window_id, event, "sealed_membership", collected_at)
        return
    existing_member = unit.execute(
        "SELECT 1 FROM b04_digest_members WHERE window_id=? AND recipient_key=? AND subscription_id=? AND subscription_revision=? AND event_key=? AND event_version=?",
        (
            window_id,
            route,
            event.subscription_id,
            event.subscription_revision,
            event.event_key,
            event.event_version,
        ),
    ).fetchone()
    if existing_member is not None:
        return
    sealed = unit.execute(
        "SELECT 1 FROM b04_digest_envelopes WHERE window_id=? AND recipient_key=?",
        (window_id, route),
    ).fetchone()
    count = unit.execute(
        "SELECT COUNT(*) FROM b04_digest_members WHERE window_id=? AND recipient_key=?",
        (window_id, route),
    ).fetchone()[0]
    if sealed is not None or count >= 100:
        reason = "sealed_membership" if sealed is not None else "member_limit"
        suppress_public_event(unit, window_id, event, reason, collected_at)
        return
    # Same contribution key from different owners must agree before any send.
    for row in unit.execute(
        "SELECT association_json FROM b04_digest_members WHERE window_id=? AND recipient_key=?",
        (window_id, route),
    ).fetchall():
        prior = load_row(row[0]).event.public_contribution
        if (
            prior is not None
            and prior.contribution_key == contribution.contribution_key
            and prior != contribution
        ):
            raise ValueError("contradictory public aggregate contribution")
    if (
        unit.execute(
            "SELECT 1 FROM b04_digest_windows WHERE window_id=?", (window_id,)
        ).fetchone()
        is None
    ):
        window = DigestWindow(
            window_id,
            "UTC",
            "public-event",
            collected_at - timedelta(seconds=1),
            collected_at,
            collected_at + timedelta(seconds=30),
            DstFoldPolicy.FIRST_OCCURRENCE,
            DstGapPolicy.SKIP,
            (),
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
                dump_row(window),
            ),
        )
    unit.execute(
        "INSERT OR IGNORE INTO b04_public_event_identity VALUES (?,?)",
        (identity, window_id),
    )
    member = DigestMember(
        event.subscription_id,
        event.subscription_revision,
        event.event_key,
        event.event_version,
    )
    insert_digest_member(
        unit, DigestMemberAssociation(window_id, event.recipient, member, event)
    )


def _read_background_fence(
    unit: SQLiteUnitOfWork, key: CollectionKey
) -> BackgroundFence | None:
    """Attest manifest registration, ordinary config and runtime intent atomically."""
    if key.scope.kind is not OwnershipKind.PUBLIC:
        return None
    row = unit.execute(
        "SELECT * FROM b04_background_jobs WHERE job_key=?", (job_key(key),)
    ).fetchone()
    if row is None or row["active"] != 1 or row["module_id"] != key.module_id:
        return None
    package_id, module_id = key.module_id.split("/", 1)
    intent = unit.execute(
        "SELECT desired_enabled,intent_revision FROM module_runtime_intents WHERE package_id=? AND module_id=?",
        (package_id, module_id),
    ).fetchone()
    config = unit.execute(
        "SELECT revision FROM config_state WHERE principal_id=? AND module_id=?",
        (row["config_principal_id"], key.module_id),
    ).fetchone()
    if (
        intent is None
        or intent["desired_enabled"] != 1
        or intent["intent_revision"] != row["intent_revision"]
        or config is None
        or config["revision"] != row["config_revision"]
    ):
        return None
    return BackgroundFence(row["generation"], row["intent_revision"])


class SQLiteSchedulerRepository(Repository):
    async def has_snapshot_backlog(self) -> bool:
        return await self.database.executor.run_read(
            lambda unit: bool(
                unit.execute(
                    "SELECT EXISTS(SELECT 1 FROM snapshot_gc LIMIT 1) "
                    "OR EXISTS(SELECT 1 FROM snapshot_part_gc LIMIT 1)"
                ).fetchone()[0]
            )
        )

    async def prune_snapshots(self, limit: int = 128) -> int:
        return await self.database.executor.run_transaction(
            lambda unit: collection_snapshots.prune_snapshots(unit, limit),
            begin_mode="IMMEDIATE",
        )

    def __init__(
        self,
        database: SQLiteDatabase | str | Path,
        *,
        utc_clock: Callable[[], datetime] | None = None,
        subscription_gate_bindings: Mapping[str, SubscriptionGateBinding] | None = None,
    ) -> None:
        super().__init__(
            database, subscription_gate_bindings=subscription_gate_bindings
        )
        if utc_clock is None:

            def current_utc_time() -> datetime:
                return datetime.now(UTC)

            utc_clock = current_utc_time
        if not callable(utc_clock):
            raise TypeError("utc_clock must be callable")
        self._utc_clock = utc_clock

    async def public_activity(self, module_id, schedules, *, now):
        """Bounded metadata for declared collectors, with no payloads or row IDs."""
        at = iso_time(utc_instant(now, "now"))

        def read(unit: SQLiteUnitOfWork):
            # Keep a diagnostic read from monopolizing the runtime executor if
            # a database has accumulated more rows than this inspection needs.
            steps = 0

            def abort_over_budget():
                nonlocal steps
                steps += 1000
                return int(steps > 1_000_000)

            unit.connection.set_progress_handler(abort_over_budget, 1000)
            try:
                binding = self._subscription_gate_bindings.get(module_id)
                fence = read_subscription_fence(unit, binding)
                rows = [
                    self._public_collector_activity(
                        unit, module_id, schedule, at, fence
                    )
                    for schedule in schedules
                ]
                return {
                    "persisted_gate_admitted": fence is not None,
                    "collectors": rows,
                }
            finally:
                unit.connection.set_progress_handler(None, 0)

        return await self.database.executor.run_read(read)

    @staticmethod
    def _public_collector_activity(unit, module_id, schedule, at, fence):
        rows = unit.execute(
            """
            WITH matching_jobs AS (
                SELECT job_key, due_at, lease_token, lease_expires_at,
                       coalesce(current_snapshot_id, observation_id) AS observation_id
                  FROM b04_collection_jobs
                 WHERE scope_kind='public'
                   AND json_extract(key_json,'$.fields.module_id')=?1
                   AND json_extract(key_json,'$.fields.collector_id')=?2
                   AND json_extract(key_json,'$.fields.source_id')=?3
                   AND json_extract(key_json,'$.fields.key_version')=?4
            ), active_subscriptions AS (
                SELECT s.subscription_id, s.revision, sj.job_key
                  FROM b04_subscriptions s
                  LEFT JOIN b04_subscription_jobs sj
                    ON sj.subscription_id=s.subscription_id
                   AND sj.subscription_revision=s.revision
                 WHERE s.scope_kind='public' AND s.status='active'
                   AND json_extract(s.record_json,'$.fields.collection_key.fields.module_id')=?1
                   AND json_extract(s.record_json,'$.fields.collection_key.fields.collector_id')=?2
                   AND json_extract(s.record_json,'$.fields.collection_key.fields.source_id')=?3
                   AND json_extract(s.record_json,'$.fields.collection_key.fields.key_version')=?4
            ), deliveries AS (
                SELECT COUNT(CASE WHEN e.state='pending' THEN 1 END) AS pending,
                       COUNT(CASE WHEN e.state='sending' THEN 1 END) AS sending,
                       COUNT(CASE WHEN e.state='sent' THEN 1 END) AS sent,
                       COUNT(CASE WHEN e.state='failed' THEN 1 END) AS failed,
                       COUNT(CASE WHEN e.state='failed' AND e.retry_at<=?5 THEN 1 END) AS failed_retry_due,
                       COUNT(CASE WHEN e.state='unknown' THEN 1 END) AS unknown,
                       COUNT(CASE WHEN e.state='cancelled' THEN 1 END) AS cancelled
                  FROM active_subscriptions a
                  JOIN b04_delivery_events e
                    ON e.subscription_id=a.subscription_id AND e.subscription_revision=a.revision
            )
            SELECT COUNT(*) AS jobs,
                   COUNT(due_at) AS scheduled_jobs,
                   COUNT(CASE WHEN due_at<=?5 THEN 1 END) AS due_jobs,
                   COUNT(CASE WHEN due_at<=?5 AND
                       (lease_token IS NULL OR lease_expires_at<=?5) THEN 1 END) AS due_without_live_lease,
                   COUNT(CASE WHEN lease_token IS NOT NULL AND lease_expires_at>?5 THEN 1 END) AS live_leases,
                   COUNT(CASE WHEN lease_token IS NOT NULL AND lease_expires_at<=?5 THEN 1 END) AS expired_leases,
                   COUNT(observation_id) AS jobs_with_observations,
                   (SELECT COUNT(*) FROM active_subscriptions) AS active_subscriptions,
                   (SELECT COUNT(*) FROM active_subscriptions a JOIN matching_jobs j
                       ON j.job_key=a.job_key) AS linked_subscriptions,
                   (SELECT COUNT(*) FROM active_subscriptions a JOIN b04_evaluation_states e
                       ON e.subscription_id=a.subscription_id) AS subscriptions_with_checkpoints,
                   (SELECT COUNT(*) FROM active_subscriptions a JOIN b04_evaluation_states e
                       ON e.subscription_id=a.subscription_id
                      WHERE e.gate_revision=?6 AND e.intent_revision=?7) AS subscriptions_with_current_checkpoints,
                   (SELECT json_object('pending',pending,'sending',sending,'sent',sent,
                       'failed',failed,'failed_retry_due',failed_retry_due,
                       'unknown',unknown,'cancelled',cancelled) FROM deliveries) AS delivery_counts
              FROM matching_jobs
            """,
            (
                module_id,
                schedule.collector_id,
                schedule.source_id,
                schedule.key_version,
                at,
                None if fence is None else fence.gate_revision,
                None if fence is None else fence.intent_revision,
            ),
        ).fetchone()
        counts = dict(rows)
        deliveries = json.loads(counts.pop("delivery_counts"))
        return {
            "collector_id": schedule.collector_id,
            "source_id": schedule.source_id,
            "trigger": schedule.trigger.value,
            **counts,
            "delivery_events": deliveries,
        }

    async def reconcile_background_jobs(
        self, jobs: tuple[BackgroundJob, ...], *, now: datetime
    ) -> None:
        now = utc_instant(now, "now")
        if (
            type(jobs) is not tuple
            or len(jobs) > 2048
            or any(type(job) is not BackgroundJob for job in jobs)
        ):
            raise ValueError("background registration budget exceeded")
        keys = tuple(job_key(job.key) for job in jobs)
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate background collection keys")

        def reconcile(unit):
            retained = set()
            for item, job in zip(jobs, keys):
                package_id, module_id = item.key.module_id.split("/", 1)
                intent = unit.execute(
                    "SELECT desired_enabled,intent_revision FROM module_runtime_intents WHERE package_id=? AND module_id=?",
                    (package_id, module_id),
                ).fetchone()
                config = unit.execute(
                    "SELECT revision FROM config_state WHERE principal_id=? AND module_id=?",
                    (item.config_target.principal_id, item.config_target.module_id),
                ).fetchone()
                if (
                    intent is None
                    or intent["desired_enabled"] != 1
                    or config is None
                    or config["revision"] != item.config_revision
                ):
                    continue
                if (
                    unit.execute(
                        "SELECT 1 FROM b04_subscription_jobs WHERE job_key=?", (job,)
                    ).fetchone()
                    is not None
                ):
                    raise ValueError("background job cannot replace subscription work")
                put_job(unit, item.key)
                old = unit.execute(
                    "SELECT * FROM b04_background_jobs WHERE job_key=?", (job,)
                ).fetchone()
                work = unit.execute(
                    "SELECT * FROM b04_collection_jobs WHERE job_key=?", (job,)
                ).fetchone()
                unchanged = (
                    old is not None
                    and old["active"] == 1
                    and old["config_principal_id"] == item.config_target.principal_id
                    and old["config_revision"] == item.config_revision
                    and old["declaration_digest"] == item.declaration_digest
                    and old["intent_revision"] == intent["intent_revision"]
                    and work["cadence_seconds"] == item.cadence_seconds
                )
                retained.add(job)
                if unchanged:
                    continue
                generation = 1 if old is None else old["generation"] + 1
                due_at = now
                if old is not None and old["active"] == 1:
                    previous = collection_snapshots.read_snapshot(
                        unit,
                        item.key,
                        job,
                        work["current_snapshot_id"],
                        work["observation_id"],
                        load_row,
                    )
                    if previous is not None:
                        due_at = max(
                            now,
                            previous.collected_at
                            + timedelta(seconds=item.cadence_seconds),
                        )
                unit.execute(
                    "INSERT INTO b04_background_jobs VALUES (?,?,?,?,?,?,?,1) ON CONFLICT(job_key) DO UPDATE SET "
                    "config_principal_id=excluded.config_principal_id,config_revision=excluded.config_revision,"
                    "declaration_digest=excluded.declaration_digest,intent_revision=excluded.intent_revision,generation=excluded.generation,active=1",
                    (
                        job,
                        item.key.module_id,
                        item.config_target.principal_id,
                        item.config_revision,
                        item.declaration_digest,
                        intent["intent_revision"],
                        generation,
                    ),
                )
                unit.execute(
                    "UPDATE b04_collection_jobs SET due_at=?,cadence_seconds=?,config_revision=?,lease_token=NULL,lease_expires_at=NULL WHERE job_key=?",
                    (iso_time(due_at), item.cadence_seconds, item.config_revision, job),
                )
            for row in unit.execute(
                "SELECT job_key FROM b04_background_jobs WHERE active=1"
            ).fetchall():
                if row["job_key"] not in retained:
                    unit.execute(
                        "UPDATE b04_background_jobs SET active=0,generation=generation+1 WHERE job_key=?",
                        (row["job_key"],),
                    )
                    unit.execute(
                        "UPDATE b04_collection_jobs SET due_at=NULL,lease_token=NULL,lease_expires_at=NULL WHERE job_key=?",
                        (row["job_key"],),
                    )

        await self.database.executor.run_transaction(reconcile, begin_mode="IMMEDIATE")

    async def previous_background_observation(
        self, lease: ExecutionLease
    ) -> Observation | None:
        if lease.background_fence is None:
            return None

        def read(unit):
            if _read_background_fence(unit, lease.key) != lease.background_fence:
                return None
            row = unit.execute(
                "SELECT current_snapshot_id,observation_id FROM b04_collection_jobs WHERE job_key=? AND lease_token=?",
                (job_key(lease.key), lease.token),
            ).fetchone()
            if row is None:
                return None
            return collection_snapshots.read_snapshot(
                unit, lease.key, job_key(lease.key), row[0], row[1], load_row
            )

        return await self.database.executor.run_read(read)

    async def previous_observation(self, lease: ExecutionLease) -> Observation | None:
        """Read the collection's last committed sample under its exact live lease."""

        def read(unit):
            current = read_subscription_fence(
                unit, self._subscription_gate_bindings.get(lease.key.module_id)
            )
            row = unit.execute(
                "SELECT * FROM b04_collection_jobs WHERE job_key=?",
                (job_key(lease.key),),
            ).fetchone()
            if (
                row is None
                or current != lease.subscription_fence
                or row_fence(row) != current
                or row["lease_token"] != lease.token
                or row["key_json"] != key_json(lease.key)
                or row["config_revision"] != lease.config_revision
                or row["module_epoch"] != lease.module_epoch
                or row["registry_revision"] != lease.registry_revision
                or StoredDateTime.fromisoformat(row["lease_expires_at"])
                <= utc_instant(self._utc_clock(), "utc_clock")
            ):
                return None
            return collection_snapshots.read_snapshot(
                unit,
                lease.key,
                job_key(lease.key),
                row["current_snapshot_id"],
                row["observation_id"],
                load_row,
            )

        return await self.database.executor.run_read(read)

    async def public_event_candidates(self, source: SubscriptionRecord):
        """Core-only restricted view; never supplied to an extension service."""
        if (
            source.collection_key.scope.kind is not OwnershipKind.PUBLIC
            or source.grant is not None
        ):
            return ()

        def read(unit):
            rows = unit.execute(
                "SELECT record_json FROM b04_subscriptions WHERE status='active' AND scope_kind='public' "
                "AND json_extract(record_json,'$.fields.module_id')=? "
                "AND json_extract(record_json,'$.fields.type_id')=? "
                "AND json_extract(record_json,'$.fields.collection_key.fields.source_id')=? "
                "AND json_extract(record_json,'$.fields.recipient')=json(?) ORDER BY subscription_id LIMIT 101",
                (
                    source.module_id,
                    source.type_id,
                    source.collection_key.source_id,
                    dump_row(source.recipient),
                ),
            ).fetchall()
            if len(rows) > 100:
                raise ValueError(
                    "public event target membership exceeds bounded projection"
                )
            return tuple(load_row(row[0]) for row in rows)

        return await self.database.executor.run_read(read)

    async def claim_due(
        self, request: CollectionRunRequest, *, now: datetime
    ) -> ExecutionLease | None:
        now = now.astimezone(UTC)

        def _run(unit: SQLiteUnitOfWork) -> Any:
            background = (
                _read_background_fence(unit, request.key)
                if request.background
                else None
            )
            if request.background:
                if background is None:
                    return None
                marker = unit.execute(
                    "SELECT config_revision FROM b04_background_jobs WHERE job_key=?",
                    (job_key(request.key),),
                ).fetchone()
                if marker["config_revision"] != request.config_revision:
                    return None
                fence = None
            else:
                if (
                    unit.execute(
                        "SELECT 1 FROM b04_background_jobs WHERE job_key=?",
                        (job_key(request.key),),
                    ).fetchone()
                    is not None
                ):
                    return None
                fence = read_subscription_fence(
                    unit, self._subscription_gate_bindings.get(request.key.module_id)
                )
                if fence is None:
                    return None
            job = put_job(unit, request.key)
            row = unit.execute(
                "SELECT due_at,lease_token,lease_expires_at FROM b04_collection_jobs WHERE job_key=?",
                (job,),
            ).fetchone()
            stored_due = (
                None
                if row["due_at"] is None
                else StoredDateTime.fromisoformat(row["due_at"])
            )
            if (
                request.due_at > now
                or stored_due is not None
                and stored_due > now
                or row["lease_token"] is not None
                and StoredDateTime.fromisoformat(row["lease_expires_at"]) > now
            ):
                return None
            token = secrets.token_urlsafe(24).replace("/", "_")
            duration = (
                request.cadence_seconds
                if not request.background
                else min(request.lease_seconds or 60.0, 3600.0)
            )
            expires = now + timedelta(seconds=duration)
            unit.execute(
                "UPDATE b04_collection_jobs SET due_at=?,cadence_seconds=?,config_revision=?,module_epoch=?,registry_revision=?,lease_token=?,lease_expires_at=?,gate_revision=?,intent_revision=? WHERE job_key=?",
                (
                    iso_time(request.due_at),
                    request.cadence_seconds,
                    request.config_revision,
                    request.module_epoch,
                    request.registry_revision,
                    token,
                    iso_time(expires),
                    None if fence is None else fence.gate_revision,
                    None if fence is None else fence.intent_revision,
                    job,
                ),
            )
            return ExecutionLease(
                request.key,
                token,
                request.config_revision,
                request.module_epoch,
                request.registry_revision,
                expires,
                fence,
                background,
            )

        return await self.database.executor.run_transaction(
            _run, begin_mode="IMMEDIATE"
        )

    async def is_current(self, lease: ExecutionLease, *, now: datetime) -> bool:
        now = utc_instant(now, "now")
        job = job_key(lease.key)
        expected_key = key_json(lease.key)

        def _run(unit: SQLiteUnitOfWork) -> bool:
            row = unit.execute(
                "SELECT key_json,config_revision,module_epoch,registry_revision,"
                "lease_token,lease_expires_at,gate_revision,intent_revision FROM b04_collection_jobs WHERE job_key=?",
                (job,),
            ).fetchone()
            if row is None or row["key_json"] != expected_key:
                return False
            if lease.background_fence is not None:
                if _read_background_fence(unit, lease.key) != lease.background_fence:
                    return False
            else:
                current = read_subscription_fence(
                    unit, self._subscription_gate_bindings.get(lease.key.module_id)
                )
                if (
                    current is None
                    or lease.subscription_fence != current
                    or row_fence(row) != current
                ):
                    return False
            expires_at = row["lease_expires_at"]
            if expires_at is None:
                return False
            try:
                persisted_expiry = StoredDateTime.fromisoformat(expires_at)
            except (TypeError, ValueError):
                return False
            if (
                persisted_expiry.tzinfo is None
                or persisted_expiry.utcoffset() is None
                or persisted_expiry.utcoffset().total_seconds() != 0
            ):
                return False
            return (
                row["lease_token"] == lease.token
                and row["config_revision"] == lease.config_revision
                and row["module_epoch"] == lease.module_epoch
                and row["registry_revision"] == lease.registry_revision
                and persisted_expiry.astimezone(UTC) == lease.expires_at
                and persisted_expiry.astimezone(UTC) > now
            )

        return await self.database.executor.run_read(_run)

    async def list_due_jobs(
        self, *, now: datetime, limit: int, after_cursor: DueJobCursor | None = None
    ) -> tuple[DueCollectionJob, ...]:
        now = utc_instant(now, "now")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be a positive integer")

        def _run(unit: SQLiteUnitOfWork) -> Any:
            sql = (
                "SELECT j.key_json,j.job_key,j.due_at,j.cadence_seconds,j.config_revision "
                "FROM b04_collection_jobs j WHERE j.due_at IS NOT NULL AND j.due_at<=? "
                "AND (j.lease_token IS NULL OR j.lease_expires_at<=?) "
                "AND j.cadence_seconds IS NOT NULL AND j.config_revision IS NOT NULL "
                "AND (EXISTS (SELECT 1 FROM b04_subscription_jobs sj JOIN b04_subscriptions s USING(subscription_id) "
                "WHERE sj.job_key=j.job_key AND s.status='active' AND sj.subscription_revision=s.revision) "
                "OR EXISTS (SELECT 1 FROM b04_background_jobs bg "
                "JOIN config_state c ON c.principal_id=bg.config_principal_id AND c.module_id=bg.module_id "
                "JOIN module_runtime_intents mi ON bg.module_id=mi.package_id||'/'||mi.module_id "
                "WHERE bg.job_key=j.job_key AND bg.active=1 AND c.revision=bg.config_revision "
                "AND mi.desired_enabled=1 AND mi.intent_revision=bg.intent_revision))"
            )
            parameters: list[object] = [iso_time(now), iso_time(now)]
            if after_cursor is not None:
                sql += " AND (j.due_at>? OR (j.due_at=? AND j.job_key>?))"
                parameters.extend(
                    (
                        iso_time(after_cursor.due_at),
                        iso_time(after_cursor.due_at),
                        after_cursor.job_key,
                    )
                )
            sql += " ORDER BY j.due_at,j.job_key LIMIT ?"
            parameters.append(limit)
            rows = unit.execute(sql, tuple(parameters)).fetchall()
            return tuple(
                DueCollectionJob(
                    load_row(row["key_json"]),
                    StoredDateTime.fromisoformat(row["due_at"]),
                    float(row["cadence_seconds"]),
                    int(row["config_revision"]),
                    row["job_key"],
                )
                for row in rows
            )

        return await self.database.executor.run_read(_run)

    async def current_evaluation(
        self, subscription_id: str, collection_key: CollectionKey
    ) -> SubscriptionEvaluationSnapshot | None:
        validate_contract(collection_key)
        checkpoint = await self.current_checkpoint(subscription_id, collection_key)
        return None if checkpoint is None else checkpoint.snapshot

    async def current_checkpoint(
        self, subscription_id: str, collection_key: CollectionKey
    ) -> EvaluationCheckpoint | None:
        validate_contract(collection_key)

        def _run(unit: SQLiteUnitOfWork) -> Any:
            row = unit.execute(
                "SELECT record_json FROM b04_subscriptions WHERE subscription_id=?",
                (subscription_id,),
            ).fetchone()
            record = read_record(row)
            if record is None or record.collection_key != collection_key:
                return None
            state_row = unit.execute(
                "SELECT state_json,cursor_json,revision,gate_revision,intent_revision,snapshot_id FROM b04_evaluation_states WHERE subscription_id=?",
                (subscription_id,),
            ).fetchone()
            if state_row is None:
                return EvaluationCheckpoint(
                    SubscriptionEvaluationSnapshot(record, None, None, None), None, None
                )
            state = load_row(state_row[0])
            snapshot_id = state_row["snapshot_id"]
            cursor = load_row(state_row["cursor_json"]) if snapshot_id is None else None
            if snapshot_id is None and not isinstance(cursor, ObservationCursor):
                raise ValueError("stored evaluation cursor is invalid")
            observation = collection_snapshots.read_snapshot(
                unit,
                collection_key,
                job_key(collection_key),
                snapshot_id,
                cursor.observation_id if cursor is not None else None,
                load_row,
            )
            if cursor is None:
                cursor = ObservationCursor(
                    observation.observation_id,
                    observation.data_version,
                    observation.completeness,
                    observation.covered_ids,
                )
            return EvaluationCheckpoint(
                SubscriptionEvaluationSnapshot(record, state, cursor, observation),
                state_row["revision"],
                row_fence(state_row),
            )

        return await self.database.executor.run_read(_run)

    async def commit_observation(
        self,
        lease: ExecutionLease,
        observation: Observation,
        *,
        next_due_at: datetime | None = None,
    ) -> bool:
        validate_contract(observation)
        return await self.commit_observation_with_evaluations(
            lease,
            ObservationEvaluationCommit(observation, ()),
            next_due_at=next_due_at,
        )

    async def commit_observation_with_evaluations(
        self,
        lease: ExecutionLease,
        commit: ObservationEvaluationCommit,
        *,
        next_due_at: datetime | None = None,
        commit_guard=None,
    ) -> bool:
        observation = commit.observation
        if commit_guard is not None and not callable(commit_guard):
            raise TypeError("commit guard must be callable")
        if lease.key != observation.key:
            return False
        if next_due_at is not None:
            next_due_at = utc_instant(next_due_at, "next_due_at")
            if next_due_at <= observation.collected_at.astimezone(UTC):
                raise ValueError("next_due_at must be later than collection time")
        try:

            def _run(unit: SQLiteUnitOfWork) -> Any:
                if commit_guard is not None:
                    with commit_guard():
                        pass
                job = job_key(lease.key)
                row = unit.execute(
                    "SELECT * FROM b04_collection_jobs WHERE job_key=?", (job,)
                ).fetchone()
                committed_at = utc_instant(self._utc_clock(), "utc_clock")
                current = read_subscription_fence(
                    unit, self._subscription_gate_bindings.get(lease.key.module_id)
                )
                if lease.background_fence is not None:
                    if (
                        commit.subscriptions
                        or _read_background_fence(unit, lease.key)
                        != lease.background_fence
                    ):
                        return False
                    current = None
                elif (
                    current is None
                    or lease.subscription_fence != current
                    or row_fence(row) != current
                ):
                    return False
                if (
                    row is None
                    or row["key_json"] != key_json(lease.key)
                    or row["lease_token"] != lease.token
                    or int(row["config_revision"] or 0) != lease.config_revision
                    or int(row["module_epoch"] or 0) != lease.module_epoch
                    or int(row["registry_revision"] or 0) != lease.registry_revision
                    or StoredDateTime.fromisoformat(row["lease_expires_at"])
                    <= observation.collected_at.astimezone(UTC)
                    or StoredDateTime.fromisoformat(row["lease_expires_at"])
                    <= committed_at
                ):
                    return False
                public_sources = set()
                for item in commit.subscriptions:
                    source_row = unit.execute(
                        "SELECT record_json FROM b04_subscriptions WHERE subscription_id=?",
                        (item.subscription_id,),
                    ).fetchone()
                    source_record = (
                        None if source_row is None else load_row(source_row[0])
                    )
                    if (
                        source_record is not None
                        and source_record.collection_key == lease.key
                        and source_record.collection_key.scope.kind
                        is OwnershipKind.PUBLIC
                        and any(
                            event.public_contribution is not None
                            for event in item.delivery_events
                        )
                    ):
                        public_sources.update(
                            (
                                source_record.module_id,
                                source_record.type_id,
                                dump_row(source_record.recipient),
                                event.event_key,
                            )
                            for event in item.delivery_events
                            if event.public_contribution is not None
                        )
                for item in commit.subscriptions:
                    sub = unit.execute(
                        "SELECT revision,status,record_json FROM b04_subscriptions WHERE subscription_id=?",
                        (item.subscription_id,),
                    ).fetchone()
                    link = unit.execute(
                        "SELECT job_key,subscription_revision FROM b04_subscription_jobs WHERE subscription_id=?",
                        (item.subscription_id,),
                    ).fetchone()
                    state = unit.execute(
                        "SELECT revision FROM b04_evaluation_states WHERE subscription_id=?",
                        (item.subscription_id,),
                    ).fetchone()
                    actual_state = None if state is None else int(state[0])
                    if item.projected_observation is not None:
                        if (
                            sub is None
                            or item.projected_observation.key
                            != load_row(sub["record_json"]).collection_key
                        ):
                            return False
                    projected_allowed = False
                    if sub is not None and link is not None and link["job_key"] != job:
                        candidate = load_row(sub["record_json"])
                        projected_allowed = (
                            candidate.collection_key.scope.kind is OwnershipKind.PUBLIC
                            and item.projected_observation is not None
                            and candidate.grant is None
                            and candidate.notification_mode == "instant"
                            and candidate.collection_key.source_id
                            == lease.key.source_id
                            and candidate.collection_key.collector_id
                            == lease.key.collector_id
                            and candidate.collection_key.key_version
                            == lease.key.key_version
                            and link["job_key"] == job_key(candidate.collection_key)
                            and not item.digest_members
                            and all(
                                event.public_contribution is not None
                                and event.owner_id == candidate.owner_id
                                and event.recipient == candidate.recipient
                                and event.grant is None
                                and (
                                    candidate.module_id,
                                    candidate.type_id,
                                    dump_row(candidate.recipient),
                                    event.event_key,
                                )
                                in public_sources
                                for event in item.delivery_events
                            )
                        )
                    if (
                        sub is None
                        or int(sub["revision"]) != item.subscription_revision
                        or sub["status"] != "active"
                        or link is None
                        or (link["job_key"] != job and not projected_allowed)
                        or int(link["subscription_revision"])
                        != item.subscription_revision
                        or actual_state != item.expected_state_revision
                    ):
                        return False
                    for assoc in item.digest_members:
                        if (
                            unit.execute(
                                "SELECT 1 FROM b04_digest_windows WHERE window_id=?",
                                (assoc.window_id,),
                            ).fetchone()
                            is None
                        ):
                            return False

                @contextmanager
                def guarded_commit():
                    with commit_guard() if commit_guard is not None else nullcontext():
                        # IMMEDIATE keeps token/config/fence rows stable. Fresh
                        # lease expiry applies to normal output AND safe FAILED
                        # finalization at the physical COMMIT authorization edge.
                        if StoredDateTime.fromisoformat(
                            row["lease_expires_at"]
                        ) <= utc_instant(self._utc_clock(), "utc_clock"):
                            raise StaleEvaluationCommit
                        yield

                unit.add_commit_guard(guarded_commit)
                if observation.completeness is not ObservationCompleteness.FAILED:
                    collection_snapshots.save_snapshot(unit, observation, job, dump_row)
                    for item in commit.subscriptions:
                        projected = item.projected_observation
                        if projected is not None:
                            collection_snapshots.save_snapshot(
                                unit,
                                projected,
                                job_key(projected.key),
                                dump_row,
                                source_id=observation.observation_id,
                            )
                        state_json = dump_row(item.state)
                        if item.expected_state_revision is None:
                            unit.execute(
                                "INSERT INTO b04_evaluation_states "
                                "(subscription_id,revision,state_json,cursor_json,gate_revision,intent_revision,snapshot_id) VALUES (?,?,?,'null',?,?,?)",
                                (
                                    item.subscription_id,
                                    item.state.revision,
                                    state_json,
                                    current.gate_revision,
                                    current.intent_revision,
                                    item.cursor.observation_id,
                                ),
                            )
                        else:
                            cur = unit.execute(
                                "UPDATE b04_evaluation_states SET revision=?,state_json=?,cursor_json='null',snapshot_id=?,gate_revision=?,intent_revision=? WHERE subscription_id=? AND revision=?",
                                (
                                    item.state.revision,
                                    state_json,
                                    item.cursor.observation_id,
                                    current.gate_revision,
                                    current.intent_revision,
                                    item.subscription_id,
                                    item.expected_state_revision,
                                ),
                            )
                            if cur.rowcount != 1:
                                raise StaleEvaluationCommit
                        for event in item.delivery_events:
                            upsert_event(unit, event, fence=current)
                            record_row = unit.execute(
                                "SELECT record_json FROM b04_subscriptions WHERE subscription_id=?",
                                (item.subscription_id,),
                            ).fetchone()
                            _attach_public_event(
                                unit,
                                event,
                                load_row(record_row[0]),
                                observation.collected_at,
                            )
                        for assoc in item.digest_members:
                            insert_digest_member(unit, assoc)
                    unit.execute(
                        "UPDATE b04_collection_jobs SET current_snapshot_id=?,observation_id=NULL,failure_count=0 WHERE job_key=?",
                        (observation.observation_id, job),
                    )
                else:
                    unit.execute(
                        "UPDATE b04_collection_jobs SET failure_count=failure_count+1,"
                        "last_failure_code='collection_failed',last_failure_at=? WHERE job_key=?",
                        (iso_time(observation.collected_at), job),
                    )
                collection_snapshots.prune_snapshots(unit, 1, foreground=True)
                unit.execute(
                    "UPDATE b04_collection_jobs SET lease_token=NULL,lease_expires_at=NULL,due_at=? WHERE job_key=? AND lease_token=?",
                    (
                        iso_time(
                            next_due_at
                            if next_due_at is not None
                            else observation.collected_at
                            + timedelta(seconds=float(row["cadence_seconds"]))
                        ),
                        job,
                        lease.token,
                    ),
                )
                return True

            return await self.database.executor.run_transaction(
                _run, begin_mode="IMMEDIATE"
            )
        except StaleEvaluationCommit:
            return False

    async def defer(self, lease: ExecutionLease, *, next_due_at: datetime) -> bool:
        """Release one still-current collection without advancing its checkpoint."""
        next_due_at = utc_instant(next_due_at, "next_due_at")

        def _run(unit):
            now = utc_instant(self._utc_clock(), "utc_clock")
            if next_due_at <= now:
                return False
            row = unit.execute(
                "SELECT * FROM b04_collection_jobs WHERE job_key=?",
                (job_key(lease.key),),
            ).fetchone()
            if (
                row is None
                or row["lease_token"] != lease.token
                or row["key_json"] != key_json(lease.key)
            ):
                return False
            if (
                int(row["config_revision"] or 0) != lease.config_revision
                or int(row["module_epoch"] or 0) != lease.module_epoch
                or int(row["registry_revision"] or 0) != lease.registry_revision
                or StoredDateTime.fromisoformat(row["lease_expires_at"]) <= now
            ):
                return False
            if lease.background_fence is not None:
                if _read_background_fence(unit, lease.key) != lease.background_fence:
                    return False
            elif (
                read_subscription_fence(
                    unit, self._subscription_gate_bindings.get(lease.key.module_id)
                )
                != lease.subscription_fence
                or row_fence(row) != lease.subscription_fence
            ):
                return False
            unit.execute(
                "UPDATE b04_collection_jobs SET due_at=?,lease_token=NULL,lease_expires_at=NULL WHERE job_key=? AND lease_token=?",
                (iso_time(next_due_at), job_key(lease.key), lease.token),
            )
            return True

        return await self.database.executor.run_transaction(
            _run, begin_mode="IMMEDIATE"
        )

    async def release(self, lease: ExecutionLease) -> None:
        def _run(unit: SQLiteUnitOfWork) -> Any:
            unit.execute(
                "UPDATE b04_collection_jobs SET lease_token=NULL,lease_expires_at=NULL WHERE job_key=? AND lease_token=?",
                (job_key(lease.key), lease.token),
            )

        return await self.database.executor.run_transaction(
            _run, begin_mode="IMMEDIATE"
        )
