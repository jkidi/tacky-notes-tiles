"""Checks the hand-written parts of the GitHub Actions workflows agree with
each other and with regions.txt: every region, and every part of a region
split into parts, has a complete chain of attempts in build-tiles.yml,
merge-and-deploy waits for all of them, and rerun_failed.py still
recognises the step and job names it matches on.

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


def regions() -> list[tuple[str, int]]:
    """(region, parts) for each line of regions.txt."""
    lines = (ROOT / "regions.txt").read_text(encoding="utf-8").splitlines()
    result = []
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        fields = line.split()
        result.append((fields[0], int(fields[1]) if len(fields) > 1 else 1))
    return result


def units() -> list[tuple[str, str, int, int]]:
    """(job name prefix, region, part, parts) for every region, or every part
    of a region split into parts."""
    return [
        (region if parts == 1 else f"{region}-part{part}", region, part, parts)
        for region, parts in regions()
        for part in range(1, parts + 1)
    ]


@unittest.skipIf(yaml is None, "PyYAML not installed")
class BuildTilesTest(unittest.TestCase):
    def setUp(self):
        self.jobs = load("build-tiles.yml")["jobs"]

    def test_every_region_has_a_complete_chain_of_attempts(self):
        attempt_jobs = {name for name in self.jobs if name != "merge-and-deploy"}
        expected = {f"{prefix}-{k}" for prefix, *_ in units() for k in range(1, ATTEMPTS + 1)}
        self.assertEqual(attempt_jobs, expected)

        for prefix, region, part, parts in units():
            for k in range(1, ATTEMPTS + 1):
                with self.subTest(job=prefix, attempt=k):
                    job = self.jobs[f"{prefix}-{k}"]
                    self.assertEqual(job["uses"], "./.github/workflows/build-region.yml")
                    self.assertEqual(job["with"]["region"], region)
                    self.assertEqual(job["with"].get("part", 1), part)
                    self.assertEqual(job["with"].get("parts", 1), parts)
                    self.assertEqual(job["with"].get("last_attempt", False), k == ATTEMPTS)
                    if k == 1:
                        self.assertNotIn("needs", job)
                        self.assertNotIn("if", job)
                    else:
                        previous = f"{prefix}-{k - 1}"
                        self.assertEqual(job.get("needs"), previous)
                        self.assertEqual(job.get("if"), f"needs.{previous}.outputs.reached == 'false'")

    def test_no_job_is_defined_twice(self):
        # PyYAML keeps the last of two same-named keys without complaint, so
        # count the job definitions in the text itself.
        text = (WORKFLOWS / "build-tiles.yml").read_text(encoding="utf-8")
        jobs_text = text[text.index("\njobs:\n") :]
        names = re.findall(r"^  ([A-Za-z0-9_-]+):\s*$", jobs_text, flags=re.MULTILINE)
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(len(names), len(self.jobs))

    def test_merge_waits_for_every_attempt(self):
        merge = self.jobs["merge-and-deploy"]
        expected = [f"{prefix}-{k}" for prefix, *_ in units() for k in range(1, ATTEMPTS + 1)]
        self.assertEqual(sorted(merge["needs"]), sorted(expected))
        # Skipped attempts are the normal case, so it can't use the default
        # "all needs succeeded" condition.
        self.assertIn("!cancelled()", merge["if"])
        self.assertIn("'failure'", merge["if"])

    def test_big_regions_are_split_into_parts(self):
        # Europe and North America ran out of time as single jobs on
        # 2026-11-30 and 2026-12-07.
        parts = dict(regions())
        self.assertGreater(parts["europe"], 1)
        self.assertGreater(parts["north-america"], 1)

    def test_not_scheduled_for_early_monday(self):
        # Every Monday 03:17 UTC run from 2026-11-02 on ran out of time.
        crons = [entry["cron"] for entry in load("build-tiles.yml")[True]["schedule"]]
        self.assertTrue(crons)
        for cron in crons:
            minute, hour, _day, _month, weekday = cron.split()
            self.assertFalse(weekday == "1" and int(hour) < 12, cron)

    def test_push_rebuilds_on_every_pipeline_file(self):
        paths = set(load("build-tiles.yml")[True]["push"]["paths"])
        for path in (
            ".github/workflows/build-tiles.yml",
            ".github/workflows/build-region.yml",
            "build_poi_tiles.py",
            "check_geofabrik.sh",
            "download_extract.sh",
            "list_extracts.py",
            "merge_tiles.py",
            "regions.txt",
            "requirements.txt",
        ):
            self.assertIn(path, paths)


@unittest.skipIf(yaml is None, "PyYAML not installed")
class BuildRegionTest(unittest.TestCase):
    def test_artifact_names_match_what_the_deploy_check_looks_for(self):
        steps = load("build-region.yml")["jobs"]["build"]["steps"]
        names = [step["with"]["name"] for step in steps if step.get("uses", "").startswith("actions/upload-artifact")]
        suffix = "${{ inputs.region }}-${{ inputs.part }}-of-${{ inputs.parts }}"
        self.assertEqual(sorted(names), [f"extracts-{suffix}", f"tiles-{suffix}"])
        check = next(
            step["run"]
            for step in load("build-tiles.yml")["jobs"]["merge-and-deploy"]["steps"]
            if step.get("name") == "Check that every region in regions.txt was built"
        )
        self.assertIn('name="$region-$k-of-$parts"', check)
        self.assertIn('region-tiles/tiles-$name', check)
        self.assertIn('region-extracts/extracts-$name/all-extracts.txt', check)


@unittest.skipIf(yaml is None, "PyYAML not installed")
class RerunFailedTest(unittest.TestCase):
    def test_network_step_names_exist_in_build_region(self):
        from rerun_failed import NETWORK_STEPS

        steps = {step.get("name") for step in load("build-region.yml")["jobs"]["build"]["steps"]}
        self.assertTrue(NETWORK_STEPS)
        for name in NETWORK_STEPS:
            self.assertIn(name, steps)

    def test_names_it_relies_on_match_build_tiles(self):
        from rerun_failed import BUILD_WORKFLOW, MERGE_JOB

        build = load(BUILD_WORKFLOW)
        self.assertIn(MERGE_JOB, build["jobs"])
        rerun = load("rerun-failed.yml")
        # PyYAML reads the "on" key as True.
        triggers = rerun.get("on", rerun.get(True))
        self.assertEqual(triggers["workflow_run"]["workflows"], [build["name"]])

    def test_changing_the_rerun_does_not_rebuild(self):
        build = load("build-tiles.yml")
        paths = build.get("on", build.get(True))["push"]["paths"]
        self.assertNotIn("rerun_failed.py", paths)
        self.assertNotIn(".github/workflows/rerun-failed.yml", paths)


if __name__ == "__main__":
    unittest.main()
