"""Read and import one currently installed release without making executable copies."""

from __future__ import annotations

import hashlib
import importlib
import os
import stat
import sys
from pathlib import Path
from uuid import uuid4

from .file_identity import handle_identity, stable_identity
from .hot_update_protocol import HOST_RELEASE_SCHEMA, parse_release
from .release_limits import (
    CORE_MAX_BYTES,
    CORE_MAX_FILE_BYTES,
    CORE_MAX_FILES,
    DLC_MAX_BYTES,
    DLC_MAX_FILE_BYTES,
    DLC_MAX_FILES,
    MAX_DEPTH,
    MAX_TREE_ENTRIES,
    RuntimeBundleError,
)
from .snapshot_importer import SnapshotFinder


def _directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise RuntimeBundleError("installation_root_unavailable")


def _read(path, maximum):
    before = path.lstat()
    if (
        not stat.S_ISREG(before.st_mode)
        or before.st_nlink != 1
        or before.st_size > maximum
        or getattr(before, "st_file_attributes", 0) & 0x400
    ):
        raise RuntimeBundleError("bundle_file_invalid")
    fd = os.open(
        path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    )
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(fd)
        content = stream.read(maximum + 1)
        after = os.fstat(fd)
    if (
        len(content) != before.st_size
        or stable_identity(before) != stable_identity(opened)
        or handle_identity(opened) != handle_identity(after)
        or stable_identity(path.lstat()) != stable_identity(before)
    ):
        raise RuntimeBundleError("bundle_changed")
    return content


def release_metadata(root):
    root = Path(root).absolute()
    for component in (root, *root.parents):
        _directory(component)
    raw = _read(root / "release.json", 2 * 1024 * 1024)
    sidecar = root / "release.sig.json"
    return raw, _read(sidecar, 65536) if os.path.lexists(sidecar) else None


_SDK_PARTS = (
    "",
    "services",
    "declarations",
    "contexts",
    "results",
    "storage",
    "jobs",
    "cards",
    "display",
    "subscriptions",
    "errors",
    "host",
)


def _facade(directory, sdk):
    result = {}
    for part in _SDK_PARTS:
        module = sdk + "." + part if part else sdk
        result[f"{directory}/{part or '__init__'}.py"] = (
            f"from {module} import *\n".encode()
        )
    return result


class InstalledRelease:
    def __init__(self, root, kind):
        self.resource_root = Path(root).absolute()
        self.raw, self.signature = release_metadata(self.resource_root)
        self.release_doc = parse_release(self.raw)
        self.kind = kind
        self.digest = self.release_doc["payload_digest"]
        self.release_digest = hashlib.sha256(self.raw).hexdigest()
        self.inventory = {row["path"]: row for row in self.release_doc["files"]}
        self.total_bytes = sum(row["size"] for row in self.inventory.values())
        maximum, count, per_file = (
            (CORE_MAX_BYTES, CORE_MAX_FILES, CORE_MAX_FILE_BYTES)
            if kind == "core"
            else (DLC_MAX_BYTES, DLC_MAX_FILES, DLC_MAX_FILE_BYTES)
        )
        if (
            len(self.inventory) > count
            or self.total_bytes > maximum
            or any(row["size"] > per_file for row in self.inventory.values())
        ):
            raise RuntimeBundleError("bundle_budget_exceeded")
        for name in self.inventory:
            parts = name.casefold().split("/")
            if "__pycache__" in parts or (
                kind == "dlc"
                and any(
                    part.removesuffix(".py")
                    in {"_api_v2", "yomihime_game_link_sdk", "bootstrap"}
                    for part in parts
                )
            ):
                raise RuntimeBundleError("reserved_package_path")
        if (
            self.release_doc["schema"] == HOST_RELEASE_SCHEMA
            and self.signature is not None
        ):
            raise RuntimeBundleError("artifact_tampered")
        self.namespace = None
        self._finder = None
        self._parent = None
        self._children = set()
        self._released = False

    def require_current_metadata(self):
        if release_metadata(self.resource_root) != (self.raw, self.signature):
            raise RuntimeBundleError("installation_changed")

    def read_resource(self, name):
        row = self.inventory.get(name)
        if self._released or row is None:
            raise RuntimeBundleError("resource_unavailable")
        path = self.resource_root / name
        for component in path.parents:
            _directory(component)
            if component == self.resource_root:
                break
        content = _read(path, row["size"])
        if (
            len(content) != row["size"]
            or hashlib.sha256(content).hexdigest() != row["sha256"]
        ):
            raise RuntimeBundleError("artifact_tampered")
        return content

    def verify_signed_inventory(self):
        if self.release_doc["schema"] == HOST_RELEASE_SCHEMA:
            return
        seen = set()
        visited = 0

        def walk(directory, depth=0, generated=False):
            nonlocal visited
            if depth > MAX_DEPTH:
                raise RuntimeBundleError("bundle_tree_budget_exceeded")
            with os.scandir(directory) as entries:
                names = set()
                for entry in entries:
                    visited += 1
                    if visited > MAX_TREE_ENTRIES or entry.name.casefold() in names:
                        raise RuntimeBundleError("bundle_tree_budget_exceeded")
                    names.add(entry.name.casefold())
                    path = Path(entry.path)
                    meta = entry.stat(follow_symlinks=False)
                    if (
                        stat.S_ISLNK(meta.st_mode)
                        or getattr(meta, "st_file_attributes", 0) & 0x400
                    ):
                        raise RuntimeBundleError("bundle_link_rejected")
                    if stat.S_ISDIR(meta.st_mode):
                        walk(path, depth + 1, generated or entry.name == "__pycache__")
                        continue
                    name = path.relative_to(self.resource_root).as_posix()
                    if name in self.inventory:
                        self.read_resource(name)
                        seen.add(name)
                    elif not generated and name not in {
                        "release.json",
                        "release.sig.json",
                    }:
                        raise RuntimeBundleError("unlisted_file")

        walk(self.resource_root)
        if seen != self.inventory.keys():
            raise RuntimeBundleError("bundle_file_missing")

    def _mount(self, namespace, prefix, facade):
        paths = {
            name[len(prefix) :]: name
            for name in self.inventory
            if name.startswith(prefix) and name.endswith(".py")
        }
        if self._released or self.namespace is not None or not paths:
            raise RuntimeBundleError("invalid_package_mount")
        sources = {name: None for name in paths}
        sources.update(facade)
        origins = {name: str(self.resource_root / path) for name, path in paths.items()}
        finder = SnapshotFinder(
            namespace,
            sources,
            self.digest,
            origins,
            read_source=lambda name: self.read_resource(paths[name]),
        )
        self.namespace = namespace
        self._finder = finder
        sys.meta_path.insert(0, finder)
        return namespace

    def mount_core(self):
        if (
            self.kind != "core"
            or "yomihime_game_link_sdk/__init__.py" not in self.inventory
        ):
            raise RuntimeBundleError("private_sdk_missing")
        namespace = "_ygl_runtime_" + uuid4().hex
        sdk = namespace + ".yomihime_game_link_sdk"
        return self._mount(namespace, "", _facade("packages/_api_v2", sdk))

    def mount_package(self, core, package_id, business_root):
        if (
            self.kind != "dlc"
            or core.namespace is None
            or core._released
            or package_id != self.release_doc["package_id"]
            or not all(part.isidentifier() for part in business_root.split("/"))
        ):
            raise RuntimeBundleError("invalid_package_mount")
        self._mount(
            core.namespace + ".packages.p_" + uuid4().hex,
            business_root + "/",
            _facade("_api_v2", core.namespace + ".yomihime_game_link_sdk"),
        )
        self._parent = core
        core._children.add(self)
        return self.namespace

    def resolve(self, factory_entry):
        if self._released or self._parent is None or factory_entry.count(":") != 1:
            raise RuntimeBundleError("invalid_factory_entry")
        name, attribute = factory_entry.split(":")
        if (
            not all(part.isidentifier() for part in name.split("."))
            or not attribute.isidentifier()
        ):
            raise RuntimeBundleError("invalid_factory_entry")
        sdk = importlib.import_module(
            self._parent.namespace + ".yomihime_game_link_sdk.services"
        )
        value = getattr(importlib.import_module(self.namespace + "." + name), attribute)
        if isinstance(value, type):
            value = value()
        if not isinstance(value, sdk.ModuleFactory):
            raise RuntimeBundleError("factory_type_mismatch")
        return value

    def release(self):
        if self._children:
            return "retained_busy"
        if not self._released and self._finder is not None:
            self._finder._released = True
            sys.meta_path.remove(self._finder)
            for name in tuple(sys.modules):
                if name == self.namespace or name.startswith(self.namespace + "."):
                    sys.modules.pop(name, None)
            if self._parent is not None:
                parent, _, attr = self.namespace.rpartition(".")
                module = sys.modules.get(parent)
                if module is not None and attr in vars(module):
                    delattr(module, attr)
                self._parent._children.discard(self)
        self._released = True
        return "released"
