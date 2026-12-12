"""Select the bounded FFLogs rows used by human output and its diagnostics."""

from dataclasses import dataclass, replace

from .fflogs_models import CharacterRanking, CharacterRankingGroup, PublicCharacter


@dataclass(frozen=True)
class SelectedRows:
    groups: tuple[CharacterRankingGroup, ...]
    rows: tuple[CharacterRanking, ...]
    omitted: int


def select_groups(character: PublicCharacter, limit: int) -> SelectedRows:
    """Reserve one Savage row when both categories fit, retaining empty groups."""
    remaining = max(0, limit)
    if not (character.groups or character.catalog_evaluated):
        rows = character.rankings[:remaining]
        return SelectedRows((), rows, len(character.rankings) - len(rows))

    savage_present = any(
        group.category == "savage" and group.rankings for group in character.groups
    )
    selected = []
    for category in ("ultimate", "savage"):
        reserve = int(category == "ultimate" and savage_present and remaining > 1)
        for group in character.groups:
            if group.category == category:
                rows = group.rankings[: remaining - reserve]
                remaining -= len(rows)
                selected.append(replace(group, rankings=rows))
    rows = tuple(row for group in selected for row in group.rankings)
    return SelectedRows(tuple(selected), rows, len(character.rankings) - len(rows))
