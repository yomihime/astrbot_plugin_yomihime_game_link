"""Combine partition results, preserving winning rows and independent kill evidence."""

from dataclasses import replace
from decimal import Decimal

from .fflogs_catalog import (
    normalized_encounter_name,
    savage_expansion,
    savage_partition_qualification,
    ultimate_catalog_order,
    ultimate_group_key,
    ultimate_group_name,
)
from .fflogs_models import (
    HISTORY_INCOMPLETE,
    CharacterRanking,
    CharacterRankingGroup,
    RankingOrigin,
)
from .fflogs_plan import (
    _selection_membership_matches,
    _selection_scope_matches,
    _target_key,
)

PUBLIC_KILL_BATCH_SIZE = 32


def _assemble_catalog_rankings(character, metadata, targets, outcomes):
    """Select entire rows and estimate a separate lower bound for public kills."""
    warnings = []
    groups = []
    savage = {}
    ultimate = {}
    selected_expansion, expansion_known = savage_expansion(metadata, character.zone_id)
    if not expansion_known:
        warnings.append("部分零式目录人数或目标资料片未知，未据此猜测或回退。")
    anchor = next(
        (zone for zone in metadata.zones if zone.zone_id == character.zone_id), None
    )
    if (
        anchor is not None
        and selected_expansion is not None
        and selected_expansion != anchor.expansion_id
    ):
        warnings.append(
            "默认副本所属资料片目录无合格八人零式，已按来源资料片列表顺序回退。"
        )
    membership_names = []
    failed_names = []
    states = {"failed": 0, "not_queried": 0}
    excluded = []
    for zone, difficulty, category, requested_partition in targets:
        requested = _target_key(
            (zone, difficulty, category, requested_partition), character.metric
        )
        selection = outcomes.get(requested, "not_queried")
        if requested_partition is None:
            selection = "not_queried"
            if category == "savage" and zone.partitions:
                if all(
                    savage_partition_qualification(period) == "echo"
                    for period in zone.partitions
                ):
                    selection = "excluded_echo"
        scope_failed = not isinstance(selection, str) and not _selection_scope_matches(
            selection, requested
        )
        if scope_failed:
            selection = "failed"
        state = selection if isinstance(selection, str) else "record"
        if state in {"missing_alias", "invalid", "request_failed"}:
            state = "failed"
        membership_failed = state == "failed_membership" or (
            not isinstance(selection, str)
            and not _selection_membership_matches(metadata, zone.zone_id, selection)
        )
        if membership_failed:
            selection, state = "failed", "failed"
            membership_names.append(zone.name)
        if state in {"excluded_size", "excluded_difficulty"}:
            excluded.append((zone.name, state))
            continue
        if state in states:
            states[state] += 1
            if state == "failed":
                failed_names.append(zone.name)
        rows = (
            {}
            if isinstance(selection, str)
            else {row.encounter_id: row for row in selection.rows}
        )
        partition = (
            (requested_partition if requested_partition is not None else -1)
            if isinstance(selection, str)
            else selection.partition
        )
        partition_name = next(
            (item.name for item in zone.partitions if item.partition_id == partition),
            None,
        )
        origin = RankingOrigin(
            zone.zone_id,
            difficulty.difficulty_id,
            partition,
            zone.expansion_name,
            partition_name,
            requested_partition=requested_partition,
            requested_timeframe=requested[4],
            requested_spec_name=requested[5],
            composition=(
                _savage_composition(zone, partition) if category == "savage" else None
            ),
        )
        values = []
        for encounter in zone.encounters:
            row = rows.get(encounter.encounter_id)
            if row is not None and normalized_encounter_name(
                row.encounter_name
            ) != normalized_encounter_name(encounter.name):
                row = None
                row_state = "failed"
                states["failed"] += 1
            else:
                row_state = (
                    state
                    if state != "record"
                    else "record"
                    if row is not None
                    else "no_records"
                )
            if row is None:
                row = CharacterRanking(
                    encounter.encounter_id,
                    encounter.name,
                    None,
                    None,
                    None,
                    source_error=row_state == "failed",
                    query_state=row_state,
                )
            row = replace(
                row,
                encounter_name=encounter.name,
                origin=origin if row_state == "record" else None,
                query_state=row_state,
            )
            values.append(row)
            if category == "ultimate":
                key = ultimate_group_key(zone.name, encounter.name)
                ultimate.setdefault(key, []).append((zone, difficulty, row))
        if category == "savage":
            for row in values:
                savage.setdefault(
                    (zone.zone_id, difficulty.difficulty_id, row.encounter_id), []
                ).append((zone, difficulty, row))
    ultimate_groups = []
    catalog_order = ultimate_catalog_order(metadata, character.zone_id)
    for key in sorted(ultimate, key=lambda key: catalog_order.get(key, (1, 0, 0))):
        entries = ultimate[key]
        complete = all(
            entry[2].query_state in {"record", "no_records"} for entry in entries
        )
        zone, difficulty, row = _winning_entry(entries)
        row = replace(
            row,
            encounter_name=ultimate_group_name(zone.name, row.encounter_name),
            history_complete=complete,
            public_kills_lower_bound=_public_kills_lower_bound(
                entries, zone, difficulty, row
            ),
        )
        ultimate_groups.append(
            CharacterRankingGroup(
                zone.zone_id,
                zone.name,
                difficulty.difficulty_id,
                row.origin.partition if row.origin is not None else -1,
                "ultimate",
                zone.expansion_name or "—",
                (row,),
            )
        )
    # Same encounter IDs within the same explicit zone/difficulty only. Names
    # never merge unrelated targets; the winning performance fields stay intact.
    grouped = {}
    for entries in savage.values():
        complete = all(
            entry[2].query_state in {"record", "no_records", "excluded_echo"}
            for entry in entries
        )
        zone, difficulty, row = _winning_entry(entries)
        grouped.setdefault(
            (zone.zone_id, difficulty.difficulty_id), (zone, difficulty, [])
        )[2].append(
            replace(
                row,
                history_complete=complete,
                public_kills_lower_bound=_public_kills_lower_bound(
                    entries, zone, difficulty, row
                ),
            )
        )
    for zone, difficulty, rows in grouped.values():
        groups.append(
            CharacterRankingGroup(
                zone.zone_id,
                zone.name,
                difficulty.difficulty_id,
                -1,
                "savage",
                zone.expansion_name or "—",
                tuple(rows),
            )
        )
    if not ultimate_groups:
        warnings.append("未取得符合来源完整命名约定及归属校验的绝境战目录。")
    if not ultimate_groups or any(
        not row.history_complete for group in ultimate_groups for row in group.rankings
    ):
        warnings.append(HISTORY_INCOMPLETE)
    if not groups:
        warnings.append("未取得可核验的八人零式目录；未以角色成绩决定回退。")
    if states["failed"]:
        labels = "、".join(dict.fromkeys(failed_names))[:160]
        warnings.append(
            f"{labels}：{states['failed']} 个副本范围查询失败；保留已取得记录，历史最佳可能不完整。"
        )
    if states["not_queried"]:
        warnings.append(
            f"{states['not_queried']} 个副本范围受目标或时间上限限制未查询；结果不完整。"
        )
    if membership_names:
        labels = "、".join(dict.fromkeys(membership_names))[:160]
        warnings.append(f"{labels}：来源记录的副本归属不一致，该范围未展示成绩。")
    if excluded:
        labels = "、".join(dict.fromkeys(name for name, _ in excluded))[:160]
        warnings.append(f"{labels}：返回人数或难度不符合八人零式范围，已排除该副本。")
    all_groups = tuple(ultimate_groups + groups)
    return replace(
        character,
        groups=all_groups,
        rankings=tuple(row for group in all_groups for row in group.rankings),
        catalog_warnings=tuple(warnings),
        catalog_complete=not warnings and bool(all_groups),
        catalog_evaluated=True,
    )


def _public_kill_batch(character, targets, outcomes):
    """Select whole displayed duty groups, preferring evidence of overlap."""
    aliases, positives, identities = {}, {}, {}
    exact_eligible = set()
    for target in targets:
        zone, difficulty, category, partition = target
        if partition is None:
            continue
        selection = outcomes.get(_target_key(target, character.metric))
        if selection is not None and not isinstance(selection, str):
            if selection.size != 8:
                continue
            source_rows = {row.encounter_id: row for row in selection.rows}
        elif difficulty.sizes == (8,):
            source_rows = {}
        else:
            continue
        for encounter in zone.encounters:
            identity = (
                category,
                zone.zone_id,
                difficulty.difficulty_id,
                encounter.encounter_id,
            )
            duty = (
                (
                    category,
                    difficulty.difficulty_id,
                    difficulty.name,
                    *ultimate_group_key(zone.name, encounter.name),
                )
                if category == "ultimate"
                else identity
            )
            alias = identity[1:]
            identities[identity] = duty
            aliases.setdefault(duty, set()).add(alias)
            if category == "savage" and difficulty.sizes == (8,):
                exact_eligible.add(duty)
            record = source_rows.get(encounter.encounter_id)
            if (
                record is not None
                and record.total_kills
                and normalized_encounter_name(record.encounter_name)
                == normalized_encounter_name(encounter.name)
            ):
                positives.setdefault(duty, set()).add((*alias, partition))

    row_keys, candidates = {}, {}
    for group in character.groups:
        for row in group.rankings:
            if row.query_state not in {"record", "no_records"}:
                continue
            identity = (
                group.category,
                group.zone_id,
                group.difficulty_id,
                row.encounter_id,
            )
            duty = identities.get(identity)
            if duty is None:
                continue
            scoped_aliases = aliases[duty]
            positive_scopes = positives.get(duty, set())
            if len({alias[0] for alias in scoped_aliases}) != len(scoped_aliases):
                # The same zone lists multiple same-named encounters. Update
                # only from the exact encounter selected for this display row.
                duty = identity
                scoped_aliases = {identity[1:]}
                positive_scopes = {
                    scope for scope in positive_scopes if scope[:3] == identity[1:]
                }
            row_keys[identity] = duty
            candidates[duty] = (scoped_aliases, positive_scopes)

    batch = []
    for duty, (scopes, _) in sorted(
        candidates.items(),
        key=lambda item: (-len({scope[:3] for scope in item[1][1]}), -len(item[1][1])),
    ):
        if len(batch) + len(scopes) > PUBLIC_KILL_BATCH_SIZE:
            continue
        batch.extend((*scope, duty) for scope in sorted(scopes))
    return tuple(batch), row_keys, exact_eligible


def _public_kills_lower_bound(entries, zone, difficulty, chosen):
    # Source counts can overlap between periods and across Ultimate reissues.
    # Without fight identities the largest verified scope is safe to report.
    name = normalized_encounter_name(difficulty.name)
    compatible = [
        (origin.zone_id, row)
        for origin, scope, row in entries
        if scope.difficulty_id == difficulty.difficulty_id
        and normalized_encounter_name(scope.name) == name
    ]
    if len({(zone_id, row.encounter_id) for zone_id, row in compatible}) > len(
        {zone_id for zone_id, _ in compatible}
    ):
        compatible = [
            (zone_id, row)
            for zone_id, row in compatible
            if (zone_id, row.encounter_id) == (zone.zone_id, chosen.encounter_id)
        ]
    bound = max((row.total_kills or 0 for _, row in compatible), default=0)
    return bound or None


def _savage_composition(zone, partition):
    period = next(
        (item for item in zone.partitions if item.partition_id == partition), None
    )
    return savage_partition_qualification(period) if period is not None else None


def _winning_entry(entries):
    """Keep a full record, or the most informative state if none were returned."""
    records = [entry for entry in entries if entry[2].query_state == "record"]
    if records:
        return min(records, key=_ranking_order)
    priority = {"failed": 0, "not_queried": 1, "no_records": 2}
    return min(
        entries,
        key=lambda entry: (
            priority.get(entry[2].query_state, 3),
            _ranking_order(entry),
        ),
    )


def _ranking_order(entry):
    """Exact raw descending, then the existing stable numeric identity order."""
    zone, difficulty, row = entry
    raw = (
        row.rank_percent_exact
        if row.rank_percent_exact is not None
        else Decimal(str(row.rank_percent))
        if row.rank_percent is not None
        else Decimal(-1)
    )
    return (
        raw.copy_negate(),
        zone.zone_id,
        row.encounter_id,
        difficulty.difficulty_id,
        row.origin.partition if row.origin is not None else -1,
    )
