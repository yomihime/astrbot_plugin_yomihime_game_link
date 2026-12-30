"""Keep required APIs separate from versions pinned for reproducible tests."""

import unittest
from pathlib import Path

from packaging.requirements import Requirement
from packaging.version import Version

ROOT = Path(__file__).resolve().parents[2]


def _requirements(filename):
    content = (ROOT / filename).read_text(encoding="utf-8")
    return [
        Requirement(line)
        for line in content.splitlines()
        if line.strip() and not line.startswith("#")
    ]


class RuntimeDependencyTests(unittest.TestCase):
    def test_bootstrap_only_recovers_declared_runtime_packages(self):
        from ygl_test_subject.bootstrap.dependencies import RUNTIME_REQUIREMENTS

        self.assertCountEqual(
            list(RUNTIME_REQUIREMENTS.values()),
            [str(req) for req in _requirements("requirements.txt")],
        )

    def test_runtime_requirements_track_required_apis(self):
        expected = {
            "aiohttp": ">=3.12",
            "yarl": "",
            "cryptography": ">=2.6",
            "icalendar": ">=7",
            "python-dateutil": ">=2.7",
            "tzdata": "",
            "Pillow": ">=9.1",
            "resvg_py": ">=0.1.6",
            "qrcode": "",
        }
        requirements = _requirements("requirements.txt")
        self.assertCountEqual([req.name for req in requirements], expected.keys())
        for req in requirements:
            with self.subTest(package=req.name):
                self.assertEqual(req, Requirement(req.name + expected[req.name]))

    def test_verified_environment_satisfies_the_install_requirements(self):
        runtime = {req.name: req for req in _requirements("requirements.txt")}
        verified = _requirements("requirements-verified.txt")
        self.assertCountEqual([req.name for req in verified], runtime.keys())
        for req in verified:
            with self.subTest(package=req.name):
                (pin,) = req.specifier
                self.assertEqual(pin.operator, "==")
                self.assertIn(Version(pin.version), runtime[req.name].specifier)

    def test_optional_news_controller_is_shipped_but_not_a_base_dependency(self):
        from scripts.build_dashboard_zip import ROOT_FILES

        self.assertIn("requirements-news-screenshot.txt", ROOT_FILES)
        optional = _requirements("requirements-news-screenshot.txt")
        self.assertEqual(len(optional), 1)
        self.assertEqual(optional[0].name, "playwright")
        self.assertEqual(optional[0], Requirement("playwright>=1.48"))
        self.assertNotIn("playwright", (ROOT / "requirements.txt").read_text().lower())

    def test_player_ticket_verifier_dependency_belongs_to_its_host_composition(self):
        from scripts.build_dashboard_zip import ROOT_FILES

        name = "requirements-player-issuer.txt"
        self.assertIn(name, ROOT_FILES)
        deps = [
            Requirement(line)
            for line in (ROOT / name).read_text().splitlines()
            if line.strip() and not line.startswith("#")
        ]
        self.assertEqual([item.name for item in deps], ["PyJWT"])
        self.assertIn(Version("2.10.1"), deps[0].specifier)
        self.assertNotIn("pyjwt", (ROOT / "requirements.txt").read_text().lower())
