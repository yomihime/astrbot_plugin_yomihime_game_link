"""Open a Host-selected built-in package from the current installation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

from ...core.contracts.manifests import validate_page_resource_path
from ...extensions.discovery import (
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
    """Outcome of opening the built-in package at its installed location."""

    extension_root: Path
    package_dir: Path
    installed: bool
    trusted: bool
    reason: str | None = None
    inventory: CapturedAssemblyInventory | None = None
    selected: bool = True
    scanner: object = None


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
    """Open a development or operator installation without publishing a mirror."""
    root = _require_directory(Path(plugin_root), "plugin_root")
    if selection is None:
        return BundledExtensionInstallation(root, root, False, False, selected=False)
    if type(selection) is not ReviewedBundleSelection:
        raise BundledExtensionError("bundle_selection_invalid")
    source = _require_directory(root / selection.source_directory, "bundle_root")
    payload = _read_bundled_package(source, selection)
    return BundledExtensionInstallation(
        source,
        source / selection.package_id,
        False,
        True,
        inventory=CapturedAssemblyInventory(
            selection.package_id, payload["manifest"], payload["sources"]
        ),
    )


def open_installed_builtin(release, selection):
    from ...extensions.discovery import DiscoveredPackage
    from ...extensions.disk_manifest import parse_manifest
    from ...extensions.loader import CandidateState, ExtensionCandidate
    from ...extensions.source_snapshot import installed_provenance

    root = release.resource_root
    if selection is None:
        return BundledExtensionInstallation(
            root, root, False, False, selected=False, scanner=lambda _: ()
        )
    if type(selection) is not ReviewedBundleSelection:
        raise BundledExtensionError("bundle_selection_invalid")
    source = root / selection.source_directory
    package = source / selection.package_id
    prefix = package.relative_to(root).as_posix() + "/"
    try:
        manifest_bytes = release.read_resource(prefix + MANIFEST_FILENAME)
    except (OSError, ValueError) as exc:
        reason = (
            "existing_manifest_mismatch"
            if getattr(exc, "code", None) == "artifact_tampered"
            else "bundle_unavailable"
        )
        raise BundledExtensionError(reason) from None
    inventory = CapturedAssemblyInventory(
        selection.package_id,
        manifest_bytes,
        {"assembly.json": release.read_resource(prefix + "assembly.json")},
    )
    manifest = parse_manifest(inventory.manifest)
    if manifest.package_id != selection.package_id:
        raise BundledExtensionError("bundled_manifest_invalid")
    candidate = ExtensionCandidate(
        DiscoveredPackage(
            selection.package_id,
            package,
            manifest,
            _provenance=installed_provenance(
                release, package, selection.package_id, inventory.manifest
            ),
        ),
        CandidateState.DISABLED,
        "not_enabled",
    )

    def scan(scan_root):
        if Path(scan_root) != source:
            raise BundledExtensionError("bundle_root_changed")
        return (candidate,)

    return BundledExtensionInstallation(
        source, package, False, True, inventory=inventory, scanner=scan
    )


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


__all__ = [
    "BundledExtensionError",
    "BundledExtensionInstallation",
    "install_bundled_package",
    "ReviewedBundleSelection",
    "DEFAULT_BUNDLE_SELECTION",
]
