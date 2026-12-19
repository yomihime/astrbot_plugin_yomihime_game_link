"""Recovery of references in the pre-0260 observation format."""

import asyncio
import json


class LegacyReferenceError(ValueError):
    """An unknown old checkpoint must remain intact."""


def _cursor_reference(encoded):
    try:
        cursor = json.loads(encoded)
        fields = cursor["fields"]
        if (
            set(cursor) != {"$type", "fields"}
            or cursor["$type"] != "ObservationCursor"
            or set(fields)
            != {"observation_id", "data_version", "completeness", "covered_ids"}
            or not isinstance(fields["observation_id"], str)
            or not fields["observation_id"]
            or type(fields["data_version"]) is not int
            or fields["data_version"] < 1
            or fields["completeness"]
            not in [
                {"$enum": "ObservationCompleteness", "value": value}
                for value in ("complete", "partial", "failed")
            ]
            or not isinstance(fields["covered_ids"], list)
            or any(type(item) is not str for item in fields["covered_ids"])
        ):
            raise ValueError
        return fields["observation_id"]
    except (ValueError, KeyError, TypeError):
        raise LegacyReferenceError("unknown_evaluation_cursor") from None


def retained_observations(source, *, upgraded=False):
    keep = set()
    pending = [
        row[0]
        for row in source.execute(
            "SELECT observation_id FROM b04_collection_jobs WHERE observation_id IS NOT NULL"
        )
    ]
    pending.extend(
        _cursor_reference(row[0])
        for row in source.execute(
            "SELECT cursor_json FROM b04_evaluation_states"
            + (" WHERE snapshot_id IS NULL" if upgraded else "")
        )
    )
    while pending:
        key = pending.pop()
        if key in keep:
            continue
        row = source.execute(
            "SELECT json_extract(observation_json,'$.$type'),"
            "json_extract(observation_json,'$.fields.observation_id'),"
            "json_extract(payload_json,'$.kind'),json_extract(payload_json,'$.source_observation_id'),"
            "json_extract(observation_json,'$.fields.payload.kind'),"
            "json_extract(observation_json,'$.fields.payload.source_observation_id'),"
            "json_type(payload_json,'$.subscription_id'),"
            "json_type(observation_json,'$.fields.payload.subscription_id') "
            "FROM b04_observations WHERE observation_id=?",
            (key,),
        ).fetchone()
        if row is None or row[:2] != ("Observation", key) or row[2:4] != row[4:6]:
            raise LegacyReferenceError("invalid_or_dangling_snapshot")
        keep.add(key)
        if row[6] != row[7]:
            raise LegacyReferenceError("invalid_projection_metadata")
        if row[2] == "public_event_projection" or (
            row[3] is not None and row[6] == "text"
        ):
            if not isinstance(row[3], str) or not row[3]:
                raise LegacyReferenceError("invalid_projection_source")
            pending.append(row[3])
    return keep


async def prune_legacy_observations(executor, check_current):
    """Legacy writes have retired. New checkpoints can only release old references."""
    # A one-shot cleanup yields the SQLite worker after every row. Wait until
    # all its batches finish before attempting a physical rebuild.
    async with executor.space_maintenance_lock:
        return await _prune_batches(executor, check_current)


async def _prune_batches(executor, check_current):
    check_current()
    if not await executor.run_read(
        lambda unit: unit.execute("SELECT 1 FROM b04_observations LIMIT 1").fetchone()
        is not None
    ):
        return 0
    retained = await executor.run_read(
        lambda unit: retained_observations(unit, upgraded=True)
    )
    cursor = None
    deleted = 0
    while True:
        check_current()

        def prune(unit):
            if cursor is None:
                row = unit.execute(
                    "SELECT observation_id FROM b04_observations ORDER BY observation_id LIMIT 1"
                ).fetchone()
            else:
                row = unit.execute(
                    "SELECT observation_id FROM b04_observations WHERE observation_id>? ORDER BY observation_id LIMIT 1",
                    (cursor,),
                ).fetchone()
            if row is None:
                return None, 0
            if not isinstance(row[0], str):
                raise LegacyReferenceError("invalid_observation_id")
            count = 0
            if row[0] not in retained:
                count = unit.execute(
                    "DELETE FROM b04_observations WHERE observation_id=?", (row[0],)
                ).rowcount
            return row[0], count

        cursor, count = await executor.run_transaction(prune, begin_mode="IMMEDIATE")
        if cursor is None:
            return deleted
        deleted += count
        # Some old rows individually span megabytes. Yield the only SQLite
        # worker between them and give interactive requests time to enqueue.
        await asyncio.sleep(0.025)
