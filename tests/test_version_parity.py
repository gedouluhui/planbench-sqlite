"""The package must report the version its distribution declares.

A release bump that touches only pyproject.toml ships a wheel whose __version__ disagrees
with its own metadata. This test fails at the bump instead of in a user's report.
"""

import tomllib
import unittest
from pathlib import Path

import planbench_sqlite

ROOT = Path(__file__).resolve().parents[1]


class VersionParityTests(unittest.TestCase):
    def test_package_version_matches_pyproject(self):
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        self.assertEqual(
            planbench_sqlite.__version__, project["version"],
            "bump the __version__ literal together with pyproject.toml",
        )


if __name__ == "__main__":
    unittest.main()
