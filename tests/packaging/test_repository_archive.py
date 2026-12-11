"""The repository inventory must agree with every product byte in an ordinary ZIP."""

import json
import unittest
from io import BytesIO
from zipfile import ZipFile

from scripts.release_envelope import encode, metadata, release_manifest
from scripts.repository_archive import repository_files, verify_archive


def archive(files, prefix=""):
    buffer = BytesIO()
    with ZipFile(buffer, "w") as packed:
        for path, content in files.items():
            packed.writestr(prefix + path, content)
    buffer.seek(0)
    return buffer


class RepositoryArchiveTests(unittest.TestCase):
    def setUp(self):
        descriptor = {"role": "core", "package_id": "fixture"}
        self.ordinary = {
            "ygl-plugin.json": encode(descriptor),
            "metadata.yaml": b"name: test\nauthor: tester\nversion: 1.0.0\n",
            "main.py": b"# test\n",
            "BUILD.json": b"build receipt",
        }
        self.ordinary["release.json"] = encode(
            release_manifest(self.ordinary, metadata(self.ordinary), descriptor)
        )

    def test_repository_inventory_covers_all_product_bytes_without_receipt(self):
        expected = repository_files(archive(self.ordinary))
        self.assertNotIn("BUILD.json", expected)
        rows = json.loads(expected["release.json"])["files"]
        self.assertCountEqual(
            (row["path"] for row in rows), expected.keys() - {"release.json"}
        )
        verify_archive(expected, archive(expected, "plugin/"))

        for changed in (
            {**expected, "main.py": b"changed"},
            {**expected, "release.json": self.ordinary["release.json"]},
            {**expected, "extra": b""},
            {p: b for p, b in expected.items() if p != "main.py"},
        ):
            with self.assertRaisesRegex(ValueError, "differs"):
                verify_archive(expected, archive(changed, "plugin/"))

    def test_rejects_stale_input_manifest(self):
        self.ordinary["main.py"] += b"changed"
        with self.assertRaisesRegex(ValueError, "differs"):
            repository_files(archive(self.ordinary))
