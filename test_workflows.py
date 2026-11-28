"""Checks the hand-written parts of the GitHub Actions workflows agree with
each other and with regions.txt: every region has a complete chain of
attempts in build-tiles.yml, merge-and-deploy waits for all of them, and
rerun-failed.yml still recognises the step names it matches on.

Needs PyYAML (not a pipeline dependency); skipped without it."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

ROOT = Path(__file__).resolve().parent
WORKFLOWS = ROOT / ".github" / "workflows"
ATTEMPTS = 5


def load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def regions() -> list[str]:
    lines = (ROOT / "regions.txt").read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]


@unittest.skipIf(yaml is None, "PyYAML not installed")
class BuildTilesTest(unittest.TestCase):
    def setUp(self):
        self.jobs = load("build-tiles.yml")["jobs"]

    def test_every_region_has_a_complete_chain_of_attempts(self):
        attempt_jobs = {name for name in self.jobs if name != "merge-and-deploy"}
        expected = {f"{region}-{k}" for region in regions() for k in range(1, ATTEMPTS + 1)}
        self.assertEqual(attempt_jobs, expected)

        for region in regions():
            for k in range(1, ATTEMPTS + 1):
                with self.subTest(region=region, attempt=k):
                    job = self.jobs[f"{region}-{k}"]
                    self.assertEqual(job["uses"], "./.github/workflows/build-region.yml")
                    self.assertEqual(job["with"]["region"], region)
                    self.assertEqual(job["with"].get("last_attempt", False), k == ATTEMPTS)
                    if k == 1:
                        self.assertNotIn("needs", job)
                        self.assertNotIn("if", job)
                    else:
                        previous = f"{region}-{k - 1}"
                        self.assertEqual(job.get("needs"), previous)
                        self.assertEqual(job.get("if"), f"needs.{previous}.outputs.reached == 'false'")

    def test_merge_waits_for_every_attempt(self):
        merge = self.jobs["merge-and-deploy"]
        expected = [f"{region}-{k}" for region in regions() for k in range(1, ATTEMPTS + 1)]
        self.assertEqual(sorted(merge["needs"]), sorted(expected))
        # Skipped attempts are the normal case, so it can't use the default
        # "all needs succeeded" condition.
        self.assertIn("!cancelled()", merge["if"])
        self.assertIn("'failure'", merge["if"])

    def test_push_rebuilds_on_every_pipeline_file(self):
        paths = set(load("build-tiles.yml")[True]["push"]["paths"])
        for path in (
            ".github/workflows/build-tiles.yml",
            ".github/workflows/build-region.yml",
            "build_poi_tiles.py",
            "check_geofabrik.sh",
            "list_extracts.py",
            "merge_tiles.py",
            "regions.txt",
            "requirements.txt",
        ):
            self.assertIn(path, paths)


@unittest.skipIf(yaml is None, "PyYAML not installed")
class RerunFailedTest(unittest.TestCase):
    def test_retryable_step_names_exist_in_build_region(self):
        rerun_script = load("rerun-failed.yml")["jobs"]["rerun"]["steps"][0]["run"]
        # The list is a JSON array inside a shell string; undo the shell's
        # '"'"' quoting of the apostrophe before reading the names.
        match = re.search(r"retryable='(\[.*?\])'\n", rerun_script.replace("'\"'\"'", "'"))
        self.assertIsNotNone(match)
        retryable = re.findall(r'"([^"]+)"', match.group(1))
        steps = {step.get("name") for step in load("build-region.yml")["jobs"]["build"]["steps"]}
        self.assertTrue(retryable)
        for name in retryable:
            self.assertIn(name, steps)


if __name__ == "__main__":
    unittest.main()
