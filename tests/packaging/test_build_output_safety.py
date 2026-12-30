"""Build destinations cannot overwrite inputs or follow linked output files."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from scripts import build_dashboard_zip as dashboard
from scripts import build_release as release


class BuildOutputSafetyTests(unittest.TestCase):
    def _windows_short_path(self, path):
        if os.name != "nt":
            self.skipTest("Real Windows 8.3 aliases are required for this scenario")
        import ctypes
        from ctypes import wintypes

        native = ctypes.WinDLL("kernel32", use_last_error=True)
        native.GetShortPathNameW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPWSTR,
            wintypes.DWORD,
        ]
        native.GetShortPathNameW.restype = wintypes.DWORD
        size = native.GetShortPathNameW(str(path), None, 0)
        if not size:
            self.skipTest("GetShortPathNameW is unavailable for this temporary path")
        buffer = ctypes.create_unicode_buffer(size)
        written = native.GetShortPathNameW(str(path), buffer, size)
        self.assertGreater(written, 0)
        self.assertLess(written, size)
        alias = Path(buffer.value)
        if alias == path:
            self.skipTest("The temporary volume has no distinct Windows 8.3 alias")
        self.assertTrue(path.samefile(alias))
        return alias

    def test_real_ff14_projection_executes_readers_and_cleans_imports(self):
        before_path = list(sys.path)
        before_modules = {
            name: module
            for name, module in sys.modules.items()
            if name == "yomihime_game_link_sdk"
            or name.startswith(("yomihime_game_link_sdk.", "_ygl_release_build"))
        }
        original_readers = dashboard._bundle_readers
        invocations = []
        fail_after_read = False

        def checked_readers(namespace):
            parse, read = original_readers(namespace)

            def checked_read(root, manifest):
                sdk = sys.modules[namespace + ".yomihime_game_link_sdk.declarations"]
                self.assertIs(type(manifest), sdk.PackageManifest)
                self.assertIs(read.__globals__["PackageManifest"], sdk.PackageManifest)
                self.assertIn(namespace, sys.modules)
                resources = read(root, manifest)
                invocations.append(root)
                if fail_after_read:
                    raise ValueError(
                        "injected after actual manifest/resource validation"
                    )
                return resources

            return parse, checked_read

        with patch.object(dashboard, "_bundle_readers", side_effect=checked_readers):
            assets = dashboard.projected_page_assets(dashboard.ROOT)
            fail_after_read = True
            with self.assertRaisesRegex(ValueError, "injected after actual"):
                dashboard.projected_page_assets(dashboard.ROOT)
        self.assertEqual(len(invocations), 2)
        self.assertEqual(sys.path, before_path)
        after_modules = {
            name: module
            for name, module in sys.modules.items()
            if name == "yomihime_game_link_sdk"
            or name.startswith(("yomihime_game_link_sdk.", "_ygl_release_build"))
        }
        self.assertEqual(after_modules, before_modules)
        self.assertIn("pages/00-game-link/module-loader.js", assets)
        self.assertEqual(
            dashboard._ASSET_PATHS,
            {
                "module-assets/ff14/ff14/assets/ff14-meteor.png": "a/ff14/logo.png",
                "module-assets/ff14/ff14/assets/ff14-meteor.svg": "a/ff14/logo.svg",
                "module-assets/ff14/ff14/pages/dist/entry.js": "a/ff14/entry.js",
                "module-assets/ff14/ff14/pages/dist/styles.css": "a/ff14/view.css",
                "module-assets/ff14/ff14/pages/dist/presentation-ff14.js": "a/ff14/theme.js",
                "module-assets/ff14/ff14/pages/dist/presentation-ff14.css": "a/ff14/theme.css",
            },
        )
        for key, path in dashboard._ASSET_PATHS.items():
            relative = key.removeprefix("module-assets/ff14/ff14/")
            self.assertEqual(
                assets["pages/00-game-link/" + path],
                (dashboard.ROOT / "modules/ff14" / relative).read_bytes(),
            )
            self.assertNotIn("pages/00-game-link/" + key, assets)
        self.assertIn(
            b"./a/ff14/entry.js", assets["pages/00-game-link/module-loader.js"]
        )
        self.assertIn(b"./a/ff14/view.css", assets["pages/00-game-link/index.html"])

    def test_release_reuses_same_path_wheel_without_copy_or_write(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "metadata.yaml").write_text("name: sample\nversion: v0.1.2\n")
            out = root / "dist"
            out.mkdir()
            wheel = out / "yomihime_game_link_sdk-0.1.0a25.dev62-py3-none-any.whl"
            wheel.write_bytes(b"verified wheel fixture")
            before = wheel.stat()

            def build_zip(source, destination, repository, **kwargs):
                self.assertEqual(source, wheel)
                with ZipFile(destination, "w") as bundle:
                    bundle.writestr(
                        "release.json",
                        json.dumps(
                            {"plugin_id": {"name": "sample"}, "release": "0.1.2"}
                        ),
                    )

            with (
                patch.object(release, "validate_wheel", return_value={}) as validate,
                patch.object(release, "build_dashboard_zip", side_effect=build_zip),
                patch.object(release.shutil, "copyfile") as copy,
                patch.object(dashboard, "included_files", return_value=[]),
            ):
                archive, checksums = release.build_release(
                    output_dir=out, sdk_wheel=wheel, repository_root=root
                )
            validate.assert_called_with(wheel)
            copy.assert_not_called()
            self.assertEqual(wheel.read_bytes(), b"verified wheel fixture")
            self.assertEqual(wheel.stat().st_mtime_ns, before.st_mtime_ns)
            self.assertEqual(wheel.stat().st_ino, before.st_ino)
            expected = "".join(
                f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n"
                for path in (archive,)
            )
            self.assertEqual(checksums.read_text(), expected)

    def test_same_path_wheel_exception_rejects_hardlink_without_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "metadata.yaml").write_text("name: sample\nversion: v0.1.2\n")
            wheel = root / "yomihime_game_link_sdk-0.1.0a25.dev62-py3-none-any.whl"
            wheel.write_bytes(b"retained sentinel")
            os.link(wheel, root / "other-link")
            with self.assertRaisesRegex(ValueError, "hard link"):
                release.build_release(
                    output_dir=root, sdk_wheel=wheel, repository_root=root
                )
            self.assertEqual(wheel.read_bytes(), b"retained sentinel")
            self.assertFalse((root / "sample-v0.1.2.zip").exists())
            self.assertFalse((root / "SHA256SUMS").exists())

    def test_missing_frontend_projection_has_actionable_prerequisite(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in dashboard.ROOT_FILES:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"synthetic root input")
            with self.assertRaisesRegex(
                FileNotFoundError, "npm run build --prefix pages/frontend"
            ):
                dashboard.included_files(root)

    def test_failed_archive_capture_preserves_previous_artifact(self):
        with tempfile.TemporaryDirectory() as temporary:
            # Real included_files returns canonical paths, even when Windows
            # TEMP names the same directory through its 8.3 short alias.
            root = Path(temporary).resolve(strict=True)
            source = root / "runtime.py"
            source.write_bytes(b"source")
            artifact = root / "previous.zip"
            artifact.write_bytes(b"previous artifact")
            with (
                patch.object(dashboard, "validate_wheel", return_value={}),
                patch.object(dashboard, "included_files", return_value=[source]),
                patch.object(dashboard, "projected_page_assets", return_value={}),
                patch.object(
                    dashboard, "_read_snapshot", side_effect=OSError("capture failed")
                ),
                self.assertRaisesRegex(OSError, "capture failed"),
            ):
                dashboard.build(root / "sdk.whl", artifact, root)
            self.assertEqual(artifact.read_bytes(), b"previous artifact")

    def test_output_parent_junction_is_rejected_without_target_write(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            outside = root / "outside"
            outside.mkdir()
            linked = root / "linked"
            if os.name == "nt":
                result = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(linked), str(outside)],
                    capture_output=True,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            else:
                linked.symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "symlink, junction, or reparse"):
                dashboard.publish_artifacts({linked / "archive.zip": b"new"})
            self.assertEqual(list(outside.iterdir()), [])

    def test_dashboard_rejects_input_destination_before_truncation(self):
        with tempfile.TemporaryDirectory() as temporary:
            # Match the canonical paths returned by real included_files.
            root = Path(temporary).resolve(strict=True)
            source = root / "runtime.py"
            source.write_bytes(b"preserve source")
            with (
                patch.object(dashboard, "validate_wheel", return_value={}),
                patch.object(dashboard, "included_files", return_value=[source]),
                patch.object(dashboard, "projected_page_assets", return_value={}),
                self.assertRaisesRegex(ValueError, "input"),
            ):
                dashboard.build(root / "sdk.whl", source, root)
            self.assertEqual(source.read_bytes(), b"preserve source")

    def test_windows_short_name_output_cannot_overwrite_input(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve(strict=True)
            source = root / "protected SDK input.bin"
            source.write_bytes(b"preserve source")
            alias = self._windows_short_path(source)
            self.assertEqual(source.stat().st_nlink, 1)
            for destination, protected in ((alias, source), (source, alias)):
                with (
                    self.subTest(destination=destination, protected=protected),
                    self.assertRaisesRegex(ValueError, "input"),
                ):
                    dashboard.publish_artifacts(
                        {destination: b"replacement"}, (protected,)
                    )
            self.assertEqual(source.read_bytes(), b"preserve source")
            self.assertEqual(list(root.iterdir()), [source])

    def test_windows_short_parent_aliases_cannot_duplicate_missing_outputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve(strict=True)
            alias = self._windows_short_path(root)
            output = root / "missing parent" / "candidate.zip"
            alias_output = alias / "missing parent" / "candidate.zip"
            with self.assertRaisesRegex(ValueError, "distinct"):
                dashboard.publish_artifacts({output: b"first", alias_output: b"second"})
            self.assertFalse(output.parent.exists())
            self.assertEqual(list(root.iterdir()), [])

    def test_windows_short_names_cannot_duplicate_existing_outputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve(strict=True)
            output = root / "existing candidate artifact.zip"
            output.write_bytes(b"preserve previous artifact")
            alias = self._windows_short_path(output)
            self.assertEqual(output.stat().st_nlink, 1)
            with self.assertRaisesRegex(ValueError, "distinct"):
                dashboard.publish_artifacts({output: b"first", alias: b"second"})
            self.assertEqual(output.read_bytes(), b"preserve previous artifact")
            self.assertEqual(list(root.iterdir()), [output])

    def test_release_preflights_entire_output_batch(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "metadata.yaml").write_text("name: sample\nversion: v0.1.2\n")
            wheel = root / "yomihime_game_link_sdk-0.1.0a25.dev62-py3-none-any.whl"
            wheel.write_bytes(b"wheel")
            out = root / "out"
            out.mkdir()
            zip_output = out / "sample-v0.1.2.zip"
            zip_output.write_bytes(b"previous zip")
            outside = root / "sentinel"
            outside.write_bytes(b"preserve outside")
            os.link(outside, out / "SHA256SUMS")
            with (
                patch.object(release, "validate_wheel", return_value={}),
                patch.object(release, "build_dashboard_zip") as builder,
                self.assertRaisesRegex(ValueError, "hard link"),
            ):
                release.build_release(
                    output_dir=out, sdk_wheel=wheel, repository_root=root
                )
            builder.assert_not_called()
            self.assertEqual(zip_output.read_bytes(), b"previous zip")
            self.assertEqual(outside.read_bytes(), b"preserve outside")

    def test_checksums_reject_artifact_overlap(self):
        with tempfile.TemporaryDirectory() as temporary:
            artifact = Path(temporary) / "artifact"
            artifact.write_bytes(b"preserve artifact")
            with self.assertRaisesRegex(ValueError, "input"):
                release.write_checksums((artifact,), artifact)
            self.assertEqual(artifact.read_bytes(), b"preserve artifact")

    def test_dotted_checkout_imports_without_path_or_module_pollution(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "checkout.with.dot"
            (root / "scripts").mkdir(parents=True)
            # Copy the build-time path mapping alongside the validator.
            mapping = Path("pages/frontend/src/asset-paths.json")
            (root / mapping).parent.mkdir(parents=True)
            shutil.copyfile(dashboard.ROOT / mapping, root / mapping)
            # Copy only trusted validators/runtime declarations, not generated assets.
            source = dashboard.ROOT
            for directory in (
                "adapters",
                "core",
                "extensions",
                "services",
                "infrastructure",
                "sql",
                "utils",
                "presentation",
                "yomihime_game_link_sdk",
            ):
                shutil.copytree(
                    source / directory,
                    root / directory,
                    ignore=shutil.ignore_patterns("__pycache__", "assets"),
                )
            (root / "modules").mkdir()
            shutil.copyfile(source / "__init__.py", root / "__init__.py")
            shutil.copyfile(
                source / "scripts/build_dashboard_zip.py",
                root / "scripts/build_dashboard_zip.py",
            )
            script = """import runpy, sys
tool=runpy.run_path(sys.argv[1])
before=list(sys.path)
modules=set(sys.modules)
from pathlib import Path
assets=tool['projected_page_assets'](Path(sys.argv[2]))
assert 'pages/00-game-link/module-loader.js' in assets
assert sys.path == before
assert not any(name.startswith('_ygl_release_build') for name in set(sys.modules)-modules)
assert not any(name == 'yomihime_game_link_sdk' or name.startswith('yomihime_game_link_sdk.') for name in set(sys.modules)-modules)
"""
            result = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-c",
                    script,
                    str(root / "scripts/build_dashboard_zip.py"),
                    str(source),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
