"""Install one trusted-selected source bundle into AstrBot's extension data root."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

from ...core.contracts.manifests import validate_page_resource_path
from ...extensions.discovery import (
    DiscoveredPackage,
    DiscoveryRootError,
    discover_packages,
)
from ...extensions.page_resources import capture_page_resources
from ...extensions.source_snapshot import (
    MAX_PACKAGE_SOURCE_BYTES,
    SourceSnapshotError,
    SourceSnapshotLimits,
    capture_source_bundle,
)
from ...services.trusted_assembly import CapturedAssemblyInventory


@dataclass(frozen=True, slots=True)
class ReviewedBundleSelection:
    """Trusted Host construction only; declarations/clients cannot select code."""

    package_id: str
    source_directory: str = "modules"

    def __post_init__(self):
        if (
            type(self.package_id) is not str
            or re.fullmatch(r"[a-z][a-z0-9_.-]*", self.package_id) is None
        ):
            raise ValueError("invalid reviewed package identity")
        if (
            type(self.source_directory) is not str
            or not self.source_directory
            or any(
                re.fullmatch(r"[A-Za-z0-9_-]+", part) is None
                for part in self.source_directory.split("/")
            )
        ):
            raise ValueError("invalid reviewed package source")


# Release composition selection, not game business logic or a declaration grant.
DEFAULT_BUNDLE_SELECTION = ReviewedBundleSelection("ff14")
MANIFEST_FILENAME = "yomihime.manifest.json"
README_FILENAME = "README.md"
MAX_README_BYTES = 1 * 1024 * 1024
IGNORED_DIRECTORIES = {
    "__pycache__",
    ".cache",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "cache",
    "caches",
}


@dataclass(frozen=True, slots=True)
class BundledExtensionInstallation:
    """Outcome of installing the built-in package into its content root."""

    extension_root: Path
    package_dir: Path
    installed: bool
    trusted: bool
    reason: str | None = None
    inventory: CapturedAssemblyInventory | None = None
    selected: bool = True


class BundledExtensionError(ValueError):
    """The selected package bundle cannot be validated or safely installed."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _scan_failure_reason(error: Exception, fallback: str) -> str:
    code = getattr(error, "code", None)
    if code in ("unsupported_environment", "volume_query_failed"):
        return code
    return fallback


def install_bundled_package(
    plugin_root: str | os.PathLike[str],
    data_dir: str | os.PathLike[str],
    *,
    selection: ReviewedBundleSelection | None = DEFAULT_BUNDLE_SELECTION,
) -> BundledExtensionInstallation:
    """Install one selected package into an immutable content-addressed extension root.

    The package source is statically discovered and captured before any write.
    The fingerprint covers all runtime source plus the manifest and README.
    A fresh version slot is staged outside the Core scan root and published by
    a same-filesystem rename, with at most one revalidated Windows Win5 retry.
    Existing slots and the legacy user extension directory are never modified;
    only a slot matching the current bytes is trusted.
    """
    if os.name == "nt":
        from ...infrastructure.windows.fs import WindowsScanError, _check_runtime

        try:
            _check_runtime()
        except WindowsScanError as exc:
            raise BundledExtensionError(exc.code) from None
    plugin_root_path = _require_directory(Path(plugin_root), "plugin_root")
    data_root = _require_directory(Path(data_dir), "data_root")
    if selection is None:
        return BundledExtensionInstallation(
            data_root, data_root, False, False, selected=False
        )
    if type(selection) is not ReviewedBundleSelection:
        raise BundledExtensionError("bundle_selection_invalid")
    source_root = _require_directory(
        plugin_root_path / selection.source_directory, "bundle_root"
    )
    _validate_path(source_root, plugin_root_path)
    payload = _read_bundled_package(source_root, selection)
    package_directory = selection.package_id
    inventory = CapturedAssemblyInventory(
        selection.package_id, payload["manifest"], payload["sources"]
    )
    fingerprint = _bundle_fingerprint(
        payload["sources"], payload["manifest"], payload["readme"]
    )
    bundle_root = data_root / "bundled_extensions"
    _ensure_directory(bundle_root, data_root)
    extension_root = bundle_root / fingerprint
    package_dir = extension_root / package_directory

    if os.path.lexists(extension_root):
        matches, reason = _matches_existing_slot(bundle_root, extension_root, payload)
        return BundledExtensionInstallation(
            extension_root=extension_root,
            package_dir=package_dir,
            installed=False,
            trusted=matches,
            inventory=inventory if matches else None,
            reason=None if matches else reason,
        )

    parent_identity = None
    try:
        if os.name == "nt":
            parent_identity = _windows_bundle_identity(bundle_root)
    except (OSError, ValueError) as exc:
        return BundledExtensionInstallation(
            extension_root,
            package_dir,
            False,
            False,
            reason=_scan_failure_reason(exc, "package_write_failed"),
        )

    for _ in range(8):
        staging = bundle_root / f".bundle-{fingerprint}-{secrets.token_hex(8)}.stage"
        try:
            staging.mkdir()
            break
        except FileExistsError:
            continue
        except PermissionError:
            return BundledExtensionInstallation(
                extension_root=extension_root,
                package_dir=package_dir,
                installed=False,
                trusted=False,
                reason="package_permission_denied",
            )
        except OSError:
            return BundledExtensionInstallation(
                extension_root=extension_root,
                package_dir=package_dir,
                installed=False,
                trusted=False,
                reason="package_root_unavailable",
            )
    else:
        return BundledExtensionInstallation(
            extension_root=extension_root,
            package_dir=package_dir,
            installed=False,
            trusted=False,
            reason="package_root_unavailable",
        )

    try:
        _validate_path(staging, bundle_root)
        staged_identity = None
        if os.name == "nt":
            staged_identity = _windows_bundle_identity(bundle_root, staging)
            _require_bundle_parent(staged_identity, parent_identity)
            if staged_identity.slot_id is None:
                raise BundledExtensionError("bundle_identity_changed")
        staged_package_dir = staging / package_directory
        staged_package_dir.mkdir()
        _write_package(
            staged_package_dir,
            payload["sources"],
            payload["manifest"],
            payload["readme"],
        )
        matches, reason = _matches_current_bundle(
            staging,
            staged_package_dir,
            payload["sources"],
            payload["manifest"],
            payload["readme"],
        )
        if not matches:
            return BundledExtensionInstallation(
                extension_root=extension_root,
                package_dir=package_dir,
                installed=False,
                trusted=False,
                reason=reason or "package_write_failed",
            )
        _validate_path(staging, bundle_root)
        installed, matches, reason = _publish_staged_bundle(
            bundle_root,
            staging,
            extension_root,
            payload,
            parent_identity,
            staged_identity,
        )
    except PermissionError:
        return BundledExtensionInstallation(
            extension_root=extension_root,
            package_dir=package_dir,
            installed=False,
            trusted=False,
            reason="package_permission_denied",
        )
    except (OSError, ValueError) as exc:
        return BundledExtensionInstallation(
            extension_root=extension_root,
            package_dir=package_dir,
            installed=False,
            trusted=False,
            reason=_scan_failure_reason(exc, "package_write_failed"),
        )

    return BundledExtensionInstallation(
        extension_root=extension_root,
        package_dir=package_dir,
        installed=installed,
        trusted=matches,
        inventory=inventory if matches else None,
        reason=None if matches else reason,
    )


@dataclass(frozen=True, slots=True)
class _BundleDirectoryIdentity:
    volume_guid: str
    volume_serial: int
    parent_id: int
    slot_id: int | None


def _windows_bundle_identity(
    bundle_root: Path, slot: Path | None = None
) -> _BundleDirectoryIdentity:
    """Observe one directory/absent child by native FileID; close before returning.

    Absence means two successful enumerations of the pinned, original parent.
    An inaccessible, ambiguous, linked or changed entry is never absence.
    """
    from ...infrastructure.windows import fs

    spec = fs._parse_root(bundle_root)
    native = fs._Native()
    guid = fs._volume_name(native, spec.drive_root)
    handles = []
    try:
        volume = fs._open_volume_root(native, guid)
        handles.append(volume)
        serial, maximum = fs._volume_serial(native, volume)
        parent = volume
        parent_id = fs._file_id(fs._get_info(native, parent))
        if not parent_id:
            raise BundledExtensionError("bundle_identity_changed")
        for component in spec.components:
            parent, parent_id = fs._lookup_component(
                native, volume, parent_id, component, serial, maximum
            )
            handles.append(parent)
        slot_id = None
        if slot is not None:
            if slot.parent != bundle_root:
                raise BundledExtensionError("path_escape")
            # Each lookup gets a fresh directory cursor. The held parent cannot
            # be renamed/deleted while these non-delete-sharing handles live.
            observations = []
            for _ in range(2):
                cursor = fs._reopen_directory(native, volume, parent_id, serial)
                handles.append(cursor)
                entries = fs._enumerate(
                    native,
                    cursor,
                    max_entries=fs.COMPONENT_LOOKUP_LIMIT,
                    max_component=maximum,
                    target_name=slot.name,
                )
                matches = [
                    entry
                    for entry in entries
                    if entry.name.casefold() == slot.name.casefold()
                ]
                if not matches:
                    observations.append(None)
                    continue
                if len(matches) != 1 or matches[0].name != slot.name:
                    raise BundledExtensionError("bundle_identity_changed")
                entry = matches[0]
                if (
                    entry.attributes & fs.FILE_ATTRIBUTE_REPARSE_POINT
                    or not entry.attributes & fs.FILE_ATTRIBUTE_DIRECTORY
                ):
                    raise BundledExtensionError("bundle_identity_changed")
                child = fs._open_file_by_id(
                    native, volume, entry.file_id, directory=True
                )
                handles.append(child)
                fs._verify_opened(native, child, entry.file_id, serial, directory=True)
                observations.append(entry.file_id)
            if observations[0] != observations[1]:
                raise BundledExtensionError("bundle_identity_changed")
            slot_id = observations[0]
        fs._verify_opened(native, parent, parent_id, serial, directory=True)
        if fs._volume_name(native, spec.drive_root).casefold() != guid.casefold():
            raise BundledExtensionError("bundle_identity_changed")
        return _BundleDirectoryIdentity(guid.casefold(), serial, parent_id, slot_id)
    finally:
        # _Handle.close sets its bool before CloseHandle. Require the actual
        # calls to succeed, even when unwinding another failure, and attempt all.
        close_error = None
        for handle in reversed(handles):
            try:
                handle.close()
            except Exception as exc:
                if close_error is None:
                    close_error = exc
        if close_error is not None:
            raise BundledExtensionError("bundle_handle_close_failed") from close_error


def _require_bundle_parent(
    observed: _BundleDirectoryIdentity, original: _BundleDirectoryIdentity
) -> None:
    if (
        observed.volume_guid != original.volume_guid
        or observed.volume_serial != original.volume_serial
        or observed.parent_id != original.parent_id
    ):
        raise BundledExtensionError("bundle_identity_changed")


def _check_windows_slot(
    bundle_root: Path,
    slot: Path,
    payload: Mapping[str, object],
    parent: _BundleDirectoryIdentity,
    *,
    expected_id: int | None = None,
) -> tuple[bool, str | None, bool]:
    """Return (matches, reason, absent), never converting unknown to absent."""
    before = _windows_bundle_identity(bundle_root, slot)
    _require_bundle_parent(before, parent)
    if before.slot_id is None:
        if expected_id is not None:
            raise BundledExtensionError("bundle_identity_changed")
        return False, None, True
    if expected_id is not None and before.slot_id != expected_id:
        raise BundledExtensionError("bundle_identity_changed")
    matches, reason = _matches_existing_slot(bundle_root, slot, payload)
    after = _windows_bundle_identity(bundle_root, slot)
    if before != after:
        raise BundledExtensionError("bundle_identity_changed")
    return matches, reason, False


def _publish_staged_bundle(
    bundle_root: Path,
    staging: Path,
    extension_root: Path,
    payload: Mapping[str, object],
    parent: _BundleDirectoryIdentity | None,
    staged: _BundleDirectoryIdentity | None,
) -> tuple[bool, bool, str | None]:
    """Publish once, with at most one revalidated final Windows Win5 attempt."""
    if os.name != "nt":
        try:
            os.rename(staging, extension_root)
        except FileExistsError:
            matches, reason = _matches_existing_slot(
                bundle_root, extension_root, payload
            )
            return False, matches, reason
        matches, reason = _matches_existing_slot(bundle_root, extension_root, payload)
        return True, matches, reason
    if parent is None or staged is None or staged.slot_id is None:
        raise BundledExtensionError("bundle_identity_changed")
    _require_bundle_parent(staged, parent)
    matches, reason, _ = _check_windows_slot(
        bundle_root, staging, payload, parent, expected_id=staged.slot_id
    )
    if not matches:
        return False, False, reason
    try:
        os.rename(staging, extension_root)
    except (FileExistsError, PermissionError) as first_error:
        win5 = (
            isinstance(first_error, PermissionError)
            and getattr(first_error, "winerror", None) == 5
        )
        if not isinstance(first_error, FileExistsError) and not win5:
            raise
        matches, reason, absent = _check_windows_slot(
            bundle_root, extension_root, payload, parent
        )
        if not absent:
            return False, matches, reason
        if not win5:
            raise first_error
        # Keep the original payload, paths and native identities. There is no
        # loop, sleep, fresh staging or recapture of the source checkout.
        matches, reason, _ = _check_windows_slot(
            bundle_root, staging, payload, parent, expected_id=staged.slot_id
        )
        if not matches:
            return False, False, reason
        try:
            os.rename(staging, extension_root)
        except (FileExistsError, PermissionError) as second_error:
            if not isinstance(second_error, FileExistsError) and not (
                isinstance(second_error, PermissionError)
                and getattr(second_error, "winerror", None) == 5
            ):
                raise
            matches, reason, absent = _check_windows_slot(
                bundle_root, extension_root, payload, parent
            )
            if absent:
                raise
            return False, matches, reason
    matches, reason, _ = _check_windows_slot(
        bundle_root, extension_root, payload, parent, expected_id=staged.slot_id
    )
    return True, matches, reason


def _bundle_fingerprint(
    sources: Mapping[str, bytes], manifest: bytes, readme: bytes
) -> str:
    records = dict(sources)
    records[MANIFEST_FILENAME] = manifest
    records[README_FILENAME] = readme
    digest = hashlib.sha256(b"yomihime-bundled-extension-v1\0")
    package_id = json.loads(manifest)["package_id"].encode("utf-8")
    digest.update(len(package_id).to_bytes(8, "big"))
    digest.update(package_id)
    for relative, content in sorted(records.items()):
        name = relative.encode("utf-8")
        digest.update(len(name).to_bytes(8, "big"))
        digest.update(name)
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return digest.hexdigest()


def _matches_existing_slot(
    bundle_root: Path, extension_root: Path, payload: Mapping[str, object]
) -> tuple[bool, str | None]:
    try:
        _validate_path(extension_root, bundle_root)
        if not extension_root.is_dir():
            return False, "existing_bundle_slot_invalid"
        entries = tuple(extension_root.iterdir())
        if len(entries) != 1 or entries[0].name != payload["package_directory"]:
            return False, "existing_bundle_slot_mismatch"
        _validate_path(entries[0], extension_root)
        if not entries[0].is_dir():
            return False, "existing_bundle_slot_invalid"
        matches, reason = _matches_current_bundle(
            extension_root,
            entries[0],
            payload["sources"],
            payload["manifest"],
            payload["readme"],
        )
        if not matches:
            return False, reason
        final_entries = tuple(extension_root.iterdir())
        if (
            len(final_entries) != 1
            or final_entries[0].name != payload["package_directory"]
        ):
            return False, "existing_bundle_slot_changed"
        _validate_path(final_entries[0], extension_root)
        return True, None
    except (OSError, ValueError):
        return False, "existing_bundle_slot_unavailable"


def _read_bundled_package(
    source_root: Path, selection=DEFAULT_BUNDLE_SELECTION
) -> dict[str, object]:
    try:
        packages = discover_packages(source_root)
    except DiscoveryRootError as exc:
        raise BundledExtensionError(
            _scan_failure_reason(exc, "bundle_unavailable")
        ) from None
    matches = tuple(
        package
        for package in packages
        if package.package_id == selection.package_id
        and package.package_dir.name == selection.package_id
        and package.valid
    )
    if len(matches) != 1:
        raise BundledExtensionError("bundled_manifest_invalid")
    package = matches[0]
    provenance = package._provenance
    if provenance is None:
        raise BundledExtensionError("bundled_provenance_missing")
    try:
        limits = SourceSnapshotLimits(max_runtime_bytes=MAX_PACKAGE_SOURCE_BYTES)
        snapshot = capture_source_bundle(provenance, limits)
    except (SourceSnapshotError, OSError, ValueError):
        raise BundledExtensionError("bundled_source_invalid") from None

    resources = dict(capture_page_resources(provenance, package.manifest))
    source_paths = set(snapshot.files)
    for module in package.manifest.modules:
        factory_module = module.factory_entry.split(":", 1)[0].replace(".", "/")
        if not {factory_module + ".py", factory_module + "/__init__.py"} & source_paths:
            raise BundledExtensionError("bundled_factory_missing")
    inventory = _inventory_package(package.package_dir)
    python_paths = {relative for relative in inventory if relative.endswith(".py")}
    if python_paths != source_paths:
        raise BundledExtensionError("bundled_source_mismatch")
    auxiliary = {}
    auxiliary_paths = {
        "assembly.json",
    }
    for relative in auxiliary_paths & inventory:
        auxiliary[relative] = _read_stable_file(
            package.package_dir / relative, source_root, max_bytes=262_144
        )
    required_files = {MANIFEST_FILENAME, README_FILENAME}
    if not required_files <= inventory:
        raise BundledExtensionError("bundled_documentation_missing")
    if inventory != source_paths | set(resources) | set(auxiliary) | required_files:
        raise BundledExtensionError("bundled_package_has_unreviewed_files")

    manifest = _read_stable_file(
        package.package_dir / MANIFEST_FILENAME,
        source_root,
        max_bytes=262_144,
    )
    if hashlib.sha256(manifest).digest() != provenance.manifest_sha256:
        raise BundledExtensionError("bundled_manifest_changed")
    readme = _read_stable_file(
        package.package_dir / README_FILENAME,
        source_root,
        max_bytes=MAX_README_BYTES,
    )
    # Recheck every captured component and inventory. The selected release
    # identity is Host trust; this comparison establishes byte consistency.
    if _inventory_package(package.package_dir) != inventory:
        raise BundledExtensionError("bundled_package_changed")
    if dict(capture_source_bundle(provenance, limits).files) != dict(snapshot.files):
        raise BundledExtensionError("bundled_source_changed")
    if dict(capture_page_resources(provenance, package.manifest)) != resources:
        raise BundledExtensionError("bundled_resource_changed")
    for relative, content in auxiliary.items():
        if (
            _read_stable_file(
                package.package_dir / relative, source_root, max_bytes=262_144
            )
            != content
        ):
            raise BundledExtensionError("bundled_assembly_changed")
    return {
        "package_directory": selection.package_id,
        "sources": MappingProxyType({**dict(snapshot.files), **resources, **auxiliary}),
        "manifest": manifest,
        "readme": readme,
    }


def _matches_current_bundle(
    extension_root: Path,
    target: Path,
    sources: Mapping[str, bytes],
    manifest: bytes,
    readme: bytes,
) -> tuple[bool, str | None]:
    try:
        _validate_path(target, extension_root)
        if not target.is_dir():
            return False, "existing_package_invalid"
        inventory = _inventory_package(target)
        expected_paths = set(sources) | {MANIFEST_FILENAME, README_FILENAME}
        if inventory != expected_paths:
            return False, "existing_package_mismatch"

        package = _find_package(extension_root, target)
        if (
            package is None
            or not package.valid
            or package.package_id != json.loads(manifest)["package_id"]
        ):
            return False, "existing_manifest_invalid"
        provenance = package._provenance
        if provenance is None:
            return False, "existing_provenance_missing"
        snapshot = capture_source_bundle(
            provenance,
            SourceSnapshotLimits(max_runtime_bytes=MAX_PACKAGE_SOURCE_BYTES),
        )
        if dict(snapshot.files) != {
            key: value for key, value in sources.items() if key.endswith(".py")
        }:
            return False, "existing_source_mismatch"
        resources = capture_page_resources(provenance, package.manifest)
        if dict(resources) != {
            key: value
            for key, value in sources.items()
            if key in {r.path for m in package.manifest.modules for r in m.resources}
        }:
            return False, "existing_resource_mismatch"
        for relative, content in sources.items():
            if not relative.endswith(".py") and relative not in resources:
                if (
                    _read_stable_file(
                        target / relative, extension_root, max_bytes=262_144
                    )
                    != content
                ):
                    return False, "existing_assembly_mismatch"
        actual_manifest = _read_stable_file(
            target / MANIFEST_FILENAME, extension_root, max_bytes=262_144
        )
        if actual_manifest != manifest:
            return False, "existing_manifest_mismatch"
        actual_readme = _read_stable_file(
            target / README_FILENAME,
            extension_root,
            max_bytes=MAX_README_BYTES,
        )
        if actual_readme != readme:
            return False, "existing_readme_mismatch"

        # Re-scan once after all reads so a replaced manifest or package tree
        # cannot inherit trust from the first static discovery result.
        checked = _find_package(extension_root, target)
        if (
            checked is None
            or not checked.valid
            or checked.package_id != json.loads(manifest)["package_id"]
        ):
            return False, "existing_package_changed"
        checked_provenance = checked._provenance
        if checked_provenance is None:
            return False, "existing_package_changed"
        checked_snapshot = capture_source_bundle(
            checked_provenance,
            SourceSnapshotLimits(max_runtime_bytes=MAX_PACKAGE_SOURCE_BYTES),
        )
        if dict(checked_snapshot.files) != {
            key: value for key, value in sources.items() if key.endswith(".py")
        }:
            return False, "existing_package_changed"
        if checked_provenance.manifest_sha256 != hashlib.sha256(manifest).digest():
            return False, "existing_package_changed"
        return True, None
    except (OSError, ValueError, SourceSnapshotError) as exc:
        return False, _scan_failure_reason(exc, "existing_package_unavailable")


def _find_package(root: Path, target: Path) -> DiscoveredPackage | None:
    packages = discover_packages(root)
    found = tuple(
        package
        for package in packages
        if package.package_dir.name == target.name
        and package.package_dir.parent == root
    )
    return found[0] if len(found) == 1 else None


def _write_package(
    target: Path,
    sources: Mapping[str, bytes],
    manifest: bytes,
    readme: bytes,
) -> None:
    files = dict(sources)
    files[README_FILENAME] = readme
    files[MANIFEST_FILENAME] = manifest
    for relative, content in sorted(
        files.items(), key=lambda item: item[0] == MANIFEST_FILENAME
    ):
        destination = target / _safe_relative(relative)
        destination.parent.mkdir(parents=True, exist_ok=True)
        _validate_path(destination.parent, target)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        descriptor = os.open(destination, flags, 0o600)
        try:
            with os.fdopen(descriptor, "wb", closefd=False) as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            os.close(descriptor)


def _inventory_package(package_root: Path) -> set[str]:
    package_root = _require_directory(package_root, "package_root")
    found: set[str] = set()
    pending = [package_root]
    while pending:
        current = pending.pop()
        for entry in sorted(current.iterdir(), key=lambda item: item.name):
            resolved = _validate_path(entry, package_root)
            metadata = resolved.stat()
            if stat.S_ISDIR(metadata.st_mode):
                if resolved.relative_to(package_root).as_posix() == "pages/src":
                    continue
                if entry.name not in IGNORED_DIRECTORIES:
                    pending.append(resolved)
                continue
            if not stat.S_ISREG(metadata.st_mode):
                raise BundledExtensionError("package_entry_invalid")
            relative = resolved.relative_to(package_root).as_posix()
            if relative == "pages/resources.json":
                continue
            if relative.endswith(".py") or relative in {
                MANIFEST_FILENAME,
                README_FILENAME,
                "assembly.json",
            }:
                found.add(relative)
            else:
                validate_page_resource_path(relative)
                found.add(relative)
    return found


def _read_stable_file(path: Path, allowed_root: Path, *, max_bytes: int) -> bytes:
    safe_path = _validate_path(path, allowed_root)
    before_path = safe_path.stat()
    if not stat.S_ISREG(before_path.st_mode) or before_path.st_nlink > 1:
        raise BundledExtensionError("file_not_regular")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(safe_path, flags)
    try:
        before = os.fstat(descriptor)
        _reject_link(safe_path, before, "bundle_file")
        if _file_identity(before) != _file_identity(before_path):
            raise BundledExtensionError("file_changed")
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining:
            chunk = os.read(descriptor, min(65_536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        content = b"".join(chunks)
        if len(content) > max_bytes:
            raise BundledExtensionError("file_budget_exceeded")
        after = os.fstat(descriptor)
        final_path = _validate_path(path, allowed_root)
        if _file_identity(before) != _file_identity(after) or final_path != safe_path:
            raise BundledExtensionError("file_changed")
        if _file_identity(after) != _file_identity(final_path.stat()):
            raise BundledExtensionError("file_changed")
        return content
    finally:
        os.close(descriptor)


def _validate_path(path: Path, allowed_root: Path) -> Path:
    raw_root = Path(os.path.abspath(allowed_root))
    _reject_path_components(raw_root, "bundle_root")
    root = raw_root.resolve(strict=True)
    candidate = Path(os.path.abspath(path))
    try:
        relative = candidate.relative_to(root)
    except ValueError:
        raise BundledExtensionError("path_escape") from None
    current = root
    for part in relative.parts:
        current = current / part
        metadata = current.lstat()
        _reject_link(current, metadata, "bundle_path")
    resolved = candidate.resolve(strict=True)
    try:
        resolved.relative_to(root)
    except ValueError:
        raise BundledExtensionError("path_escape") from None
    return resolved


def _require_directory(path: Path, label: str) -> Path:
    candidate = Path(os.path.abspath(path))
    _reject_path_components(candidate, label)
    resolved = candidate.resolve(strict=True)
    if not resolved.is_dir():
        raise BundledExtensionError(f"{label}_not_directory")
    return resolved


def _ensure_directory(path: Path, allowed_parent: Path) -> None:
    try:
        path.mkdir()
    except FileExistsError:
        pass
    except PermissionError:
        raise BundledExtensionError("extension_root_permission_denied") from None
    except OSError:
        raise BundledExtensionError("extension_root_unavailable") from None
    try:
        _validate_path(path, allowed_parent)
    except (OSError, ValueError):
        raise BundledExtensionError("extension_root_unsafe") from None
    if not path.is_dir():
        raise BundledExtensionError("extension_root_not_directory")


def _reject_path_components(path: Path, label: str) -> None:
    for component in reversed((path, *path.parents)):
        try:
            metadata = component.lstat()
        except OSError:
            raise BundledExtensionError(f"{label}_unavailable") from None
        _reject_link(component, metadata, label)


def _reject_link(path: Path, metadata: os.stat_result, label: str) -> None:
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if (
        stat.S_ISLNK(metadata.st_mode)
        or getattr(path, "is_junction", lambda: False)()
        or bool(getattr(metadata, "st_file_attributes", 0) & reparse_flag)
    ):
        raise BundledExtensionError(f"{label}_linked")
    if stat.S_ISREG(metadata.st_mode) and metadata.st_nlink > 1:
        raise BundledExtensionError(f"{label}_hard_linked")


def _file_identity(metadata: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_nlink,
    )


def _safe_relative(relative: str) -> Path:
    if (
        type(relative) is not str
        or not relative
        or relative.startswith("/")
        or "\\" in relative
        or any(part in {"", ".", ".."} for part in relative.split("/"))
    ):
        raise BundledExtensionError("source_path_invalid")
    return Path(*relative.split("/"))


__all__ = [
    "BundledExtensionError",
    "BundledExtensionInstallation",
    "install_bundled_package",
    "ReviewedBundleSelection",
    "DEFAULT_BUNDLE_SELECTION",
]
