"""Durable verified artifact storage; callers still authorize every returned lease.

Pins preserve bytes only, never permission to start a disabled/uninstalled package.
Disk paths are never executed: load captures a fresh immutable RuntimeBundleLease.
Native Windows path checks do not promise hostile reparse-race protection.
"""

from __future__ import annotations

import functools
import json
import os
import re
import shutil
import tempfile
from pathlib import Path

from ygl_test_subject.bootstrap.coordinator import get_coordinator
from ygl_test_subject.bootstrap.legacy_ledger import (
    _CORE_STREAM,
    _PINS_LIMIT,
    _RELEASE_LIMIT,
    LegacyLedgerReader,
    _plain,
    _read,
    _sync_dir,
)
from ygl_test_subject.bootstrap.loader import CoreGeneration
from ygl_test_subject.extensions.hot_update_protocol import (
    HOST_RELEASE_SCHEMA,
    parse_release,
)
from ygl_test_subject.infrastructure.runtime_owner_lock import RuntimeOwnerLock

from tests.fixtures.legacy_runtime_bundle import RuntimeBundleError, RuntimeBundleStore


class _CoreRecovery:
    """Internal exact-pin recovery authority, captured before a failed start."""

    def __init__(self, root, stream, plugin_id, migrations, pins):
        self.root = root
        self.stream = stream
        self.plugin_id = plugin_id
        self.migrations = migrations
        self.pins = pins


def _write(path, content):
    with path.open("xb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


def _locked(method):
    @functools.wraps(method)
    def call(self, *args, **kwargs):
        with self.kernel.lock:
            self._ensure_open()
            return method(self, *args, **kwargs)

    return call


class ArtifactCache(LegacyLedgerReader):
    """Keep current/previous good artifacts within a separate durable disk budget.

    Each successful capture/load owns one candidate hold. Publish consumes one
    own hold; discard consumes an unused/rejected hold after bundle release.
    Instances share pins, holds and a plain memory-budget ledger through the
    reload-surviving coordinator, but use their own current store implementation.
    Call close only after the instance's runtime is quiet and leases released.
    """

    def __init__(
        self,
        data_root,
        *,
        store=None,
        max_disk_bytes=512 * 1024 * 1024,
        max_entries=256,
        max_pin_entries=128,
    ):
        if any(
            type(n) is not int or n < 1
            for n in (max_disk_bytes, max_entries, max_pin_entries)
        ):
            raise ValueError("invalid cache limits")
        data_root = Path(data_root).absolute()
        # Reject existing links before resolve can hide them.
        for part in (data_root, *data_root.parents):
            if part.exists() or part.is_symlink():
                _plain(part, directory=True)
        self.root = data_root.resolve() / "runtime-artifacts-v1"
        self.root.mkdir(parents=True, exist_ok=True)
        _plain(self.root, directory=True)
        self.max_disk_bytes = max_disk_bytes
        self.max_entries = max_entries
        self.max_pin_entries = max_pin_entries
        self.kernel = get_coordinator()
        self._closed = True
        self._holds = {}
        self._core_admissions = {}
        self._scope = str(self.root)
        with self.kernel.lock:
            states = getattr(self.kernel, "artifact_cache_states", None)
            if states is None:
                states = self.kernel.artifact_cache_states = {}
            if type(states) is not dict:
                raise RuntimeBundleError("cache_registry_invalid")
            state = states.get(self._scope)
            if state is None:
                if len(states) >= 128:
                    raise RuntimeBundleError("cache_registry_budget_exceeded")
                file_lock = RuntimeOwnerLock(self.root)
                try:
                    current, previous, heads = self._load_pins()
                    owned_store = store or RuntimeBundleStore(
                        materialization_parent=data_root / "runtime-leases-v1"
                    )
                    budget = owned_store.budget_state
                except BaseException:
                    file_lock.close()
                    raise
                state = {
                    "current": current,
                    "last_good": previous,
                    "release_heads": heads,
                    "ledger_present": (self.root / "pins.json").exists(),
                    "holds": {},
                    "refs": 0,
                    "file_lock": file_lock,
                    "budget": budget,
                }
                states[self._scope] = state
            else:
                if (
                    state.get("ledger_present")
                    and not (self.root / "pins.json").exists()
                ):
                    raise RuntimeBundleError("cache_pins_missing")
                current, previous, heads = self._load_pins()
                if (
                    current != state["current"]
                    or previous != state["last_good"]
                    or heads != state["release_heads"]
                ):
                    raise RuntimeBundleError("cache_pins_changed")
                owned_store = store or RuntimeBundleStore(
                    shared_budget=state["budget"],
                    materialization_parent=data_root / "runtime-leases-v1",
                )
            if store is not None and store.budget_state is not state["budget"]:
                raise RuntimeBundleError("cache_store_conflict")
            self.store = owned_store
            if state["refs"] >= 128:
                raise RuntimeBundleError("cache_registry_budget_exceeded")
            state["refs"] += 1
            self._state = state
            self._closed = False

    def _ensure_open(self):
        if self._closed:
            raise RuntimeBundleError("cache_closed")

    @property
    def current(self):
        return self._state["current"]

    @property
    def last_good(self):
        return self._state["last_good"]

    @property
    def release_heads(self):
        # Callers must not be able to lower the shared watermark in memory.
        return {
            stream: dict(head) for stream, head in self._state["release_heads"].items()
        }

    @property
    def candidates(self):
        return set(self._state["holds"])

    def _hold(self, key):
        held = self._state["holds"]
        if key not in held and len(held) >= self.max_entries:
            raise RuntimeBundleError("cache_candidate_budget_exceeded")
        self._holds[key] = self._holds.get(key, 0) + 1
        held[key] = held.get(key, 0) + 1

    def _drop_hold(self, key):
        count = self._holds.get(key, 0)
        if not count:
            return
        if count == 1:
            del self._holds[key]
        else:
            self._holds[key] = count - 1
        held = self._state["holds"]
        if held[key] == 1:
            del held[key]
        else:
            held[key] -= 1

    def close(self):
        """Return own holds; final close requires all shared runtime leases released.

        A rejected final close keeps the registry and OS lock, and can be retried
        after actual runtime quiet and lease.release(). No destructor releases it.
        """
        with self.kernel.lock:
            if self._closed:
                return
            if self._state["refs"] == 1 and any(
                self.store.reserved_bytes(kind) for kind in ("core", "dlc")
            ):
                raise RuntimeBundleError("cache_bundles_retained")
            for key, count in tuple(self._holds.items()):
                for _ in range(count):
                    self._drop_hold(key)
            self._state["refs"] -= 1
            self._closed = True
            self._core_admissions.clear()
            if not self._state["refs"] and not self._state["holds"]:
                self._state["file_lock"].close()
                del self.kernel.artifact_cache_states[self._scope]

    @_locked
    def check_package_identity(self, package_id, plugin_id):
        self._assert_pins_unchanged()
        key = self.current.get(package_id)
        if key is not None:
            raw = _read(self._path(key) / "release.json", _RELEASE_LIMIT)
            if self._key(raw) != key or parse_release(raw)["plugin_id"] != plugin_id:
                raise RuntimeBundleError("artifact_tampered")

    def _assert_pins_unchanged(self):
        if self._state.get("ledger_present") and not (self.root / "pins.json").exists():
            raise RuntimeBundleError("cache_pins_missing")
        current, previous, heads = self._load_pins()
        if (
            current != self.current
            or previous != self.last_good
            or heads != self._state["release_heads"]
        ):
            raise RuntimeBundleError("cache_pins_changed")

    def _initialize_core_ledger(self):
        path = self.root / "pins.json"
        if path.exists() and "release_heads" in json.loads(_read(path, _PINS_LIMIT)):
            return
        # Commit recognizable empty new-format metadata before the first Core
        # artifact can reach disk. A failed first head update is then retryable,
        # while a genuinely missing historical ledger remains fail-closed.
        self._save_pins(dict(self.current), dict(self.last_good), self.release_heads)

    @staticmethod
    def _core_identity(bundle):
        doc = bundle.release_doc
        stream = None
        if doc["schema"] != HOST_RELEASE_SCHEMA:
            # The inventory-covered legacy key was already verified by the loader.
            public = json.loads(bundle.read_resource("release-key.json"))
            stream = f"{doc['package_id']}:{public['key_id']}:{doc['channel']}"
            if _CORE_STREAM.fullmatch(stream) is None:
                raise RuntimeBundleError("core_identity_mismatch")
        migrations = tuple(
            sorted(
                (row["path"], row["size"], row["sha256"])
                for row in doc["files"]
                if row["path"].startswith(("sql/", "infrastructure/sqlite/migrations/"))
                and row["path"].endswith(".sql")
            )
        )
        return stream, dict(doc["plugin_id"]), migrations

    def _core_head_check(self, bundle, key):
        stream, _, _ = self._core_identity(bundle)
        if stream is None:
            return None, None
        head = self._state["release_heads"].get(stream)
        sequence = bundle.release_doc["release_sequence"]
        if head is not None and (
            sequence < head["release_sequence"]
            or (sequence == head["release_sequence"] and key != head["digest"])
        ):
            raise RuntimeBundleError("core_release_sequence_rejected")
        return stream, sequence

    def _accept_core(self, bundle, key):
        stream, sequence = self._core_head_check(bundle, key)
        if stream is not None:
            heads = self.release_heads
            head = {"release_sequence": sequence, "digest": key}
            if heads.get(stream) != head:
                heads[stream] = head
                self._check_heads(heads)  # Never evict a historical stream to fit.
                self._save_pins(dict(self.current), dict(self.last_good), heads)
        self._core_admissions[id(bundle)] = (bundle, key, False)

    @_locked
    def check_core_admission(self, bundle, *, fallback=None):
        self._assert_pins_unchanged()
        admission = self._core_admissions.get(id(bundle))
        if admission is None or admission[0] is not bundle or bundle._released:
            raise RuntimeBundleError("core_admission_missing")
        _, key, recovery = admission
        if fallback is not None and fallback != (recovery is not False):
            raise RuntimeBundleError("core_admission_mode_mismatch")
        if recovery is False:
            self._core_head_check(bundle, key)
        else:
            self._check_core_recovery(key, bundle, recovery)
        return key

    @_locked
    def core_recovery_plan(self, bundle):
        self.check_core_admission(bundle)
        stream, plugin_id, migrations = self._core_identity(bundle)
        return _CoreRecovery(
            self._scope,
            stream,
            plugin_id,
            migrations,
            tuple(
                dict.fromkeys(
                    (self.current.get("ygl_core"), self.last_good.get("ygl_core"))
                )
            ),
        )

    def _check_core_recovery(self, key, bundle, recovery):
        stream, plugin_id, migrations = self._core_identity(bundle)
        if (
            not isinstance(recovery, _CoreRecovery)
            or recovery.root != self._scope
            or key is None
            or key not in recovery.pins
            or key not in (self.current.get("ygl_core"), self.last_good.get("ygl_core"))
            or (plugin_id, migrations) != (recovery.plugin_id, recovery.migrations)
            or (recovery.stream is not None and stream != recovery.stream)
            or (stream is not None and stream not in self._state["release_heads"])
        ):
            raise RuntimeBundleError("core_fallback_rejected")

    async def load_core_fallback(self, key, *, recovery, validate):
        """Only the thin entrypoint's failed-start branch uses this exact pin path."""
        return await self._load(key, kind="core", validate=validate, recovery=recovery)

    def _verify_existing(self, root, raw, signature, files):
        cached_raw, cached_signature = self._metadata(root)
        if cached_raw != raw or cached_signature != signature:
            raise RuntimeBundleError("cache_release_changed")
        expected = dict(files)
        expected["release.json"] = raw
        if signature is not None:
            expected["release.sig.json"] = signature
        observed = set()
        count = 0
        for parent, dirs, names in os.walk(root, followlinks=False):
            count += len(dirs) + len(names)
            if count > 8192 or len(Path(parent).relative_to(root).parts) > 24:
                raise RuntimeBundleError("cache_tree_budget_exceeded")
            for name in dirs:
                _plain(Path(parent) / name, directory=True)
            for name in names:
                path = Path(parent) / name
                relative = path.relative_to(root).as_posix()
                if relative not in expected:
                    raise RuntimeBundleError("cache_inventory_changed")
                content = _read(path, len(expected[relative]))
                if content != expected[relative]:
                    raise RuntimeBundleError("cache_payload_changed")
                observed.add(relative)
        if observed != set(expected):
            raise RuntimeBundleError("cache_inventory_changed")

    def _usage(self):
        total, entries = 0, 0
        for entry in self._entries():
            if not entry.is_dir() or entry.is_symlink():
                total += _plain(entry).st_size
                continue
            _plain(entry, directory=True)
            entries += 1
            count = 0
            for parent, dirs, names in os.walk(entry, followlinks=False):
                count += len(dirs) + len(names)
                if count > 8192 or len(Path(parent).relative_to(entry).parts) > 24:
                    raise RuntimeBundleError("cache_tree_budget_exceeded")
                for name in dirs:
                    _plain(Path(parent) / name, directory=True)
                for name in names:
                    total += _plain(Path(parent) / name).st_size
        return total, entries

    async def capture(self, installation_root, *, kind, validate):
        with self.kernel.lock:
            self._ensure_open()
            self._assert_pins_unchanged()
            raw, signature = self._metadata(Path(installation_root))
            release = parse_release(raw)
            key = self._key(raw)
            self._hold(key)
            try:
                bundle = self.store.capture(Path(installation_root), release, kind=kind)
            except BaseException:
                self._drop_hold(key)
                raise
        try:
            receipt = await validate(raw, signature, bundle)
            if receipt is None or receipt is False:
                raise RuntimeBundleError("artifact_untrusted")
            if kind == "core":
                from ygl_test_subject.bootstrap.loader import validate_core_release

                validate_core_release(raw, signature, bundle)
            with self.kernel.lock:
                self._ensure_open()
                self._assert_pins_unchanged()
                if kind == "core":
                    stream, sequence = self._core_head_check(bundle, key)
                    if stream is not None:
                        heads = self.release_heads
                        heads[stream] = {"release_sequence": sequence, "digest": key}
                        self._check_heads(heads)
                    self._initialize_core_ledger()
                self._persist(key, raw, signature, bundle)
                if kind == "core":
                    self._accept_core(bundle, key)
            return bundle, receipt, key
        except BaseException:
            bundle.release()
            with self.kernel.lock:
                if not self._closed:
                    self._drop_hold(key)
            raise

    def _persist(self, key, raw, signature, bundle):
        target = self._path(key)
        if target.exists():
            self._verify_existing(target, raw, signature, bundle.files)
            return
        required = bundle.total_bytes + len(raw) + len(signature or b"")
        used, entries = self._usage()
        if used + required > self.max_disk_bytes or entries + 1 > self.max_entries:
            self.gc()
            used, entries = self._usage()
        if used + required > self.max_disk_bytes or entries + 1 > self.max_entries:
            raise RuntimeBundleError("cache_disk_budget_exceeded")
        staging = Path(tempfile.mkdtemp(prefix=".candidate-", dir=self.root))
        try:
            for name, content in bundle.files.items():
                path = staging / name
                path.parent.mkdir(parents=True, exist_ok=True)
                _write(path, content)
            _write(staging / "release.json", raw)
            if signature is not None:
                _write(staging / "release.sig.json", signature)
            for parent, _, _ in os.walk(staging, topdown=False):
                _sync_dir(parent)
            os.replace(staging, target)
            _sync_dir(self.root)
        finally:
            if staging.exists():
                shutil.rmtree(staging)

    async def load(self, key, *, kind, validate):
        return await self._load(key, kind=kind, validate=validate)

    async def _load(self, key, *, kind, validate, recovery=None):
        with self.kernel.lock:
            self._ensure_open()
            self._assert_pins_unchanged()
            root = self._path(key)
            raw, signature = self._metadata(root)
            if self._key(raw) != key:
                raise RuntimeBundleError("cache_release_changed")
            release = parse_release(raw)
            if (
                kind == "core"
                and release["schema"] == HOST_RELEASE_SCHEMA
                and recovery is None
            ):
                raise RuntimeBundleError("core_admission_missing")
            self._hold(key)
            try:
                bundle = self.store.capture(root, release, kind=kind)
            except BaseException:
                self._drop_hold(key)
                raise
        try:
            self._verify_existing(root, raw, signature, bundle.files)
            receipt = await validate(raw, signature, bundle)
            if receipt is None or receipt is False:
                raise RuntimeBundleError("artifact_untrusted")
            if kind == "core":
                from ygl_test_subject.bootstrap.loader import validate_core_release

                validate_core_release(raw, signature, bundle)
            with self.kernel.lock:
                self._ensure_open()
                self._assert_pins_unchanged()
                if kind == "core":
                    if recovery is None:
                        self._accept_core(bundle, key)
                    else:
                        self._check_core_recovery(key, bundle, recovery)
                        self._core_admissions[id(bundle)] = (bundle, key, recovery)
            return bundle, receipt, key
        except BaseException:
            bundle.release()
            with self.kernel.lock:
                if not self._closed:
                    self._drop_hold(key)
            raise

    @_locked
    def publish(self, package_id, key):
        self._assert_pins_unchanged()
        if package_id == "ygl_core":
            admitted = [
                row
                for row in self._core_admissions.values()
                if row[1] == key and row[2] is False and not row[0]._released
            ]
            if not admitted:
                raise RuntimeBundleError("core_admission_missing")
            self.check_core_admission(admitted[0][0])
        current, previous = dict(self.current), dict(self.last_good)
        old = current.get(package_id)
        if old is not None and old != key:
            previous[package_id] = old
        current[package_id] = key
        self._check_pins(current, previous)
        self._save_pins(current, previous, self.release_heads)
        self._drop_hold(key)

    def _save_pins(self, current, previous, heads):
        self._check_heads(heads)
        payload = json.dumps(
            {"current": current, "last_good": previous, "release_heads": heads},
            sort_keys=True,
        ).encode()
        if len(payload) > _PINS_LIMIT:
            raise RuntimeBundleError("cache_metadata_budget_exceeded")
        used, _ = self._usage()
        pin_path = self.root / "pins.json"
        if pin_path.exists() or pin_path.is_symlink():
            _plain(pin_path)
        # Atomic replacement temporarily keeps both the old and new pin bytes.
        if used + len(payload) > self.max_disk_bytes:
            raise RuntimeBundleError("cache_disk_budget_exceeded")
        fd, name = tempfile.mkstemp(prefix=".pins-", dir=self.root)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.root / "pins.json")
            # Once replace succeeds the visible state changed even if fsync fails.
            self._state["current"], self._state["last_good"] = current, previous
            self._state["release_heads"] = heads
            self._state["ledger_present"] = True
            _sync_dir(self.root)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    @_locked
    def discard(self, key):
        self._path(key)
        self._drop_hold(key)

    @_locked
    def gc(self, *, retained=()):
        retained = set(retained)
        for key in retained:
            self._path(key)
        keep = (
            set(self.current.values())
            | set(self.last_good.values())
            | self.candidates
            | retained
        )
        removed = []
        for item in self._entries():
            if item.name in keep or re.fullmatch(r"[0-9a-f]{64}", item.name) is None:
                continue
            _plain(item, directory=True)
            # Inspect before removal; never follow cache links into business data.
            count = 0
            for parent, dirs, names in os.walk(item, followlinks=False):
                count += len(dirs) + len(names)
                if count > 8192 or len(Path(parent).relative_to(item).parts) > 24:
                    raise RuntimeBundleError("cache_tree_budget_exceeded")
                for name in dirs:
                    _plain(Path(parent) / name, directory=True)
                for name in names:
                    _plain(Path(parent) / name)
            shutil.rmtree(item)
            removed.append(item.name)
        return tuple(removed)


class LegacyCoreGeneration(CoreGeneration):
    async def acquire_admitted(self, cache):
        """Strict production admission, independent of cache attachment order."""
        self.require_installation()
        cache.check_core_admission(self.bundle)
        result = await self.acquire()
        if result["state"] == "acquired":
            self.require_installation()
            cache.check_core_admission(self.bundle)
        return result

    def mount_admitted_core(self, cache, *, fallback):
        if self.receipt is None:
            raise RuntimeBundleError("core_owner_missing")
        self.require_installation()
        cache.check_core_admission(self.bundle, fallback=fallback)
        return self.bundle.mount_core()

    async def _cleanup(self):
        await super()._cleanup()
        cache = getattr(self, "cache", None)
        if cache is not None:
            cache.close()


def core_migration_inventory(bundle):
    """Conservative fallback compatibility proof from a verified closed release."""
    return tuple(
        sorted(
            (row["path"], row["size"], row["sha256"])
            for row in bundle.release_doc["files"]
            if row["path"].startswith(("sql/", "infrastructure/sqlite/migrations/"))
            and row["path"].endswith(".sql")
        )
    )
