"""Read-only compatibility with v1 release metadata during signed-head migration."""

import hashlib
import json
import os
import re
import stat
from pathlib import Path

from ..extensions.file_identity import (
    FileIdentityUnavailable,
    handle_identity,
    stable_identity,
)
from ..extensions.hot_update_protocol import HOST_RELEASE_SCHEMA, parse_release
from ..extensions.release_limits import RuntimeBundleError

_RELEASE_LIMIT = 2 * 1024 * 1024
_SIGNATURE_LIMIT = 64 * 1024
_PINS_LIMIT = 64 * 1024
_PACKAGE = re.compile(r"[a-z][a-z0-9_]*(?:[.-][a-z0-9_]+)*\Z")
_CORE_STREAM = re.compile(r"ygl_core:[0-9a-f]{64}:(?:stable|preview)\Z")


def _plain(path, *, directory=False):
    info = path.lstat()
    if (
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & 0x400
        or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
        or (not directory and info.st_nlink != 1)
    ):
        raise RuntimeBundleError("cache_path_rejected")
    return info


def _read(path, maximum):
    before = _plain(path)
    if before.st_size > maximum:
        raise RuntimeBundleError("cache_metadata_budget_exceeded")
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(descriptor, "rb") as stream:
        opened = os.fstat(stream.fileno())
        data = stream.read(maximum + 1)
        after = os.fstat(stream.fileno())

    try:
        changed = (
            stable_identity(before) != stable_identity(opened)
            or handle_identity(opened) != handle_identity(after)
            or stable_identity(_plain(path)) != stable_identity(before)
        )
    except FileIdentityUnavailable:
        raise RuntimeBundleError("cache_identity_unavailable") from None
    if changed:
        raise RuntimeBundleError("cache_changed")
    if len(data) > maximum:
        raise RuntimeBundleError("cache_metadata_budget_exceeded")
    return data


def _sync_dir(path):
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class LegacyLedgerReader:
    """Read retired package metadata without opening stores, leases or pins for writing."""

    def __init__(self, root):
        self.root = Path(root)
        self.max_pin_entries = 128
        self.max_entries = 256

    @staticmethod
    def _key(raw_release):
        return hashlib.sha256(raw_release).hexdigest()

    def _path(self, key):
        if type(key) is not str or re.fullmatch(r"[0-9a-f]{64}", key) is None:
            raise RuntimeBundleError("cache_key_rejected")
        _plain(self.root, directory=True)
        result = self.root / key
        if result.exists() or result.is_symlink():
            _plain(result, directory=True)
        return result

    def _check_pins(self, current, last_good):
        if type(current) is not dict or type(last_good) is not dict:
            raise ValueError("pin shape")
        if len(set(current) | set(last_good)) > self.max_pin_entries:
            raise ValueError("pin limit")
        for mapping in (current, last_good):
            for package, key in mapping.items():
                if (
                    type(package) is not str
                    or len(package) > 128
                    or not _PACKAGE.fullmatch(package)
                ):
                    raise ValueError("pin identity")
                target = self._path(key)
                raw = _read(target / "release.json", _RELEASE_LIMIT)
                if self._key(raw) != key or parse_release(raw)["package_id"] != package:
                    raise ValueError("pin artifact identity")
        if not set(last_good) <= set(current):
            raise ValueError("orphan previous pin")

    def _load_pins(self):
        path = self.root / "pins.json"
        if not path.exists() and not path.is_symlink():
            # Missing history is not a fresh installation when Core bytes remain.
            # r15 is unreleased: older Core cache metadata needs explicit maintenance,
            # rather than silently inventing a lower sequence watermark.
            self._check_core_history({}, legacy=True)
            return {}, {}, {}
        try:

            def pairs(items):
                result = {}
                for key, value in items:
                    if key in result:
                        raise ValueError("duplicate pin key")
                    result[key] = value
                return result

            doc = json.loads(_read(path, _PINS_LIMIT), object_pairs_hook=pairs)
            if type(doc) is not dict or set(doc) not in (
                {"current", "last_good"},
                {"current", "last_good", "release_heads"},
            ):
                raise ValueError("pin schema")
            self._check_pins(doc["current"], doc["last_good"])
            heads = doc.get("release_heads", {})
            self._check_heads(heads)
            self._check_core_history(
                heads,
                (doc["current"].get("ygl_core"), doc["last_good"].get("ygl_core")),
                legacy="release_heads" not in doc,
            )
            return doc["current"], doc["last_good"], heads
        except (OSError, ValueError, TypeError) as exc:
            if getattr(exc, "code", None) == "cache_core_head_migration_required":
                raise
            raise RuntimeBundleError("cache_pins_invalid") from exc

    def _check_core_history(self, heads, core_pins=(), *, legacy=False):
        # Committed metadata defines accepted history. An uncommitted candidate
        # directory cannot poison a valid ledger after an atomic write failure.
        # Legacy/missing metadata still needs an explicit maintenance boundary.
        known_core = {head["digest"] for head in heads.values()} | set(core_pins)
        for entry in self._entries():
            if re.fullmatch(r"[0-9a-f]{64}", entry.name) is None:
                continue
            if not legacy and entry.name not in known_core:
                continue
            try:
                raw, signature = self._metadata(entry)
                doc = parse_release(raw)
            except (OSError, ValueError):
                if entry.name in known_core:
                    raise
                # An unrelated, unpinned DLC orphan is checked when loaded;
                # it cannot supply any Core release-head history.
                continue
            if doc["package_id"] != "ygl_core":
                continue
            if doc["schema"] == HOST_RELEASE_SCHEMA:
                if legacy or entry.name not in core_pins:
                    raise RuntimeBundleError("cache_core_head_migration_required")
                if signature is not None:
                    raise ValueError("host Core release has a signature sidecar")
                continue
            key_bytes = _read(entry / "release-key.json", 16384)
            key_row = next(
                (r for r in doc["files"] if r["path"] == "release-key.json"), None
            )
            if (
                self._key(raw) != entry.name
                or key_row is None
                or len(key_bytes) != key_row["size"]
                or hashlib.sha256(key_bytes).hexdigest() != key_row["sha256"]
            ):
                raise ValueError("Core history identity")
            public = json.loads(key_bytes)
            stream = f"ygl_core:{public['key_id']}:{doc['channel']}"
            head = heads.get(stream)
            if head is None:
                raise RuntimeBundleError("cache_core_head_migration_required")
            if doc["release_sequence"] > head["release_sequence"] or (
                doc["release_sequence"] == head["release_sequence"]
                and entry.name != head["digest"]
            ):
                raise ValueError("Core history exceeds release head")

    def _check_heads(self, heads):
        if type(heads) is not dict or len(heads) > self.max_pin_entries:
            raise ValueError("release head limit or shape")
        for stream, head in heads.items():
            if (
                type(stream) is not str
                or _CORE_STREAM.fullmatch(stream) is None
                or type(head) is not dict
                or set(head) != {"release_sequence", "digest"}
                or type(head["release_sequence"]) is not int
                or not 0 <= head["release_sequence"] <= 9007199254740991
                or type(head["digest"]) is not str
                or re.fullmatch(r"[0-9a-f]{64}", head["digest"]) is None
            ):
                raise ValueError("release head identity")

    def _metadata(self, root):
        _plain(root, directory=True)
        raw = _read(root / "release.json", _RELEASE_LIMIT)
        signature_path = root / "release.sig.json"
        signature = (
            _read(signature_path, _SIGNATURE_LIMIT)
            if signature_path.exists() or signature_path.is_symlink()
            else None
        )
        return raw, signature

    def _entries(self):
        # Bound the directory listing even when local disk state is corrupted.
        result = []
        with os.scandir(self.root) as entries:
            for entry in entries:
                if len(result) >= self.max_entries + 16:
                    raise RuntimeBundleError("cache_tree_budget_exceeded")
                result.append(Path(entry.path))
        return result
