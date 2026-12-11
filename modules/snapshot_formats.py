"""Storage layout of durable records in first-party collection payloads."""

from typing import NamedTuple


class RecordArray(NamedTuple):
    field: str
    digest_field: str
    inline_fields: tuple[str, ...]


_PUBLIC_FORMATS = {
    ("ff14/ff14", "ff14.news.collect", 1, "ff14_news_official"): RecordArray(
        "articles", "detail_digest", ("published", "list_signature")
    ),
}


def record_array(key):
    if key.scope.kind.value != "public":
        return None
    return _PUBLIC_FORMATS.get(
        (key.module_id, key.collector_id, key.key_version, key.source_id)
    )
