"""Subscription snapshots and their bounded, transaction-local reclamation."""

from __future__ import annotations

from datetime import datetime

from ...core.contracts.validation_boundary import validate_contract
from ...core.ports import UniqueConstraintViolation
from ...yomihime_game_link_sdk.subscriptions import Observation, ObservationCompleteness
from . import snapshot_parts
from .snap_layout import record_array


def save_snapshot(unit, observation, job_key, encode, *, source_id=None):
    # During the transition an old cursor can still refer to an ID in the
    # legacy store. Never permit a new snapshot to rebind that identity.
    if unit.execute(
        "SELECT 1 FROM b04_observations WHERE observation_id=?",
        (observation.observation_id,),
    ).fetchone():
        raise UniqueConstraintViolation("observation")
    payload = observation.payload
    if source_id is not None:
        payload = dict(payload)
        if payload.pop("source_observation_id") != source_id:
            raise ValueError("projection source mismatch")
    packed = snapshot_parts.pack_payload(
        unit,
        record_array(observation.key),
        job_key,
        observation.observation_id,
        payload,
        encode,
    )
    serialized = encode(packed)
    unit.execute(
        "INSERT INTO collection_snapshots(snapshot_id,job_key,data_version,completeness,"
        "source_observed_at,collected_at,covered_ids_json,payload_json,payload_bytes,source_snapshot_id,shared_records) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            observation.observation_id,
            job_key,
            observation.data_version,
            observation.completeness.value,
            observation.source_observed_at.isoformat()
            if observation.source_observed_at
            else None,
            observation.collected_at.isoformat(),
            encode(observation.covered_ids),
            serialized,
            len(serialized.encode("utf-8")),
            source_id,
            int(packed is not payload),
        ),
    )


def read_snapshot(unit, key, job_key, snapshot_id, legacy_id, decode):
    if snapshot_id is None:
        if legacy_id is None:
            return None
        row = unit.execute(
            "SELECT observation_json FROM b04_observations WHERE observation_id=? AND job_key=?",
            (legacy_id, job_key),
        ).fetchone()
        if row is not None:
            observation = decode(row[0])
            if observation.key == key and observation.observation_id == legacy_id:
                return observation
        raise ValueError("legacy snapshot is unavailable for this collection")
    row = unit.execute(
        "SELECT * FROM collection_snapshots WHERE snapshot_id=? AND job_key=?",
        (snapshot_id, job_key),
    ).fetchone()
    if row is None:
        raise ValueError("snapshot is unavailable for this collection")
    payload = decode(row["payload_json"])
    if row["shared_records"]:
        payload = snapshot_parts.unpack_payload(
            unit, record_array(key), job_key, snapshot_id, payload, decode
        )
    if row["source_snapshot_id"] is not None:
        payload["source_observation_id"] = row["source_snapshot_id"]
    return validate_contract(
        Observation(
            snapshot_id,
            key,
            row["data_version"],
            datetime.fromisoformat(row["source_observed_at"])
            if row["source_observed_at"]
            else None,
            datetime.fromisoformat(row["collected_at"]),
            ObservationCompleteness(row["completeness"]),
            decode(row["covered_ids_json"]),
            payload,
        )
    )


def prune_snapshots(unit, limit, *, foreground=False):
    if type(limit) is not int or not 1 <= limit <= 128:
        raise ValueError("snapshot reclamation limit must be 1..128")
    rows = unit.execute(
        "SELECT snapshot_id FROM snapshot_gc ORDER BY rowid LIMIT ?", (limit,)
    ).fetchall()
    deleted = 0
    total_bytes = 0
    for (snapshot_id,) in rows:
        row = unit.execute(
            "SELECT payload_bytes FROM collection_snapshots WHERE snapshot_id=? "
            "AND NOT EXISTS (SELECT 1 FROM b04_collection_jobs WHERE current_snapshot_id=?) "
            "AND NOT EXISTS (SELECT 1 FROM b04_evaluation_states WHERE snapshot_id=?) "
            "AND NOT EXISTS (SELECT 1 FROM collection_snapshots WHERE source_snapshot_id=?)",
            (snapshot_id,) * 4,
        ).fetchone()
        if row is not None:
            # A large old payload belongs to the independent maintenance pass.
            # Keep its work item durable across cancellation or shutdown.
            if foreground and row[0] > 256 * 1024:
                break
            if deleted and total_bytes + row[0] > 4 * 1024 * 1024:
                break
            unit.execute(
                "DELETE FROM collection_snapshots WHERE snapshot_id=?", (snapshot_id,)
            )
            total_bytes += row[0]
            deleted += 1
        unit.execute("DELETE FROM snapshot_gc WHERE snapshot_id=?", (snapshot_id,))
    if not foreground:
        snapshot_parts.prune_parts(unit, limit)
    return deleted
