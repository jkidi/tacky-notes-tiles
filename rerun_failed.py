#!/usr/bin/env python3
"""Reruns a failed "Build and deploy POI tiles" (build-tiles.yml) build on
master once, so a one-off failure doesn't cost a week of tiles. Run by
.github/workflows/rerun-failed.yml after every build and once a day.

Looking only at the newest build on master:

- Still running, succeeded, or cancelled by hand (merge-and-deploy cancelled
  or never run, nothing failed in it): nothing.
- Failed on its first attempt, whatever the cause: rerun its failed jobs
  (and the deploy after them). A region part that hit its time limit counts
  as failed: its job ends "cancelled", but merge-and-deploy still runs and
  fails its "every region was built" check.
- Failed on its second attempt only because runners couldn't reach
  Geofabrik (every rerun gets new runners): one more rerun.
- Anything else: nothing more; it prints what failed. It never opens issues
  or sends anything.

Older builds are never rerun: a rerun replays its old commit and could
deploy over a newer build's tiles. Nor is a failure that ended more than
RERUN_WITHIN ago (the daily check shouldn't restart last week's build).

Usage (needs the GitHub CLI, signed in, or GH_TOKEN):
    python rerun_failed.py [--repo OWNER/NAME] [--dry-run]
    python rerun_failed.py --as-newest RUN_ID   # what it would have done
                                                # after RUN_ID (a dry run)
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

BUILD_WORKFLOW = "build-tiles.yml"
BRANCH = "master"
MERGE_JOB = "merge-and-deploy"
RERUN_WITHIN = timedelta(hours=48)
FAILED_RUN = {"failure", "timed_out", "startup_failure", "cancelled"}
STOPPED = ("failure", "cancelled", "timed_out")

# Steps where a failure means "this runner couldn't reach Geofabrik", not a
# problem with the build (build-region.yml; test_workflows.py checks they
# exist). A build that failed only at these on its second attempt gets a
# third.
NETWORK_STEPS = [
    "Check that Geofabrik is reachable from this runner",
    "List this region's extracts",
]


@dataclass
class Action:
    kind: str  # rerun | none
    reason: str
    failures: list[str] = field(default_factory=list)


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def failed_steps(jobs: list[dict]) -> list[tuple[str, str]]:
    """(job, first step that stopped) for every job that failed or was
    cancelled."""
    result = []
    for job in jobs:
        if job.get("conclusion") not in STOPPED:
            continue
        step = next((s["name"] for s in job.get("steps") or []
                     if s.get("conclusion") in STOPPED), "(no step)")
        result.append((job["name"], step))
    return result


def cancelled_by_hand(run: dict, jobs: list[dict]) -> bool:
    if run.get("conclusion") != "cancelled":
        return False
    merge = next((j for j in jobs if j["name"] == MERGE_JOB), None)
    return merge is None or merge.get("conclusion") != "failure"


def only_network_failures(jobs: list[dict]) -> bool:
    """True when every failed job stopped at a network step. (merge-and-deploy
    is skipped after a failed region, so it isn't among them then.)"""
    failed = failed_steps(jobs)
    return bool(failed) and all(step in NETWORK_STEPS for _, step in failed)


def decide(newest: dict | None, jobs: list[dict], now: datetime) -> Action:
    """newest: the newest build run on master. jobs: its jobs (latest
    attempt of each)."""
    if newest is None:
        return Action("none", "No builds yet.")
    name = f"Run #{newest['run_number']}"
    if newest.get("status") != "completed":
        return Action("none", f"{name} is still {newest.get('status')}.")
    conclusion = newest.get("conclusion")
    if conclusion not in FAILED_RUN:
        return Action("none", f"{name} ended {conclusion}.")
    if cancelled_by_hand(newest, jobs):
        return Action("none", f"{name} was cancelled by hand; leaving it.")

    failures = [f"{job}: {step}" for job, step in failed_steps(jobs)]
    attempt = newest.get("run_attempt", 1)
    if now - parse_time(newest["updated_at"]) > RERUN_WITHIN:
        return Action("none", f"{name} failed too long ago to rerun.", failures)
    if attempt == 1 or (attempt == 2 and only_network_failures(jobs)):
        return Action("rerun", f"{name} failed on attempt {attempt}; rerunning its failed jobs.", failures)
    return Action("none", f"{name} failed on attempt {attempt}; not rerunning again.", failures)


class GitHub:
    def __init__(self, repo: str, dry_run: bool):
        self.repo = repo
        self.dry_run = dry_run

    def api(self, path: str, method: str = "GET"):
        if method != "GET" and self.dry_run:
            print(f"[dry run] {method} {path}")
            return {}
        out = subprocess.run(["gh", "api", "--method", method, path],
                             capture_output=True, text=True)
        if out.returncode != 0:
            raise RuntimeError(f"gh api {method} {path} failed: "
                               f"{out.stderr.strip() or out.stdout.strip()}")
        return json.loads(out.stdout) if out.stdout.strip() else {}

    def newest_build(self) -> dict | None:
        data = self.api(f"repos/{self.repo}/actions/workflows/{BUILD_WORKFLOW}/runs"
                        f"?branch={BRANCH}&per_page=20")
        runs = [r for r in data.get("workflow_runs", []) if r.get("event") != "pull_request"]
        return runs[0] if runs else None

    def run(self, run_id: int) -> dict:
        return self.api(f"repos/{self.repo}/actions/runs/{run_id}")

    def jobs(self, run_id: int) -> list[dict]:
        jobs, page = [], 1
        while True:
            data = self.api(f"repos/{self.repo}/actions/runs/{run_id}/jobs"
                            f"?filter=latest&per_page=100&page={page}")
            batch = data.get("jobs", [])
            jobs += batch
            if len(batch) < 100:
                return jobs
            page += 1

    def rerun_failed(self, run_id: int):
        try:
            self.api(f"repos/{self.repo}/actions/runs/{run_id}/rerun-failed-jobs", "POST")
        except RuntimeError as err:
            # The other trigger may have started the rerun a moment ago.
            print(f"Rerun request refused: {err}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--as-newest", type=int,
                        help="pretend this run is the newest build (implies --dry-run)")
    args = parser.parse_args(argv)
    if not args.repo:
        parser.error("--repo or GITHUB_REPOSITORY is required")
    gh = GitHub(args.repo, args.dry_run or args.as_newest is not None)

    if args.as_newest is not None:
        newest = gh.run(args.as_newest)
        now = parse_time(newest["updated_at"]) + timedelta(minutes=1)
    else:
        newest = gh.newest_build()
        now = datetime.now(timezone.utc)
    needs_jobs = newest and newest.get("status") == "completed" \
        and newest.get("conclusion") in FAILED_RUN
    jobs = gh.jobs(newest["id"]) if needs_jobs else []

    action = decide(newest, jobs, now)
    print(action.reason)
    for failure in action.failures:
        print(f"  {failure}")
    if action.kind == "rerun":
        gh.rerun_failed(newest["id"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
