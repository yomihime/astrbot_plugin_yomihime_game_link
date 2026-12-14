"""Subscription registration, job association and lifecycle transactions."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from ...core.contracts.subscriptions import (
    ActiveDigestSchedule,
    SubscriptionJobAssociation,
    SubscriptionJobChange,
    SubscriptionJobChangeKind,
    SubscriptionRecord,
    SubscriptionStatus,
)
from ...core.contracts.validation_boundary import validate_contract
from ...core.ports import (
    CollectionRunRequest,
    PersistedSubscriptionGateRead,
    RevisionConflict,
    SubscriptionFence,
    UniqueConstraintViolation,
)
from ...yomihime_game_link_sdk.subscriptions import (
    CollectionKey,
)
from .database import SQLiteUnitOfWork
from .sub_rows import (
    Repository,
    StoredDateTime,
    dump_row,
    job_key,
    key_json,
    load_row,
    put_job,
    read_record,
    read_subscription_fence,
    record_row,
    scope_values,
    utc_instant,
)


def _creation_identity(record: SubscriptionRecord) -> str | None:
    if record.creation_key is None:
        return None
    return hashlib.sha256(
        dump_row(
            (
                record.module_id,
                record.type_id,
                record.owner_id,
                record.recipient,
                record.collection_key,
                record.creation_key,
            )
        ).encode("utf-8")
    ).hexdigest()


class SQLiteSubscriptionStore(Repository):
    async def create(self, record: SubscriptionRecord) -> SubscriptionRecord:
        if record.revision != 1 or record.status is not SubscriptionStatus.ACTIVE:
            raise ValueError("subscription create requires active revision one")

        def _run(unit: SQLiteUnitOfWork) -> Any:
            try:
                record_row(unit, record)
            except UniqueConstraintViolation:
                raise UniqueConstraintViolation("subscription") from None

        await self.database.executor.run_transaction(_run, begin_mode="IMMEDIATE")
        return record

    async def revise(
        self, record: SubscriptionRecord, *, expected_revision: int
    ) -> SubscriptionRecord:
        if (
            record.revision != expected_revision + 1
            or record.status is not SubscriptionStatus.ACTIVE
        ):
            raise ValueError("subscription revise must advance an active revision")

        def _run(unit: SQLiteUnitOfWork) -> Any:
            row = unit.execute(
                "SELECT revision FROM b04_subscriptions WHERE subscription_id=?",
                (record.subscription_id,),
            ).fetchone()
            actual = None if row is None else int(row[0])
            cursor = unit.execute(
                "UPDATE b04_subscriptions SET revision=?,owner_id=?,scope_kind=?,scope_user=?,grant_id=?,grant_revision=?,status=?,record_json=? WHERE subscription_id=? AND revision=?",
                (
                    record.revision,
                    record.owner_id,
                    *scope_values(record),
                    record.status.value,
                    dump_row(record),
                    record.subscription_id,
                    expected_revision,
                ),
            )
            if cursor.rowcount != 1:
                raise RevisionConflict(
                    "subscription",
                    expected_revision,
                    expected_revision if actual is None else actual,
                )

        await self.database.executor.run_transaction(_run, begin_mode="IMMEDIATE")
        return record

    async def current(self, subscription_id: str) -> SubscriptionRecord | None:
        def _run(unit: SQLiteUnitOfWork) -> Any:
            row = unit.execute(
                "SELECT record_json FROM b04_subscriptions WHERE subscription_id=?",
                (subscription_id,),
            ).fetchone()
            return read_record(row)

        return await self.database.executor.run_read(_run)

    async def current_for_owner(
        self, subscription_id: str, owner_id: str
    ) -> SubscriptionRecord | None:
        """Read a subscription only inside its persisted owner partition."""

        def _run(unit: SQLiteUnitOfWork) -> Any:
            row = unit.execute(
                "SELECT record_json FROM b04_subscriptions WHERE subscription_id=? AND owner_id=?",
                (subscription_id, owner_id),
            ).fetchone()
            return read_record(row)

        return await self.database.executor.run_read(_run)

    async def list_for_owner(
        self, owner_id: str, *, limit: int, after_subscription_id: str | None = None
    ) -> tuple[SubscriptionRecord, ...]:
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be a positive integer")

        def _run(unit: SQLiteUnitOfWork) -> Any:
            if after_subscription_id is None:
                rows = unit.execute(
                    "SELECT record_json FROM b04_subscriptions WHERE owner_id=? AND status='active' ORDER BY subscription_id LIMIT ?",
                    (owner_id, limit),
                ).fetchall()
            else:
                rows = unit.execute(
                    "SELECT record_json FROM b04_subscriptions WHERE owner_id=? AND status='active' AND subscription_id>? ORDER BY subscription_id LIMIT ?",
                    (owner_id, after_subscription_id, limit),
                ).fetchall()
            return tuple(load_row(row[0]) for row in rows)

        return await self.database.executor.run_read(_run)

    async def list_active_digest_schedules(
        self, *, limit: int, after_subscription_id: str | None = None
    ) -> tuple[ActiveDigestSchedule, ...]:
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be a positive integer")

        def _run(unit: SQLiteUnitOfWork) -> Any:
            if after_subscription_id is None:
                rows = unit.execute(
                    "SELECT record_json FROM b04_subscriptions WHERE status='active' AND json_extract(record_json,'$.fields.type_id') IS NOT NULL AND json_extract(record_json,'$.fields.notification_mode')='digest' AND json_extract(record_json,'$.fields.digest_schedule') IS NOT NULL ORDER BY subscription_id LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = unit.execute(
                    "SELECT record_json FROM b04_subscriptions WHERE status='active' AND subscription_id>? AND json_extract(record_json,'$.fields.type_id') IS NOT NULL AND json_extract(record_json,'$.fields.notification_mode')='digest' AND json_extract(record_json,'$.fields.digest_schedule') IS NOT NULL ORDER BY subscription_id LIMIT ?",
                    (after_subscription_id, limit),
                ).fetchall()
            schedules = []
            for row in rows:
                record = load_row(row[0])
                if record.type_id is not None and record.digest_schedule is not None:
                    schedules.append(ActiveDigestSchedule(record))
            return tuple(schedules)

        return await self.database.executor.run_read(_run)

    async def cancel(
        self, subscription_id: str, *, expected_revision: int
    ) -> SubscriptionRecord:
        def _run(unit: SQLiteUnitOfWork) -> Any:
            row = unit.execute(
                "SELECT record_json FROM b04_subscriptions WHERE subscription_id=?",
                (subscription_id,),
            ).fetchone()
            current = read_record(row)
            if current is None or current.revision != expected_revision:
                raise RevisionConflict(
                    "subscription",
                    expected_revision,
                    expected_revision if current is None else current.revision,
                )
            updated = SubscriptionRecord(
                current.subscription_id,
                current.revision + 1,
                current.module_id,
                current.collection_key,
                current.owner_id,
                current.grant,
                current.recipient,
                current.notification_mode,
                current.filters,
                SubscriptionStatus.CANCELLED,
                current.type_id,
                current.digest_schedule,
            )
            unit.execute(
                "UPDATE b04_subscriptions SET revision=?,status='cancelled',record_json=? WHERE subscription_id=? AND revision=?",
                (
                    updated.revision,
                    dump_row(updated),
                    subscription_id,
                    expected_revision,
                ),
            )
            return updated

        return await self.database.executor.run_transaction(
            _run, begin_mode="IMMEDIATE"
        )


class SQLiteSubscriptionJobRepository(Repository):
    async def associate(
        self, association: SubscriptionJobAssociation, *, expected_revision: int | None
    ) -> SubscriptionJobAssociation:
        if expected_revision is None and association.association_revision != 1:
            raise ValueError(
                "first subscription-job association must start at revision one"
            )
        if (
            expected_revision is not None
            and association.association_revision != expected_revision + 1
        ):
            raise ValueError("subscription-job association must advance one revision")

        def _run(unit: SQLiteUnitOfWork) -> Any:
            job = put_job(unit, association.collection_key)
            if expected_revision is None:
                try:
                    unit.execute(
                        "INSERT INTO b04_subscription_jobs VALUES (?,?,?,?,?,?)",
                        (
                            association.subscription_id,
                            job,
                            association.subscription_revision,
                            association.association_revision,
                            association.cadence_seconds,
                            association.config_revision,
                        ),
                    )
                except UniqueConstraintViolation:
                    raise UniqueConstraintViolation("subscription-job") from None
            else:
                cursor = unit.execute(
                    "UPDATE b04_subscription_jobs SET job_key=?,subscription_revision=?,association_revision=?,cadence_seconds=?,config_revision=? WHERE subscription_id=? AND association_revision=?",
                    (
                        job,
                        association.subscription_revision,
                        association.association_revision,
                        association.cadence_seconds,
                        association.config_revision,
                        association.subscription_id,
                        expected_revision,
                    ),
                )
                if cursor.rowcount != 1:
                    row = unit.execute(
                        "SELECT association_revision FROM b04_subscription_jobs WHERE subscription_id=?",
                        (association.subscription_id,),
                    ).fetchone()
                    raise RevisionConflict(
                        "subscription-job",
                        expected_revision,
                        expected_revision if row is None else int(row[0]),
                    )

        await self.database.executor.run_transaction(_run, begin_mode="IMMEDIATE")
        return association

    async def remove(self, subscription_id: str, *, expected_revision: int) -> None:
        def _run(unit: SQLiteUnitOfWork) -> Any:
            cursor = unit.execute(
                "DELETE FROM b04_subscription_jobs WHERE subscription_id=? AND association_revision=?",
                (subscription_id, expected_revision),
            )
            if cursor.rowcount != 1:
                row = unit.execute(
                    "SELECT association_revision FROM b04_subscription_jobs WHERE subscription_id=?",
                    (subscription_id,),
                ).fetchone()
                raise RevisionConflict(
                    "subscription-job",
                    expected_revision,
                    expected_revision if row is None else int(row[0]),
                )

        return await self.database.executor.run_transaction(
            _run, begin_mode="IMMEDIATE"
        )

    async def for_collection(
        self, key: CollectionKey
    ) -> tuple[SubscriptionJobAssociation, ...]:
        validate_contract(key)

        def _run(unit: SQLiteUnitOfWork) -> Any:
            rows = unit.execute(
                "SELECT sj.subscription_id,sj.subscription_revision,sj.cadence_seconds,sj.config_revision,sj.association_revision,j.key_json FROM b04_subscription_jobs sj JOIN b04_subscriptions s USING(subscription_id) JOIN b04_collection_jobs j USING(job_key) WHERE sj.job_key=? ORDER BY sj.subscription_id",
                (job_key(key),),
            ).fetchall()
            if any(row["key_json"] != key_json(key) for row in rows):
                raise ValueError("collection key digest collision")
            return tuple(
                SubscriptionJobAssociation(
                    row["subscription_id"],
                    int(row["subscription_revision"]),
                    key,
                    float(row["cadence_seconds"]),
                    int(row["config_revision"]),
                    int(row["association_revision"]),
                )
                for row in rows
            )

        return await self.database.executor.run_read(_run)

    async def current_for_subscription(
        self, subscription_id: str
    ) -> SubscriptionJobAssociation | None:
        def _run(unit: SQLiteUnitOfWork) -> Any:
            row = unit.execute(
                "SELECT sj.subscription_id,sj.subscription_revision,sj.cadence_seconds,sj.config_revision,sj.association_revision,j.key_json FROM b04_subscription_jobs sj JOIN b04_subscriptions s USING(subscription_id) JOIN b04_collection_jobs j USING(job_key) WHERE sj.subscription_id=?",
                (subscription_id,),
            ).fetchone()
            if row is None:
                return None
            return SubscriptionJobAssociation(
                row["subscription_id"],
                int(row["subscription_revision"]),
                load_row(row["key_json"]),
                float(row["cadence_seconds"]),
                int(row["config_revision"]),
                int(row["association_revision"]),
            )

        return await self.database.executor.run_read(_run)


class SQLiteSubscriptionLifecycleRepository(Repository):
    async def read_subscription_gate_state(
        self, module_id: str
    ) -> PersistedSubscriptionGateRead:
        binding = self._subscription_gate_bindings.get(module_id)
        if binding is None:
            return PersistedSubscriptionGateRead(False, None, None, "unsupported")

        def read(unit: SQLiteUnitOfWork) -> PersistedSubscriptionGateRead:
            def invalid(reason: str) -> PersistedSubscriptionGateRead:
                return PersistedSubscriptionGateRead(True, None, None, reason)

            if (
                binding.declared
                and unit.execute(
                    "SELECT 1 FROM b04_declared_subscription_gate_registrations WHERE principal_id=? AND module_id=? AND field=?",
                    (
                        binding.target.principal_id,
                        binding.target.module_id,
                        binding.field,
                    ),
                ).fetchone()
                is None
            ):
                return invalid("initialization_invalid")

            phase = unit.execute(
                "SELECT phase FROM subscription_gate_bootstrap WHERE singleton=1"
            ).fetchone()
            marker_table = (
                "b04_declared_subscription_gates"
                if binding.declared
                else "subscription_gate_initializations"
            )
            marker = unit.execute(
                f"SELECT 1 FROM {marker_table} WHERE principal_id=? AND module_id=? AND field=?",
                (binding.target.principal_id, binding.target.module_id, binding.field),
            ).fetchone()
            if marker is None or (
                not binding.declared and (phase is None or phase[0] != "complete")
            ):
                return invalid("initialization_invalid")
            gate = unit.execute(
                "SELECT value_json,revision,subscription_transition_at FROM config_entries WHERE principal_id=? AND module_id=? AND field=?",
                (binding.target.principal_id, binding.target.module_id, binding.field),
            ).fetchone()
            if gate is None:
                return invalid("config_missing")
            try:
                enabled = json.loads(gate["value_json"])
            except (TypeError, ValueError):
                return invalid("config_invalid")
            if type(enabled) is not bool:
                return invalid("config_invalid")
            intent = unit.execute(
                "SELECT desired_enabled,intent_revision,updated_at FROM module_runtime_intents WHERE package_id=? AND module_id=?",
                (binding.package_id, binding.module_id),
            ).fetchone()
            try:
                if (
                    intent is None
                    or type(intent["desired_enabled"]) is not int
                    or intent["desired_enabled"] not in (0, 1)
                ):
                    return invalid("fence_invalid")
                SubscriptionFence(gate["revision"], intent["intent_revision"])
                intent_enabled = intent["desired_enabled"] == 1
                if enabled:
                    utc_instant(
                        StoredDateTime.fromisoformat(
                            gate["subscription_transition_at"]
                        ),
                        "gate cutoff",
                    )
                if intent_enabled:
                    utc_instant(
                        StoredDateTime.fromisoformat(intent["updated_at"]),
                        "intent cutoff",
                    )
            except (TypeError, ValueError, OverflowError):
                return invalid("fence_invalid")
            return PersistedSubscriptionGateRead(True, enabled, intent_enabled, None)

        return await self.database.executor.run_read(read)

    async def current_fence(self, module_id: str) -> SubscriptionFence | None:
        return await self.database.executor.run_read(
            lambda unit: read_subscription_fence(
                unit, self._subscription_gate_bindings.get(module_id)
            )
        )

    async def apply(
        self,
        change: SubscriptionJobChange,
        *,
        initial_run: CollectionRunRequest | None = None,
    ) -> SubscriptionRecord:
        if not isinstance(change, SubscriptionJobChange):
            raise TypeError("change must be a SubscriptionJobChange")
        record, assoc = change.record, change.association
        if change.kind in (
            SubscriptionJobChangeKind.CREATE,
            SubscriptionJobChangeKind.REVISE,
        ):
            if initial_run is None:
                raise ValueError("CREATE and REVISE require initial_run")
            if not isinstance(initial_run, CollectionRunRequest):
                raise TypeError("initial_run must be a CollectionRunRequest")
            initial_run.__post_init__()
            if assoc is None:
                raise ValueError("CREATE and REVISE require an association")
            if initial_run.key != assoc.collection_key:
                raise ValueError("initial_run key must match the association")
            if initial_run.cadence_seconds != assoc.cadence_seconds:
                raise ValueError("initial_run cadence must match the association")
            if initial_run.config_revision != assoc.config_revision:
                raise ValueError("initial_run config must match the association")
        elif change.kind is SubscriptionJobChangeKind.CANCEL:
            if initial_run is not None:
                raise ValueError("CANCEL cannot supply initial_run")
        else:
            raise ValueError("unsupported subscription lifecycle change")

        def _run(unit: SQLiteUnitOfWork) -> Any:
            if change.kind is SubscriptionJobChangeKind.CREATE:
                if (
                    read_subscription_fence(
                        unit, self._subscription_gate_bindings.get(record.module_id)
                    )
                    is None
                ):
                    raise PermissionError("subscription admission is unavailable")
                creation = _creation_identity(record)
                if creation is not None:
                    winner = unit.execute(
                        "SELECT s.record_json FROM b04_subscription_creation_keys c JOIN b04_subscriptions s USING(subscription_id) WHERE c.creation_key=? AND s.status='active'",
                        (creation,),
                    ).fetchone()
                    if winner is not None:
                        return load_row(winner[0])
                assert assoc is not None
                job = put_job(unit, assoc.collection_key, initial_run)
                record_row(unit, record)
                if creation is not None:
                    unit.execute(
                        "INSERT INTO b04_subscription_creation_keys VALUES (?,?)",
                        (creation, record.subscription_id),
                    )
                unit.execute(
                    "INSERT INTO b04_subscription_jobs VALUES (?,?,?,?,?,?)",
                    (
                        record.subscription_id,
                        job,
                        record.revision,
                        assoc.association_revision,
                        assoc.cadence_seconds,
                        assoc.config_revision,
                    ),
                )
            elif change.kind is SubscriptionJobChangeKind.REVISE:
                assert (
                    assoc is not None
                    and change.expected_subscription_revision is not None
                    and change.expected_association_revision is not None
                )
                job = put_job(unit, assoc.collection_key, initial_run)
                cursor = unit.execute(
                    "UPDATE b04_subscriptions SET revision=?,owner_id=?,scope_kind=?,scope_user=?,grant_id=?,grant_revision=?,status=?,record_json=? WHERE subscription_id=? AND revision=?",
                    (
                        record.revision,
                        record.owner_id,
                        *scope_values(record),
                        record.status.value,
                        dump_row(record),
                        record.subscription_id,
                        change.expected_subscription_revision,
                    ),
                )
                if cursor.rowcount != 1:
                    row = unit.execute(
                        "SELECT revision FROM b04_subscriptions WHERE subscription_id=?",
                        (record.subscription_id,),
                    ).fetchone()
                    raise RevisionConflict(
                        "subscription",
                        change.expected_subscription_revision,
                        change.expected_subscription_revision
                        if row is None
                        else int(row[0]),
                    )
                cursor = unit.execute(
                    "UPDATE b04_subscription_jobs SET job_key=?,subscription_revision=?,association_revision=?,cadence_seconds=?,config_revision=? WHERE subscription_id=? AND association_revision=?",
                    (
                        job,
                        record.revision,
                        assoc.association_revision,
                        assoc.cadence_seconds,
                        assoc.config_revision,
                        record.subscription_id,
                        change.expected_association_revision,
                    ),
                )
                if cursor.rowcount != 1:
                    row = unit.execute(
                        "SELECT association_revision FROM b04_subscription_jobs WHERE subscription_id=?",
                        (record.subscription_id,),
                    ).fetchone()
                    raise RevisionConflict(
                        "subscription-job",
                        change.expected_association_revision,
                        change.expected_association_revision
                        if row is None
                        else int(row[0]),
                    )
                unit.execute(
                    "DELETE FROM b04_subscription_creation_keys WHERE subscription_id=?",
                    (record.subscription_id,),
                )
                creation = _creation_identity(record)
                if creation is not None:
                    unit.execute(
                        "INSERT INTO b04_subscription_creation_keys VALUES (?,?)",
                        (creation, record.subscription_id),
                    )
            else:
                assert (
                    change.expected_subscription_revision is not None
                    and change.expected_association_revision is not None
                )
                existing_row = unit.execute(
                    "SELECT record_json FROM b04_subscriptions WHERE subscription_id=?",
                    (record.subscription_id,),
                ).fetchone()
                existing = read_record(existing_row)
                if (
                    existing is None
                    or existing.revision != change.expected_subscription_revision
                ):
                    raise RevisionConflict(
                        "subscription",
                        change.expected_subscription_revision,
                        change.expected_subscription_revision
                        if existing is None
                        else existing.revision,
                    )
                expected_cancelled = SubscriptionRecord(
                    existing.subscription_id,
                    record.revision,
                    existing.module_id,
                    existing.collection_key,
                    existing.owner_id,
                    existing.grant,
                    existing.recipient,
                    existing.notification_mode,
                    existing.filters,
                    SubscriptionStatus.CANCELLED,
                    existing.type_id,
                    existing.digest_schedule,
                    existing.creation_key,
                )
                if record != expected_cancelled:
                    raise ValueError(
                        "cancel cannot change subscription ownership or settings"
                    )
                cursor = unit.execute(
                    "UPDATE b04_subscriptions SET revision=?,status='cancelled',record_json=? WHERE subscription_id=? AND revision=?",
                    (
                        record.revision,
                        dump_row(record),
                        record.subscription_id,
                        change.expected_subscription_revision,
                    ),
                )
                if cursor.rowcount != 1:
                    row = unit.execute(
                        "SELECT revision FROM b04_subscriptions WHERE subscription_id=?",
                        (record.subscription_id,),
                    ).fetchone()
                    raise RevisionConflict(
                        "subscription",
                        change.expected_subscription_revision,
                        change.expected_subscription_revision
                        if row is None
                        else int(row[0]),
                    )
                cursor = unit.execute(
                    "DELETE FROM b04_subscription_jobs WHERE subscription_id=? AND association_revision=?",
                    (record.subscription_id, change.expected_association_revision),
                )
                if cursor.rowcount != 1:
                    row = unit.execute(
                        "SELECT association_revision FROM b04_subscription_jobs WHERE subscription_id=?",
                        (record.subscription_id,),
                    ).fetchone()
                    raise RevisionConflict(
                        "subscription-job",
                        change.expected_association_revision,
                        change.expected_association_revision
                        if row is None
                        else int(row[0]),
                    )
                unit.execute(
                    "DELETE FROM b04_subscription_creation_keys WHERE subscription_id=?",
                    (record.subscription_id,),
                )
            return record

        return await self.database.executor.run_transaction(
            _run, begin_mode="IMMEDIATE"
        )
