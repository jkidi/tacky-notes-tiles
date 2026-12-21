"""Tests for rerun_failed.py's decisions, with job lists shaped like real
runs of build-tiles.yml (#17: time limit, #19: cancelled by hand, #20:
dropped downloads)."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

import rerun_failed as rf

NOW = datetime(2026, 12, 17, 15, 0, tzinfo=timezone.utc)
DOWNLOAD = "Download, pre-filter, and build this region's tiles"
REACH = "Check that Geofabrik is reachable from this runner"
CHECK = "Check that every region in regions.txt was built"


def ago(**kw) -> str:
    return (NOW - timedelta(**kw)).isoformat().replace("+00:00", "Z")


def run(conclusion, *, attempt=1, status="completed", finished=None):
    return {"id": 1022, "run_number": 22, "status": status, "conclusion": conclusion,
            "run_attempt": attempt, "updated_at": finished or ago(hours=1)}


def job(name, conclusion, step=None):
    steps = [{"name": "Set up job", "conclusion": "success"}]
    if step:
        steps.append({"name": step, "conclusion": conclusion})
    return {"name": name, "conclusion": conclusion, "steps": steps}


TIME_LIMIT = [  # run #17
    job("europe (try 1) / Build europe", "cancelled", DOWNLOAD),
    job("north-america (try 1) / Build north-america", "success"),
    job("merge-and-deploy", "failure", CHECK),
]
BY_HAND = [  # run #19
    job("europe part 4/5 (try 1) / Build europe 4/5", "failure", "List this region's extracts"),
    job("europe part 1/5 (try 1) / Build europe 1/5", "cancelled", DOWNLOAD),
    job("merge-and-deploy", "cancelled"),
]
DROPPED = [  # run #20
    job("europe part 2/5 (try 1) / Build europe 2/5", "failure", DOWNLOAD),
    job("north-america part 4/5 (try 1) / Build north-america 4/5", "failure", DOWNLOAD),
    job("merge-and-deploy", "skipped"),
]
BLOCKED = [  # all five tries of one region couldn't reach Geofabrik
    job("south-america (try 5) / Build south-america 1/1", "failure", REACH),
    job("merge-and-deploy", "skipped"),
]


class DecideTest(unittest.TestCase):
    def kind(self, newest, jobs=()):
        return rf.decide(newest, list(jobs), NOW).kind

    def test_nothing_to_do(self):
        self.assertEqual(self.kind(None), "none")
        self.assertEqual(self.kind(run(None, status="in_progress")), "none")
        self.assertEqual(self.kind(run("success")), "none")

    def test_first_failure_is_rerun(self):
        action = rf.decide(run("failure"), DROPPED, NOW)
        self.assertEqual(action.kind, "rerun")
        self.assertEqual(len(action.failures), 2)

    def test_time_limit_counts_as_failure(self):
        self.assertEqual(self.kind(run("cancelled"), TIME_LIMIT), "rerun")

    def test_cancelled_by_hand_is_left_alone(self):
        self.assertEqual(self.kind(run("cancelled"), BY_HAND), "none")

    def test_second_failure_is_not_rerun(self):
        self.assertEqual(self.kind(run("failure", attempt=2), DROPPED), "none")

    def test_network_failure_gets_one_more(self):
        self.assertEqual(self.kind(run("failure", attempt=2), BLOCKED), "rerun")
        self.assertEqual(self.kind(run("failure", attempt=3), BLOCKED), "none")

    def test_old_failure_is_left_alone(self):
        self.assertEqual(self.kind(run("failure", finished=ago(days=3)), DROPPED), "none")

    def test_startup_failure_is_rerun(self):
        self.assertEqual(self.kind(run("startup_failure")), "rerun")


class FakeGitHub(rf.GitHub):
    def __init__(self, refuse=False):
        super().__init__("o/r", dry_run=False)
        self.refuse = refuse
        self.calls = []

    def api(self, path, method="GET"):
        self.calls.append((method, path))
        if self.refuse:
            raise RuntimeError("already running")
        return {}


class RerunTest(unittest.TestCase):
    def test_reruns_failed_jobs(self):
        gh = FakeGitHub()
        gh.rerun_failed(5)
        self.assertEqual(gh.calls, [("POST", "repos/o/r/actions/runs/5/rerun-failed-jobs")])

    def test_refused_rerun_does_not_crash(self):
        FakeGitHub(refuse=True).rerun_failed(5)


if __name__ == "__main__":
    unittest.main()
