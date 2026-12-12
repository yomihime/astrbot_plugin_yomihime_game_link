"""FFLogs request scope, membership and fair catalog query planning."""

from .fflogs_catalog import savage_partition_qualification, ultimate_group_key


def _catalog_query_targets(targets):
    """Plan explicit non-Echo Savage and unchanged standard Ultimate ranges."""
    result = []
    for zone, difficulty, category in targets:
        unknown = not zone.partitions
        for period in zone.partitions:
            if category == "savage":
                qualification = savage_partition_qualification(period)
                if qualification in {"standard", "nonstandard"}:
                    result.append((zone, difficulty, category, period.partition_id))
                elif qualification == "unknown":
                    unknown = True
                continue
            name = period.name.casefold().strip()
            if name.startswith(
                (
                    "非标准阵容构成",
                    "non-standard composition",
                    "non standard composition",
                )
            ):
                continue
            if period.partition_id > 0 and name.startswith(
                ("标准阵容构成", "standard composition")
            ):
                result.append((zone, difficulty, category, period.partition_id))
            else:
                unknown = True
        if unknown or not any(
            target[:3] == (zone, difficulty, category) for target in result
        ):
            result.append((zone, difficulty, category, None))
    return tuple(result)


def _target_key(target, metric="rdps"):
    # These keys never leave one source/character/server invocation. None, -1
    # and positive partition requests are distinct regardless of response echo.
    return (
        target[0].zone_id,
        target[1].difficulty_id,
        target[3] if len(target) > 3 else None,
        metric,
        "Historical" if target[2] == "ultimate" else None,
        None,  # specName is deliberately omitted for all jobs.
    )


def _selection_scope_matches(selection, requested):
    partition = requested[2]
    return (
        selection.zone_id == requested[0]
        and selection.difficulty_id == requested[1]
        and selection.metric == requested[3]
        and (
            partition is None
            or selection.partition == partition
            or (partition == -1 and selection.partition > 0)
        )
    )


def _bounded_catalog_targets(targets, *, limit=None):
    """Cover distinct names/tiers before spending the budget on historical IDs."""
    buckets = {}
    for index, target in enumerate(targets):
        zone, _, category = target[:3]
        keys = (
            tuple(
                (category, ultimate_group_key(zone.name, item.name))
                for item in zone.encounters
            )
            if category == "ultimate"
            else ((category, zone.zone_id),)
        )
        for key in keys:
            buckets.setdefault(key, []).append(index)
    selected = {}
    categories = {
        kind: [
            indexes for (category, _), indexes in buckets.items() if category == kind
        ]
        for kind in ("ultimate", "savage")
    }
    fair_buckets = [
        categories[kind][index]
        for index in range(max(map(len, categories.values()), default=0))
        for kind in ("ultimate", "savage")
        if index < len(categories[kind])
    ]
    for depth in range(max((len(items) for items in fair_buckets), default=0)):
        for indexes in fair_buckets:
            if depth < len(indexes) and (limit is None or len(selected) < limit):
                selected.setdefault(_target_key(targets[indexes[depth]]), None)
    # Query order must retain this fair round-robin, not the original catalog
    # order. Assembly separately iterates `targets` for source display order.
    by_key = {}
    for target in targets:
        by_key.setdefault(_target_key(target), []).append(target)
    return tuple(target for key in selected for target in by_key[key])


def _selection_membership_matches(metadata, zone_id, selection):
    owners = {
        item.encounter_id
        for zone in metadata.zones
        if zone.zone_id == zone_id
        for item in zone.encounters
        if item.zone_id == zone_id
    }
    return all(row.encounter_id in owners for row in selection.rows)
