"""Generate the repository install manifest or check a Git archive against a Core ZIP."""

from __future__ import annotations

import argparse
import json
import stat
import subprocess
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

if __package__:
    from .build_dashboard_zip import publish_artifacts
    from .release_envelope import encode, metadata, release_manifest, validate_files
else:
    from build_dashboard_zip import publish_artifacts
    from release_envelope import encode, metadata, release_manifest, validate_files

ROOT = Path(__file__).resolve().parents[1]


def zip_files(source, *, prefix=""):
    files = {}
    with ZipFile(source) as archive:
        entries = archive.infolist()
        if sum(entry.file_size for entry in entries) > 128 * 1024 * 1024:
            raise ValueError("expanded archive exceeds budget")
        for entry in entries:
            if not entry.filename.startswith(prefix):
                raise ValueError("unexpected archive root")
            if entry.is_dir():
                continue
            name = entry.filename[len(prefix) :]
            if (
                not name
                or name in files
                or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG)
                or entry.file_size > 8 * 1024 * 1024
            ):
                raise ValueError(f"invalid archive member: {name}")
            files[name] = archive.read(entry)
    return files


def repository_files(ordinary_zip):
    files = zip_files(ordinary_zip)
    raw = files.pop("release.json")
    descriptor = json.loads(files["ygl-plugin.json"])
    if descriptor["role"] != "core" or "BUILD.json" not in files:
        raise ValueError(
            "expected the ordinary Core release ZIP with its build receipt"
        )
    validate_files(files, "core")
    info = metadata(files)
    if raw != encode(release_manifest(files, info, descriptor)):
        raise ValueError("ordinary Core ZIP differs from its release manifest")
    del files["BUILD.json"]
    files["release.json"] = encode(release_manifest(files, info, descriptor))
    return files


def verify_archive(expected, source):
    files = zip_files(source, prefix="plugin/")
    differences = sorted(
        name
        for name in files.keys() | expected.keys()
        if files.get(name) != expected.get(name)
    )
    if differences:
        raise ValueError(
            "Git archive differs from the Core release: " + ", ".join(differences)
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ordinary_zip", type=Path)
    parser.add_argument("--write-manifest", action="store_true")
    args = parser.parse_args()
    files = repository_files(args.ordinary_zip)
    if args.write_manifest:
        publish_artifacts(
            {ROOT / "release.json": files["release.json"]}, [args.ordinary_zip]
        )
        print("Wrote repository release.json")
        return
    archived = subprocess.check_output(
        ["git", "archive", "--format=zip", "--prefix=plugin/", "HEAD"], cwd=ROOT
    )
    verify_archive(files, BytesIO(archived))
    print(
        f"Verified all {len(files)} repository archive files against the ordinary Core ZIP"
    )


if __name__ == "__main__":
    main()
