"""One-shot retirement of verified code copies below the Host-owned data root."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import stat
from collections import Counter
from contextlib import ExitStack
from pathlib import Path

from ..bootstrap.legacy_ledger import _PINS_LIMIT, _plain, _read, _sync_dir
from ..bootstrap.release_heads import _save, migrate_release_heads
from ..extensions.hot_update_protocol import (
    HOST_RELEASE_SCHEMA,
    parse_release,
    payload_digest,
)
from ..extensions.release_limits import (
    CORE_MAX_BYTES,
    CORE_MAX_FILE_BYTES,
    MAX_DEPTH,
    MAX_TREE_ENTRIES,
    RuntimeBundleError,
)
from ..services.managed_resources import drain_on_cancel
from .runtime_owner_lock import RuntimeOwnerLock

_ART = "runtime-artifacts-v1"
_LEASE = "runtime-leases-v1"
_BUNDLE = "bundled_extensions"
_RECEIPT = ".ygl-gc.json"
_STAGE = ".ygl-gc"
_LOCK = ".ygl-runtime-owner.lock"
_DIGEST = re.compile("[0-9a-f]{64}")
_LEASE_NAME = re.compile("ygl-([0-9a-f]{12})-[a-z0-9_]{8}")
_BATCH = 16


def _identity(path):
    info = _plain(path, directory=True)
    if not info.st_ino:
        raise RuntimeBundleError("directory_identity_unavailable")
    return [info.st_dev, info.st_ino]


def _valid_name(kind, name):
    pattern = _LEASE_NAME if kind == _LEASE else _DIGEST
    return isinstance(name, str) and pattern.fullmatch(name)


def _version(info, directory):
    return (
        info.st_dev,
        info.st_ino,
        None if directory else info.st_size,
        None if directory else info.st_mtime_ns,
    )


def _inventory(path, kind, *, resume=False):
    """Read contents once; remember short-lived file identities for subsequent unlink."""
    entries, payload, metadata = {}, {}, {}
    size = 0
    mirror = hashlib.sha256(
        b"yomihime-bundled-extension-v1\0" + (4).to_bytes(8, "big") + b"ff14"
    )
    work = [path]
    volume = _identity(path)[0]
    while work:
        directory = work.pop()
        _plain(directory, directory=True)
        for item in directory.iterdir():
            name = item.relative_to(path).as_posix()
            is_dir = stat.S_ISDIR(item.lstat().st_mode)
            info = _plain(item, directory=is_dir)
            if (
                info.st_dev != volume
                or len(item.relative_to(path).parts) > MAX_DEPTH
                or len(entries) >= MAX_TREE_ENTRIES
            ):
                raise RuntimeBundleError("unknown_tree_entries")
            entries[name] = _version(info, is_dir)
            if is_dir:
                work.append(item)
            else:
                size += info.st_size
                if size > CORE_MAX_BYTES + 3 * 1024 * 1024:
                    raise RuntimeBundleError("cache_tree_budget_exceeded")
            if len(entries) % 32 == 0:
                yield
    file_names = sorted(n for n, version in entries.items() if version[2] is not None)
    for i, name in enumerate(file_names):
        if i % _BATCH == 0:
            yield
        info = entries[name]
        raw = _read(path / name, CORE_MAX_FILE_BYTES)
        payload[name] = [len(raw), hashlib.sha256(raw).hexdigest()]
        if _version(_plain(path / name), False) != info:
            raise RuntimeBundleError("cleanup_file_changed")
        if not resume:
            if name == "release.json" or name == "ff14/yomihime.manifest.json":
                metadata[name] = raw
            if kind == _BUNDLE:
                if not name.startswith("ff14/"):
                    raise RuntimeBundleError("unknown_builtin_mirror")
                key = name[5:].encode()
                mirror.update(
                    len(key).to_bytes(8, "big") + key + len(raw).to_bytes(8, "big")
                )
                mirror.update(raw)
    if not resume:
        parents = {
            p.as_posix() for n in file_names for p in Path(n).parents if p != Path(".")
        }
        if entries.keys() - payload.keys() != parents:
            raise RuntimeBundleError("unknown_tree_entries")
        if kind == _ART:
            if payload.get("release.json", [0, None])[1] != path.name:
                raise RuntimeBundleError("invalid_artifact_identity")
            release = parse_release(metadata["release.json"])
            expected = {r["path"]: [r["size"], r["sha256"]] for r in release["files"]}
            expected["release.json"] = payload["release.json"]
            if (
                release["schema"] != HOST_RELEASE_SCHEMA
                and "release.sig.json" in payload
            ):
                expected["release.sig.json"] = payload["release.sig.json"]
            if expected != payload:
                raise RuntimeBundleError("artifact_inventory_mismatch")
        elif kind == _LEASE:
            rows = [
                {"path": n, "size": s, "sha256": d} for n, (s, d) in payload.items()
            ]
            if not payload_digest(rows).startswith(_LEASE_NAME.fullmatch(path.name)[1]):
                raise RuntimeBundleError("lease_inventory_mismatch")
        elif (
            mirror.hexdigest() != path.name
            or "ff14/README.md" not in payload
            or json.loads(metadata["ff14/yomihime.manifest.json"])["package_id"]
            != "ff14"
        ):
            raise RuntimeBundleError("mirror_inventory_mismatch")
    # Children precede parents. On interruption the remaining inventory is a
    # suffix of this order. A receipt needs at most BATCH+1 possible digests.
    order = sorted(entries, key=lambda name: (-name.count("/"), name))
    suffix = [""] * (len(order) + 1)
    for i in reversed(range(len(order))):
        name = order[i]
        record = json.dumps(
            [name, payload.get(name), entries[name]], separators=(",", ":")
        )
        suffix[i] = hashlib.sha256((record + suffix[i + 1]).encode()).hexdigest()
    return entries, order, suffix


def _erase(root, marker, tree, counts):
    stage = root / _STAGE
    entries, order, suffix = tree
    if suffix[0] not in marker["remaining"]:
        raise RuntimeBundleError("cleanup_inventory_changed")
    for start in range(0, len(order), _BATCH):
        yield
        if _identity(stage) != marker["identity"]:
            raise RuntimeBundleError("cleanup_directory_changed")
        marker["remaining"] = suffix[start : start + _BATCH + 1]
        _save(root / _RECEIPT, marker)
        checked = {Path(".")}
        for name in order[start : start + _BATCH]:
            item = stage / name
            version = entries[name]
            directory = version[2] is None
            info = _plain(item, directory=directory)
            # The Host owns this resolved root. Recheck the staged descendants
            # before mutation without opening a native handle per ancestor.
            for parent in item.relative_to(stage).parents:
                if parent in checked:
                    continue
                info_parent = _plain(stage / parent, directory=True)
                if _version(info_parent, True) != entries[parent.as_posix()]:
                    raise RuntimeBundleError("cleanup_directory_changed")
                checked.add(parent)
            if _version(info, directory) != version:
                raise RuntimeBundleError("cleanup_file_changed")
            if root.name == _LEASE:
                for p in (item.parent, item):
                    mode = p.lstat().st_mode
                    if not mode & stat.S_IWUSR:
                        p.chmod(mode | stat.S_IWUSR)
            if directory:
                item.rmdir()
            else:
                item.unlink()
                counts["files"] += 1
                counts["bytes"] += info.st_size
    if _identity(stage) != marker["identity"]:
        raise RuntimeBundleError("cleanup_directory_changed")
    stage.rmdir()
    _sync_dir(root)
    (root / _RECEIPT).unlink()


def _sweep(root, counts, retained):
    receipt, stage = root / _RECEIPT, root / _STAGE
    if os.path.lexists(receipt):
        marker = json.loads(_read(receipt, 4096))
        if (
            set(marker) != {"version", "name", "identity", "remaining"}
            or marker["version"] != 1
            or not _valid_name(root.name, marker["name"])
            or not isinstance(marker["remaining"], list)
            or not 1 <= len(marker["remaining"]) <= _BATCH + 1
            or not all(
                isinstance(s, str) and (s == "" or _DIGEST.fullmatch(s))
                for s in marker["remaining"]
            )
        ):
            raise RuntimeBundleError("unrecognized_cleanup_receipt")
        if os.path.lexists(stage):
            if _identity(stage) != marker["identity"]:
                raise RuntimeBundleError("cleanup_directory_changed")
            tree = yield from _inventory(stage, root.name, resume=True)
            yield from _erase(root, marker, tree, counts)
        else:
            # A crash either preceded rename or followed successful rmdir.
            # The original, if present, goes through full admission below.
            receipt.unlink()
    if os.path.lexists(stage):
        retained["unknown_cleanup_stage"] += 1
        return
    # Freeze the list before modifying this directory.
    names = []
    for entry in root.iterdir():
        if len(names) >= MAX_TREE_ENTRIES:
            raise RuntimeBundleError("cleanup_listing_budget_exceeded")
        names.append(entry.name)
    for name in names:
        if root.name == _ART and name in {_LOCK, "pins.json"}:
            continue
        if not _valid_name(root.name, name):
            retained["unrecognized_entry"] += 1
            continue
        path = root / name
        try:
            identity = _identity(path)
            tree = yield from _inventory(path, root.name)
        except (ValueError, KeyError, TypeError) as exc:
            retained[getattr(exc, "code", "unknown_inventory")] += 1
            continue
        yield
        if _identity(path) != identity or os.path.lexists(stage):
            raise RuntimeBundleError("cleanup_directory_changed")
        marker = {
            "version": 1,
            "name": name,
            "identity": identity,
            "remaining": [tree[2][0]],
        }
        _save(receipt, marker)
        path.rename(stage)
        _sync_dir(root)
        yield from _erase(root, marker, tree, counts)


def _prune(data, counts, retained):
    data = data.resolve(strict=True)
    artifacts = data / _ART
    with ExitStack() as locks:
        if os.path.lexists(artifacts):
            _plain(artifacts, directory=True)
            if os.path.lexists(artifacts / _LOCK):
                _plain(artifacts / _LOCK)
            locks.callback(RuntimeOwnerLock(artifacts).close)
        for name in (_LEASE, _BUNDLE, _ART):
            root = data / name
            if not os.path.lexists(root):
                continue
            try:
                _plain(root, directory=True)
            except RuntimeBundleError:
                retained["unsafe_root"] += 1
                continue
            pins = root / "pins.json"
            if name == _ART:
                heads = migrate_release_heads(data)
                empty = {"current": {}, "last_good": {}, "release_heads": heads}
                if (
                    os.path.lexists(pins)
                    and json.loads(_read(pins, _PINS_LIMIT)) != empty
                ):
                    _save(pins, empty)
            yield from _sweep(root, counts, retained)
            if (
                name == _ART
                and os.path.lexists(pins)
                and not any(_DIGEST.fullmatch(p.name) for p in root.iterdir())
            ):
                size = _plain(pins).st_size
                pins.unlink()
                counts["files"] += 1
                counts["bytes"] += size


async def prune_legacy_artifacts(data_root, check_current):
    counts, retained = {"files": 0, "bytes": 0}, Counter()
    steps = _prune(Path(data_root), counts, retained)
    done = object()
    try:
        while True:
            check_current()
            if await drain_on_cancel(asyncio.to_thread(next, steps, done)) is done:
                break
    finally:
        await drain_on_cancel(asyncio.to_thread(steps.close))
    return {**counts, "retained": dict(retained)}
