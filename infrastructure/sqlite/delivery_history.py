"""Bounded retention for settled subscription deliveries and digest routes."""

import json

_PAGE = 32
_TERMINAL = ("sent", "cancelled", "failed")
_EVENT_KEY = "(event_key,event_version,subscription_id,subscription_revision)"
_SUPPRESSED_KEY = (
    "window_id,subscription_id,subscription_revision,event_key,event_version"
)
_MEMBER_KEY = "window_id,recipient_key,subscription_id,subscription_revision,event_key,event_version"


def _adopt_links(unit, scan):
    kind, after, ceiling, adopted, _ = scan
    table, key = {
        "member": ("b04_digest_members", _MEMBER_KEY),
        "window_member": ("b04_digest_window_members", "window_id,member_json"),
        "suppressed": ("b04_public_event_suppressed", _SUPPRESSED_KEY),
    }[kind]
    upper = json.loads(ceiling)
    placeholders = ",".join("?" for _ in upper)
    lower = json.loads(after) if after else None
    where = f"({key})<=({placeholders})"
    parameters = upper
    if lower:
        where += f" AND ({key})>({placeholders})"
        parameters = upper + lower
    extra = ",julianday(suppressed_at)" if kind == "suppressed" else ""
    rows = unit.execute(
        f"SELECT {key},json_array({key}){extra} FROM {table} WHERE {where} "
        f"ORDER BY {key} LIMIT ?",
        (*parameters, _PAGE),
    ).fetchall()
    for row in rows:
        if kind == "window_member":
            unit.execute(
                "INSERT OR IGNORE INTO b04_history_window_links VALUES (?,?)",
                (row[1], row[0]),
            )
        elif kind == "member":
            window, route, sub, revision, event, version, _ = row
            unit.execute(
                "INSERT OR IGNORE INTO b04_history_member_links VALUES (?,?,?,?,?,?)",
                (event, version, sub, revision, window, route),
            )
        else:
            unit.execute(
                "INSERT OR IGNORE INTO b04_history_queue VALUES ('suppressed',?,?+30)",
                (row[-2], row[-1] if row[-1] is not None else adopted),
            )
    if len(rows) < _PAGE or rows[-1][len(upper)] == ceiling:
        unit.execute("DELETE FROM b04_history_scan WHERE kind=?", (kind,))
    else:
        unit.execute(
            "UPDATE b04_history_scan SET after_key=? WHERE kind=?",
            (rows[-1][len(upper)], kind),
        )


def _legacy_page(unit, scan):
    kind, after, ceiling, adopted, offset = scan
    if kind in ("member", "window_member", "suppressed"):
        _adopt_links(unit, scan)
        return
    if kind == "event":
        rows = unit.execute(
            "SELECT idempotency_key,state,retry_at,CASE WHEN state!='cancelled' "
            "AND json_valid(event_json) THEN julianday(json_extract(event_json,"
            "'$.fields.attempt.fields.completed_at.$datetime')) END "
            "FROM b04_delivery_events WHERE idempotency_key>? AND idempotency_key<=? "
            "ORDER BY idempotency_key LIMIT ?",
            (after, ceiling, _PAGE),
        ).fetchall()
    else:
        # Directly inserted envelopes can carry members only in their JSON.
        # Page their ordered member identities before enabling event eviction.
        comparator = ">=" if offset else ">"
        rows = unit.execute(
            "SELECT envelope_id,state,retry_at,CASE WHEN state!='cancelled' "
            "AND json_valid(envelope_json) THEN julianday(json_extract(envelope_json,"
            "'$.fields.delivery_attempts[#-1].fields.completed_at.$datetime')) END "
            f"FROM b04_digest_envelopes WHERE envelope_id{comparator}? AND envelope_id<=? "
            "ORDER BY envelope_id LIMIT 1",
            (after, ceiling),
        ).fetchall()
        if rows:
            identity = rows[0][0]
            if after != identity:
                offset = 0
            refs = unit.execute(
                "WITH RECURSIVE pos(n) AS (VALUES(?) UNION ALL SELECT n+1 FROM pos WHERE n+1<?) "
                "SELECT json_extract(e.envelope_json,'$.fields.members['||n||']'),"
                "json_extract(e.envelope_json,'$.fields.member_receipts['||n||'].fields.member') "
                "FROM b04_digest_envelopes e,pos "
                "WHERE e.envelope_id=? AND json_valid(e.envelope_json) "
                "AND n<max(coalesce(json_array_length(e.envelope_json,'$.fields.members'),0),"
                "coalesce(json_array_length(e.envelope_json,'$.fields.member_receipts'),0))",
                (offset, offset + _PAGE, identity),
            ).fetchall()
            for pair in refs:
                for member in filter(None, pair):
                    unit.execute(
                        "INSERT OR IGNORE INTO b04_history_envelope_refs VALUES (?,?)",
                        (identity, member),
                    )
            if len(refs) == _PAGE:
                unit.execute(
                    "UPDATE b04_history_scan SET after_key=?,member_offset=? WHERE kind=?",
                    (identity, offset + _PAGE, kind),
                )
                return
    for identity, state, retry, finished in rows:
        if state in _TERMINAL and retry is None:
            # Undated legacy cancellations receive a full grace period.
            unit.execute(
                "INSERT OR IGNORE INTO b04_history_queue VALUES (?,?,?+30)",
                (kind, identity, adopted if finished is None else finished),
            )
    if not rows or rows[-1][0] == ceiling:
        unit.execute("DELETE FROM b04_history_scan WHERE kind=?", (kind,))
    else:
        unit.execute(
            "UPDATE b04_history_scan SET after_key=?,member_offset=0 WHERE kind=?",
            (rows[-1][0], kind),
        )


def _delete_children(unit, table, where, params):
    """Bound even a legacy attempt ledger or digest with many members."""
    return unit.execute(
        f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} WHERE {where} LIMIT ?)",
        (*params, _PAGE),
    ).rowcount


def _defer(unit, kind, identity, now):
    unit.execute(
        "UPDATE b04_history_queue SET check_at=?+1 WHERE kind=? AND identity=?",
        (now, kind, identity),
    )


def _prune_event(unit, identity, now, dump_member):
    row = unit.execute(
        "SELECT event_key,event_version,subscription_id,subscription_revision,state,retry_at "
        "FROM b04_delivery_events WHERE idempotency_key=?",
        (identity,),
    ).fetchone()
    if row is None or row[4] not in _TERMINAL or row[5] is not None:
        unit.execute(
            "DELETE FROM b04_history_queue WHERE kind='event' AND identity=?",
            (identity,),
        )
        return
    key = tuple(row[:4])
    if (
        unit.execute(
            f"SELECT 1 FROM b04_history_member_links WHERE {_EVENT_KEY}=(?,?,?,?) LIMIT 1",
            key,
        ).fetchone()
        or unit.execute(
            "SELECT 1 FROM b04_history_envelope_refs WHERE member_json=? LIMIT 1",
            (dump_member(key),),
        ).fetchone()
        or unit.execute(
            "SELECT 1 FROM b04_history_window_links WHERE member_json=? LIMIT 1",
            (dump_member(key),),
        ).fetchone()
    ):
        _defer(unit, "event", identity, now)
        return
    if (
        _delete_children(unit, "b04_delivery_attempts", f"{_EVENT_KEY}=(?,?,?,?)", key)
        < _PAGE
    ):
        unit.execute(
            "DELETE FROM b04_delivery_events WHERE idempotency_key=?", (identity,)
        )


def _archive_public_page(unit, identity, window, route, state):
    # A directly inserted public envelope can contain several business keys.
    # Capture every accepted group route before releasing any member event.
    unit.execute(
        "INSERT OR IGNORE INTO b04_retired_public_events VALUES (?,?,0)",
        (window, route),
    )
    offset = unit.execute(
        "SELECT member_offset FROM b04_retired_public_events WHERE window_id=? AND recipient_key=?",
        (window, route),
    ).fetchone()[0]
    if offset is None:
        return True
    evidence = unit.execute(
        "WITH RECURSIVE pos(n) AS (VALUES(?) UNION ALL SELECT n+1 FROM pos WHERE n+1<?) "
        "SELECT json_extract(s.record_json,'$.fields.module_id'),"
        "json_extract(e.envelope_json,'$.fields.members['||n||'].fields.event_key'),"
        "json_extract(e.envelope_json,'$.fields.recipient') "
        "FROM b04_digest_envelopes e CROSS JOIN pos LEFT JOIN b04_subscriptions s ON "
        "s.subscription_id=json_extract(e.envelope_json,'$.fields.members['||n||'].fields.subscription_id') "
        "WHERE e.envelope_id=? AND n<json_array_length(e.envelope_json,'$.fields.members')",
        (offset, offset + _PAGE, identity),
    ).fetchall()
    for module, event_key, serialized in evidence:
        if module is None:
            continue
        unit.execute(
            "INSERT OR IGNORE INTO b04_public_event_identity VALUES(json_array(?,json(?),?),?)",
            (module, serialized, event_key, window),
        )
        recipient = json.loads(serialized)["fields"]
        if state == "sent" and recipient["kind"]["value"] == "group":
            unit.execute(
                "INSERT OR IGNORE INTO b04_retired_public_groups VALUES(?,?,?,?,?)",
                (
                    module,
                    event_key,
                    recipient["adapter_id"],
                    recipient["delivery_route"],
                    recipient["conversation_id"],
                ),
            )
    next_offset = offset + _PAGE if len(evidence) == _PAGE else None
    unit.execute(
        "UPDATE b04_retired_public_events SET member_offset=? WHERE window_id=? AND recipient_key=?",
        (next_offset, window, route),
    )
    return next_offset is None


def _prune_envelope(unit, identity, now, dump_member):
    env = unit.execute(
        "SELECT window_id,recipient_key,state,retry_at FROM b04_digest_envelopes "
        "WHERE envelope_id=?",
        (identity,),
    ).fetchone()
    if env is None or env[2] not in _TERMINAL or env[3] is not None:
        unit.execute(
            "DELETE FROM b04_history_queue WHERE kind='envelope' AND identity=?",
            (identity,),
        )
        return
    window, route, state, _ = env
    if window.startswith("public-event:v1:") and not _archive_public_page(
        unit, identity, window, route, state
    ):
        return
    members = unit.execute(
        "SELECT event_key,event_version,subscription_id,subscription_revision FROM b04_digest_members "
        "WHERE window_id=? AND recipient_key=? ORDER BY subscription_id,subscription_revision,event_key,event_version LIMIT ?",
        (window, route, _PAGE),
    ).fetchall()
    for member in members:
        key = tuple(member)
        event = unit.execute(
            f"SELECT state,attempt_number,idempotency_key,retry_at FROM b04_delivery_events "
            f"WHERE {_EVENT_KEY}=(?,?,?,?)",
            key,
        ).fetchone()
        if (
            event is not None
            and state == "sent"
            and (event[0] not in _TERMINAL or event[3] is not None)
        ):
            # Scheduled digests leave included members PENDING with zero
            # individual attempts. Only retire that shadow after proving this
            # was its sole delivery, otherwise keep the immutable send fence.
            if (
                event[0] != "pending"
                or event[1] != 0
                or not unit.execute(
                    f"SELECT 1 FROM b04_digest_member_receipts WHERE envelope_id=? "
                    f"AND {_EVENT_KEY}=(?,?,?,?) AND disposition='included'",
                    (identity, *key),
                ).fetchone()
                or unit.execute(
                    f"SELECT 1 FROM b04_history_member_links WHERE {_EVENT_KEY}=(?,?,?,?) "
                    "AND (window_id,recipient_key)!=(?,?) LIMIT 1",
                    (*key, window, route),
                ).fetchone()
                or unit.execute(
                    "SELECT 1 FROM b04_history_envelope_refs WHERE member_json=? AND envelope_id!=? LIMIT 1",
                    (dump_member(key), identity),
                ).fetchone()
                or unit.execute(
                    "SELECT 1 FROM b04_history_window_links WHERE member_json=? AND window_id!=? LIMIT 1",
                    (dump_member(key), window),
                ).fetchone()
            ):
                _defer(unit, "envelope", identity, now)
                return
            unit.execute(
                "DELETE FROM b04_delivery_events WHERE idempotency_key=?", (event[2],)
            )
        unit.execute(
            f"DELETE FROM b04_digest_members WHERE window_id=? AND recipient_key=? AND {_EVENT_KEY}=(?,?,?,?)",
            (window, route, *key),
        )
        unit.execute(
            "DELETE FROM b04_digest_window_members WHERE window_id=? AND member_json=?",
            (window, dump_member(key)),
        )
    if len(members) == _PAGE:
        return
    refs = unit.execute(
        "SELECT member_json FROM b04_history_envelope_refs WHERE envelope_id=? ORDER BY member_json LIMIT ?",
        (identity, _PAGE),
    ).fetchall()
    for (member_json,) in refs:
        unit.execute(
            "DELETE FROM b04_digest_window_members WHERE window_id=? AND member_json=? "
            "AND NOT EXISTS (SELECT 1 FROM b04_history_envelope_refs r JOIN b04_digest_envelopes e "
            "ON e.envelope_id=r.envelope_id WHERE r.member_json=? AND e.window_id=? AND e.envelope_id!=?)",
            (window, member_json, member_json, window, identity),
        )
        unit.execute(
            "DELETE FROM b04_history_envelope_refs WHERE envelope_id=? AND member_json=?",
            (identity, member_json),
        )
    if len(refs) == _PAGE:
        return
    if (
        _delete_children(
            unit, "b04_digest_member_receipts", "envelope_id=?", (identity,)
        )
        == _PAGE
    ):
        return
    # Windows also own schedule bounds and the legacy public identity FK.
    # Keep their small headers. Deleting a window would scan the legacy FK.
    unit.execute("DELETE FROM b04_digest_envelopes WHERE envelope_id=?", (identity,))


def prune(unit, now, dump_member):
    today = unit.execute("SELECT julianday(?)", (now.isoformat(),)).fetchone()[0]
    for row in unit.execute("SELECT * FROM b04_history_scan").fetchall():
        _legacy_page(unit, row)
    # Until the legacy envelope scan finishes a still-active JSON-only
    # dependency may not yet have been indexed.
    adopting = unit.execute(
        "SELECT 1 FROM b04_history_scan WHERE kind IN ('envelope','member','window_member') LIMIT 1"
    ).fetchone()
    if not adopting:
        for kind, limit in (("envelope", 2), ("event", _PAGE)):
            rows = unit.execute(
                "SELECT identity FROM b04_history_queue WHERE kind=? AND check_at<=? "
                "ORDER BY check_at,identity LIMIT ?",
                (kind, today, limit),
            ).fetchall()
            for (identity,) in rows:
                if kind == "envelope":
                    _prune_envelope(unit, identity, today, dump_member)
                else:
                    _prune_event(unit, identity, today, dump_member)
    for (identity,) in unit.execute(
        "SELECT identity FROM b04_history_queue WHERE kind='suppressed' "
        "AND check_at<=? ORDER BY check_at,identity LIMIT ?",
        (today, _PAGE),
    ).fetchall():
        unit.execute(
            f"DELETE FROM b04_public_event_suppressed WHERE ({_SUPPRESSED_KEY})=(?,?,?,?,?)",
            json.loads(identity),
        )
        unit.execute(
            "DELETE FROM b04_history_queue WHERE kind='suppressed' AND identity=?",
            (identity,),
        )
    return bool(
        unit.execute("SELECT 1 FROM b04_history_scan LIMIT 1").fetchone()
        or any(
            unit.execute(
                "SELECT 1 FROM b04_history_queue WHERE kind=? AND check_at<=? LIMIT 1",
                (kind, today),
            ).fetchone()
            for kind in ("event", "envelope", "suppressed")
        )
    )
