"""Bounded, platform-independent physical names for scoped resource bytes."""

import hashlib
import re
from pathlib import PurePosixPath

_COMPONENT = re.compile(r"[a-z0-9][a-z0-9_-]*\Z")
_RESERVED = re.compile(r"(?:con|prn|aux|nul|com[0-9]|lpt[0-9])\Z")
_EXTENSIONS = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
    "image/bmp": "bmp",
    "image/avif": "avif",
    "image/svg+xml": "svg",
    "application/json": "json",
    "application/pdf": "pdf",
    "text/plain": "txt",
}


def _component(value, fallback, limit):
    if (
        type(value) is not str
        or len(value) > limit
        or not _COMPONENT.fullmatch(value)
        or _RESERVED.fullmatch(value)
    ):
        return fallback
    return value


def relative_name(asset_id, scope, placement, media_type, cache_class):
    tree = {"durable": "resources", "output": "outputs"}.get(cache_class, "cache")
    purpose = {
        "durable": "assets",
        "output": "render",
        "raw": "raw",
        "derived": "derived",
    }.get(cache_class, "resources")
    source, label, key = placement if placement is not None else ("core", purpose, None)
    label = _component(label, purpose, 14)
    ext = _EXTENSIONS.get((media_type or "").lower(), "bin")
    # Three separators, a dot and at least six characters for the key.
    source_limit = min(20, 48 - len(tree) - len(label) - len(ext) - 10)
    if _component(source, None, source_limit) is None:
        source = source if type(source) is str else "module"
        digest = hashlib.blake2s(source.encode(), digest_size=3).hexdigest()
        slug = re.sub(r"[^a-z0-9_-]+", "-", source.lower()).strip("-_") or "module"
        source = f"{slug[: source_limit - 7]}-{digest}"
    prefix = f"{tree}/{source}/{label}/"
    # Reserve space for a readable key when short, and a stable opaque name
    # for private scopes. SQLite enforces uniqueness even for short digests.
    limit = max(6, min(24, 48 - len(prefix) - len(ext) - 1))
    opaque = hashlib.blake2s(asset_id.encode(), digest_size=12).hexdigest()[:limit]
    stem = _component(key, opaque, limit) if scope.kind.value == "public" else opaque
    return f"{prefix}{stem}.{ext}"


def checked_relative(value):
    if not isinstance(value, str) or len(value) > 48:
        raise ValueError("invalid indexed resource path")
    parts = value.split("/")
    if len(parts) != 4 or parts[0] not in {"cache", "resources", "outputs"}:
        raise ValueError("invalid indexed resource path")
    stem, dot, ext = parts[-1].rpartition(".")
    if dot != "." or ext not in {*_EXTENSIONS.values(), "bin"}:
        raise ValueError("invalid indexed resource extension")
    for name in (*parts[1:-1], stem):
        if not _COMPONENT.fullmatch(name) or _RESERVED.fullmatch(name):
            raise ValueError("invalid indexed resource component")
    return PurePosixPath(*parts)
