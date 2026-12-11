"""Rebuild generated projections and reject nondeterministic output bytes."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GENERATED = ("pages/00-game-link", ".build/frontend")


def snapshot(root=ROOT):
    files = []
    directories = list(GENERATED)
    for path in sorted((ROOT / "modules").glob("*/yomihime.manifest.json")):
        manifest = json.loads(path.read_text(encoding="utf-8"))
        module_root = root / path.parent.relative_to(ROOT)
        files.extend((module_root / path.name, module_root / "pages/resources.json"))
        if any(
            page["entry"].startswith("pages/dist/")
            for module in manifest["modules"]
            for page in module.get("pages", ())
        ):
            directories.append(
                (path.parent / "pages/dist").relative_to(ROOT).as_posix()
            )
    for name in directories:
        directory = root / name
        if not directory.is_dir():
            raise ValueError("frontend must be built before verification")
        files.extend(p for p in directory.rglob("*") if p.is_file())
    return {p.relative_to(root).as_posix(): _digest(p) for p in files}


def _digest(path):
    if not path.is_file():
        raise ValueError(
            "Missing frontend projection " + path.as_posix() + "; "
            "run npm run build --prefix pages/frontend before verification"
        )
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    before = snapshot()
    with tempfile.TemporaryDirectory(prefix="ygl-frontend-verify-") as temporary:
        subprocess.run(
            ["node", "pages/frontend/build.mjs", "--out-root=" + temporary],
            cwd=ROOT,
            check=True,
        )
        after = snapshot(Path(temporary))
    if before != after:
        raise ValueError("frontend rebuild changed generated projections")
    print(f"Verified {len(after)} reproducible frontend files")


if __name__ == "__main__":
    main()
