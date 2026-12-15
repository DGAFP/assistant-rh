#!/usr/bin/env python3
"""Fail closed until required push workflows succeed on this exact delivery revision."""

import argparse
import os
import re
import sys
import time

from release import REPOSITORY, api

REQUIRED = ["ci-tests.yml", "codeql.yml"]
BRANCH = "main"


def evaluate(runs, sha, release_tag=None, *, required=REQUIRED):
    pending = []
    for path in required:
        matches = [
            r
            for r in runs
            if r.get("head_sha") == sha
            and r.get("event") == "push"
            and r.get("head_branch") in {BRANCH, release_tag}
            and r.get("path") == ".github/workflows/" + path
        ]
        if not matches:
            pending.append(path)
            continue
        latest = max(matches, key=lambda r: (r["id"], r.get("run_attempt", 1)))
        if latest["status"] != "completed":
            pending.append(path)
        elif latest.get("conclusion") != "success":
            raise RuntimeError(path + " did not succeed on the requested SHA")
    return pending


def main(*, candidate=False):
    if os.environ["GITHUB_REPOSITORY"] != REPOSITORY or os.environ.get("GITHUB_REF") != "refs/heads/main":
        raise RuntimeError("Unexpected repository or delivery branch")
    sha = os.environ["SOURCE_SHA"]
    if not re.fullmatch(r"[a-f0-9]{40}", sha):
        raise RuntimeError("Invalid commit SHA")
    required = [*REQUIRED, "kapsule-staging.yml"] if candidate else REQUIRED
    tag = None if candidate else os.environ["RELEASE_TAG"]
    deadline = time.monotonic() + (1200 if candidate else 3600)
    while True:
        payload = api(f"actions/runs?head_sha={sha}&per_page=100")
        if payload is None:
            raise RuntimeError("GitHub checks could not be read; refusing publication")
        if payload["total_count"] > 100:
            raise RuntimeError("Too many workflow runs to validate unambiguously")
        pending = evaluate(payload["workflow_runs"], sha, tag, required=required)
        if not pending:
            sys.stdout.write(f"Required push workflows succeeded on exact delivery SHA: {sha}\n")
            return
        if time.monotonic() >= deadline:
            raise RuntimeError("Required checks still missing or incomplete")
        sys.stdout.write("Waiting for: " + ", ".join(pending) + "\n")
        sys.stdout.flush()
        time.sleep(20)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", action="store_true", help="Require validation on main before preparing the staging image")
    main(candidate=parser.parse_args().candidate)
