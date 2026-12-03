"""Offline builder and isolated scanner probe for the R artifact preflight."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
EXPECTED_WHEEL_SHA256 = (
    "d1c2ec08f6405dec2668e0afe83207294be6760a04345262a2a2b8bfb7a04f48"
)


@dataclass(frozen=True, slots=True)
class InstalledSdk:
    """A freshly built and installed SDK wheel with its verified digest."""

    wheel_path: Path
    site_root: Path
    sha256: str


def build_and_install_pinned_sdk(work_root: Path) -> InstalledSdk:
    """Build and install the reviewed wheel without network or repo build residue."""

    if version("setuptools") != "80.9.0" or version("wheel") != "0.45.1":
        raise RuntimeError(
            "R preflight requires the K-reviewed local build tool versions"
        )

    from ygl_test_subject.scripts.build_dashboard_zip import validate_wheel
    from ygl_test_subject.scripts.build_release import build_sdk_wheel

    work = Path(work_root)
    site_root = work / "installed-sdk"
    site_root.mkdir()
    wheel_input = os.environ.get("YGL_TEST_SDK_WHEEL")
    wheel = (
        Path(wheel_input).resolve(strict=True)
        if wheel_input
        else build_sdk_wheel(work / "sdk-build", REPOSITORY_ROOT)
    )
    # An invalid supplied artifact is an error, never a reason to rebuild.
    validate_wheel(wheel)
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    if wheel.name != "yomihime_game_link_sdk-0.1.0a25.dev50-py3-none-any.whl":
        raise RuntimeError(
            "SDK wheel name or version does not match the reviewed artifact"
        )
    if digest != EXPECTED_WHEEL_SHA256:
        raise RuntimeError("SDK wheel does not match the reviewed SHA-256 pin")

    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--no-cache-dir",
            "--no-index",
            "--no-deps",
            "--target",
            str(site_root),
            str(wheel),
        ],
        check=True,
        cwd=work,
        capture_output=True,
        text=True,
    )
    return InstalledSdk(wheel_path=wheel, site_root=site_root, sha256=digest)


def bind_installed_sdk_test_graph(
    plugin_namespace: str, site_root: Path
) -> tuple[str, ...]:
    """Bind a verified development wheel only inside an isolated TEST namespace.

    Production captures its vendored private graph and never calls this helper.
    The offline wheel examples use absolute SDK imports, so this development
    fixture aliases the exact installed concrete module objects for relative
    Core imports. It never changes canonical modules or imports example factories.
    """
    import importlib

    installed_root = Path(site_root).resolve(strict=True) / "yomihime_game_link_sdk"
    sdk = importlib.import_module("yomihime_game_link_sdk")
    if Path(sdk.__file__).resolve() != installed_root / "__init__.py":
        raise AssertionError("development SDK must originate in the installed target")
    if plugin_namespace not in sys.modules or not plugin_namespace.startswith("ygl_"):
        raise AssertionError("an explicit isolated test package is required")
    concrete = {"yomihime_game_link_sdk": sdk}
    for source in sorted(installed_root.glob("*.py")):
        if source.name == "__init__.py":
            continue
        name = "yomihime_game_link_sdk." + source.stem
        module = importlib.import_module(name)
        if Path(module.__file__).resolve() != source.resolve():
            raise AssertionError("SDK concrete module escaped the installed target")
        concrete[name] = module
    aliases = []
    for name, module in concrete.items():
        private_name = plugin_namespace + "." + name
        previous = sys.modules.get(private_name)
        if previous is not None and previous is not module:
            raise AssertionError("test private SDK graph was imported before binding")
        sys.modules[private_name] = module
        aliases.append(private_name)
    setattr(sys.modules[plugin_namespace], "yomihime_game_link_sdk", sdk)
    if any("._examples." in name and name.endswith(".module") for name in sys.modules):
        raise AssertionError("development binding eagerly imported an example factory")
    return tuple(aliases)


STATIC_SCAN_PROBE = r"""
import importlib.metadata
import importlib.util
import json
import sys
import threading
from pathlib import Path

site_root, repository_root, extension_root = map(Path, sys.argv[1:4])
sys.path.insert(0, str(repository_root))
sys.path.insert(0, str(site_root))

spec = importlib.util.spec_from_file_location(
    "ygl_r_preflight_subject",
    repository_root / "__init__.py",
    submodule_search_locations=[str(repository_root)],
)
assert spec is not None and spec.loader is not None
plugin = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = plugin
spec.loader.exec_module(plugin)

import yomihime_game_link_sdk
# Load the standalone test helper without importing the parent tests package.
helper_spec = importlib.util.spec_from_file_location("_ygl_static_installed_sdk_fixture", repository_root / "tests/fixtures/b05_runtime.py")
helper = importlib.util.module_from_spec(helper_spec)
sys.modules[helper_spec.name] = helper
helper_spec.loader.exec_module(helper)
private_sdk_names = helper.bind_installed_sdk_test_graph(spec.name, site_root)
assert private_sdk_names and sys.modules[spec.name + ".yomihime_game_link_sdk"] is yomihime_game_link_sdk
from ygl_r_preflight_subject.extensions.discovery import DiscoveryRootError
from ygl_r_preflight_subject.extensions.loader import CandidateState, ExtensionLoader
from ygl_r_preflight_subject.core.registry import Registry
from ygl_r_preflight_subject.services.b05_runtime import (
    extract_installed_sdk_examples,
)

assert Path(yomihime_game_link_sdk.__file__).resolve().is_relative_to(site_root.resolve())
assert importlib.metadata.version("yomihime-game-link-sdk") == "0.1.0a25.dev50"
before_threads = {thread.ident for thread in threading.enumerate()}
registry = Registry()
before_snapshot = registry.snapshot()
examples = extract_installed_sdk_examples(extension_root)
assert tuple(example.package_id for example in examples) == (
    "empty_module", "offline_sample"
)
try:
    candidates = ExtensionLoader().scan(str(extension_root))
except DiscoveryRootError as exc:
    if "handle-relative no-follow filesystem support" in str(exc):
        print(json.dumps({"unsupported": str(exc)}))
        raise SystemExit(0)
    raise
assert registry.snapshot() is before_snapshot
assert before_snapshot.modules == {}
assert before_snapshot.routes == {}
assert before_snapshot.tools == {}
assert {thread.ident for thread in threading.enumerate()} == before_threads

example_files = {
    path.resolve()
    for path in extension_root.rglob("*")
    if path.is_file()
}
loaded_from_extension = set()
for module in tuple(sys.modules.values()):
    origin = getattr(module, "__file__", None)
    if isinstance(origin, str):
        try:
            resolved = Path(origin).resolve()
        except OSError:
            continue
        if resolved in example_files:
            loaded_from_extension.add(resolved)
assert not loaded_from_extension

summary = []
for candidate in candidates:
    package = candidate.package
    assert candidate.state is CandidateState.DISABLED
    assert package.valid and package.enabled is False
    modules = []
    for module in package.manifest.modules:
        modules.append({
            "module_id": module.module_id,
            "capabilities": len(module.capabilities),
            "commands": len(module.commands),
            "tools": len(module.tools),
            "config_fields": len(module.config_fields),
            "schedules": len(module.schedules),
            "subscriptions": len(module.subscriptions),
        })
    summary.append({
        "package_id": package.package_id,
        "state": candidate.state.value,
        "enabled": package.enabled,
        "reason_code": candidate.reason_code,
        "modules": modules,
    })

assert {item["package_id"] for item in summary} == {
    "empty_module", "offline_sample"
}
expected_modules = {
    "empty_module": [],
    "offline_sample": [
        {
            "module_id": "status",
            "capabilities": 14,
            "commands": 14,
            "tools": 3,
            "config_fields": 3,
            "schedules": 2,
            "subscriptions": 2,
        },
        {
            "module_id": "source",
            "capabilities": 1,
            "commands": 1,
            "tools": 0,
            "config_fields": 0,
            "schedules": 0,
            "subscriptions": 0,
        },
    ],
}
assert {
    item["package_id"]: item["modules"]
    for item in summary
} == expected_modules
print(json.dumps(summary, sort_keys=True))
"""


def run_installed_artifact_static_scan(
    installed: InstalledSdk,
    extension_root: Path,
) -> list[dict[str, object]]:
    """Run resource extraction and E scan in an isolated installed-wheel process."""

    repository_root = REPOSITORY_ROOT
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            STATIC_SCAN_PROBE,
            str(installed.site_root),
            str(repository_root),
            str(extension_root),
        ],
        check=True,
        cwd=installed.site_root.parent,
        capture_output=True,
        text=True,
    )
    import json

    return json.loads(result.stdout)


__all__ = [
    "EXPECTED_WHEEL_SHA256",
    "InstalledSdk",
    "build_and_install_pinned_sdk",
    "bind_installed_sdk_test_graph",
    "run_installed_artifact_static_scan",
]
