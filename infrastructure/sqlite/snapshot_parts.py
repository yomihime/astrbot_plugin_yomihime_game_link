"""Share immutable records between the live snapshots of one collection job."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping

from ...modules.snapshot_formats import record_array

_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


def pack_payload(unit, key, job_key, snapshot_id, payload, encode):
    layout = record_array(key)
    if layout is None:
        return payload
    records = payload.get(layout.field)
    if not isinstance(records, (list, tuple)):
        return payload
    refs = []
    bodies = {}
    inline = list(records)
    for position, item in enumerate(records):
        if not isinstance(item, Mapping):
            # A different array shape is an opaque payload, including arrays
            # nested by callers that resemble the storage placeholder.
            return payload
        if layout.digest_field not in item:
            continue
        digest = item[layout.digest_field]
        if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
            raise ValueError("invalid snapshot record digest")
        refs.append((snapshot_id, position, job_key, digest))
        bodies[digest] = item
        # Only records explicitly marked for packing use a one-element array.
        # Its object preserves per-observation metadata independently of the body.
        inline[position] = [
            {name: item[name] for name in layout.inline_fields if name in item}
        ]
    if not refs:
        return payload

    # The registered producer must issue a fresh digest when immutable fields
    # change. We verify bytes on first insertion. A known digest is a reference
    # within exactly this job and never authorizes reading another job's body.
    digests = list(bodies)
    for start in range(0, len(digests), 256):
        batch = digests[start : start + 256]
        args = ",".join("?" for _ in batch)
        present = {
            row[0]
            for row in unit.execute(
                f"SELECT part_digest FROM snapshot_parts WHERE job_key=? AND part_digest IN ({args})",
                (job_key, *batch),
            )
        }
        for digest in batch:
            if digest in present:
                continue
            value = dict(bodies[digest])
            del value[layout.digest_field]
            for name in layout.inline_fields:
                value.pop(name, None)
            data = encode(value)
            raw = data.encode("utf-8")
            if hashlib.sha256(raw).hexdigest() != digest:
                raise ValueError("snapshot record does not match digest")
            unit.execute(
                "INSERT INTO snapshot_parts VALUES (?,?,?,?)",
                (job_key, digest, data, len(raw)),
            )
    unit.executemany("INSERT INTO snapshot_part_refs VALUES (?,?,?,?)", refs)
    return {**payload, layout.field: inline}


def unpack_payload(unit, key, job_key, snapshot_id, payload, decode):
    layout = record_array(key)
    if layout is None:
        raise ValueError("unregistered collection storage format")
    value = dict(payload)
    items = list(value[layout.field])
    for position, digest, data in unit.execute(
        "SELECT r.position,r.part_digest,p.payload_json FROM snapshot_part_refs r "
        "JOIN snapshot_parts p USING(job_key,part_digest) "
        "WHERE r.snapshot_id=? AND r.job_key=? ORDER BY r.position",
        (snapshot_id, job_key),
    ):
        if (
            position >= len(items)
            or not isinstance(items[position], (list, tuple))
            or len(items[position]) != 1
        ):
            raise ValueError("snapshot record position mismatch")
        (metadata,) = items[position]
        if not isinstance(metadata, Mapping) or not metadata.keys() <= set(
            layout.inline_fields
        ):
            raise ValueError("invalid snapshot record metadata")
        items[position] = {**decode(data), **metadata, layout.digest_field: digest}
    if any(isinstance(item, (list, tuple)) for item in items):
        raise ValueError("snapshot record is unavailable")
    value[layout.field] = items
    return value


def prune_parts(unit, limit):
    if type(limit) is not int or not 1 <= limit <= 128:
        raise ValueError("snapshot part reclamation limit must be 1..128")
    candidates = unit.execute(
        "SELECT g.job_key,g.part_digest,p.payload_bytes FROM snapshot_part_gc g "
        "LEFT JOIN snapshot_parts p USING(job_key,part_digest) ORDER BY g.rowid LIMIT ?",
        (limit,),
    ).fetchall()
    removed_bytes = 0
    for job_key, digest, size in candidates:
        if size is not None:
            if removed_bytes and removed_bytes + size > 4 * 1024 * 1024:
                break
            deleted = unit.execute(
                "DELETE FROM snapshot_parts WHERE job_key=? AND part_digest=? "
                "AND NOT EXISTS(SELECT 1 FROM snapshot_part_refs WHERE job_key=? AND part_digest=?)",
                (job_key, digest, job_key, digest),
            )
            if deleted.rowcount:
                removed_bytes += size
        unit.execute(
            "DELETE FROM snapshot_part_gc WHERE job_key=? AND part_digest=?",
            (job_key, digest),
        )
