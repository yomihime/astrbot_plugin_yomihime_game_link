"""Versioned layouts of previously published SQLite snapshot records.

The key and fields describe bytes on disk. Keep older entries available to
read lagging cursors even when the originating collector is no longer loaded.
"""

from types import MappingProxyType
from typing import NamedTuple


class RecordArray(NamedTuple):
    field: str
    digest_field: str
    inline_fields: tuple[str, ...]


_PUBLIC_LAYOUTS = MappingProxyType(
    {
        ("ff14/ff14", "ff14.news.collect", 1, "ff14_news_official"): RecordArray(
            "articles", "detail_digest", ("published", "list_signature")
        ),
    }
)


def record_array(key) -> RecordArray | None:
    if key.scope.kind.value != "public":
        return None
    return _PUBLIC_LAYOUTS.get(
        (key.module_id, key.collector_id, key.key_version, key.source_id)
    )
