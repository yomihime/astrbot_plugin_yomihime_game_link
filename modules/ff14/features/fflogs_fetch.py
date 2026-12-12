"""Build a bounded FFLogs batch from the invocation's already planned keys."""


def catalog_query(keys, identity_variables):
    variables = {
        key: identity_variables[key]
        for key in ("name", "serverSlug", "serverRegion", "metric")
    }
    # Source and character/server identity are fixed by this invocation.
    # Every alias retains its full requested scope, not its actual echo.
    arguments, aliases = [], []
    if any(key[4] == "Historical" for key in keys):
        variables["historicalTimeframe"] = "Historical"
        arguments.append("$historicalTimeframe: RankingTimeframeType!")
    for index, (
        zone_id,
        difficulty_id,
        partition_id,
        _,
        timeframe,
        spec_name,
    ) in enumerate(keys):
        variables[f"z{index}"] = zone_id
        variables[f"d{index}"] = difficulty_id
        arguments.extend((f"$z{index}: Int!", f"$d{index}: Int!"))
        if partition_id is not None:
            variables[f"p{index}"] = partition_id
            arguments.append(f"$p{index}: Int!")
        partition_argument = (
            f", partition: $p{index}" if partition_id is not None else ""
        )
        timeframe_argument = (
            ", timeframe: $historicalTimeframe" if timeframe == "Historical" else ""
        )
        # None means the job argument is omitted, not guessed from rows.
        assert spec_name is None
        aliases.append(
            f"z{index}: zoneRankings(zoneID: $z{index}, difficulty: $d{index}, metric: $metric{partition_argument}{timeframe_argument})"
        )
    query = (
        "query FF14CatalogCharacter($name: String!, $serverSlug: String!, "
        "$serverRegion: String!, $metric: CharacterPageRankingMetricType!, "
        + ", ".join(arguments)
        + ") { characterData { character(name: $name, serverSlug: $serverSlug, "
        "serverRegion: $serverRegion) { id name hidden server { name } "
        + " ".join(aliases)
        + " } } }"
    )
    return query, variables
