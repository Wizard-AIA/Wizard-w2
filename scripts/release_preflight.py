#!/usr/bin/env python3
"""What must be true before a release tag is pushed. Exit 1 lists what is not.

Why this exists: GitHub switched off both sync workflows after 60 quiet days. The
next release would have published, and Homebrew and the website would have kept
serving the old version without any failure anywhere.

Reads only: git, `gh` (signed in) and scripts/release.py. It changes nothing.
It cannot see when an access token expires; it says so instead of passing it.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

Run = Callable[[list[str]], str]

#: Repository and the workflow in it that pulls each new release. The tap's name
#: comes from packaging/release.json; the website is not packaging, so it is here.
WEBSITE = "Wizard-AIA/website"
PASSING = frozenset({"success", "skipped", "neutral"})
TOKENS = (
    "Check by hand that PACKAGING_PUSH_TOKEN (this repository) and SYNC_PUSH_TOKEN "
    "(tap and website) have not expired: GitHub does not report it here."
)


def _release_tool():
    spec = importlib.util.spec_from_file_location("release_tool", ROOT / "scripts" / "release.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _run(command: list[str]) -> str:
    return subprocess.run(command, cwd=ROOT, check=True, capture_output=True, text=True).stdout


def sync_problems(run: Run, tap: str) -> list[str]:
    problems = []
    for repo, name in ((tap, "Sync formula"), (WEBSITE, "Sync release")):
        listed = json.loads(run(["gh", "workflow", "list", "-R", repo, "--all", "--json", "name,state"]))
        state = next((workflow["state"] for workflow in listed if workflow["name"] == name), "missing")
        if state != "active":
            problems.append(f"{repo}: workflow '{name}' is {state} (gh workflow enable, then run it once)")
    return problems


def tree_problems(run: Run) -> list[str]:
    problems = []
    if run(["git", "status", "--porcelain"]).strip():
        problems.append("the working tree has uncommitted or untracked files")
    run(["git", "fetch", "--quiet", "origin"])
    if run(["git", "rev-parse", "HEAD"]).strip() != run(["git", "rev-parse", "origin/master"]).strip():
        problems.append("HEAD is not origin/master: push or pull first")
    return problems


def ci_problems(run: Run) -> list[str]:
    head = run(["git", "rev-parse", "HEAD"]).strip()
    # Every page: a `--limit` would pass a commit whose failed run fell past it.
    listed = run(
        [
            "gh",
            "api",
            "--paginate",
            f"repos/{{owner}}/{{repo}}/actions/runs?head_sha={head}&per_page=100",
            "--jq",
            ".workflow_runs[] | {name, status, conclusion}",
        ]
    )
    runs = [json.loads(line) for line in listed.splitlines() if line.strip()]
    if not runs:
        return [f"no CI run exists for {head[:7]}"]
    problems = []
    # Skipped runs are workflows that chose not to run; they cannot be all there is.
    if not any(entry["conclusion"] == "success" for entry in runs):
        problems.append(f"no CI run for {head[:7]} succeeded")
    for entry in runs:
        if entry["status"] != "completed":
            problems.append(f"CI '{entry['name']}' has not finished")
        elif entry["conclusion"] not in PASSING:
            problems.append(f"CI '{entry['name']}' ended {entry['conclusion']}")
    return problems


def collect(run: Run, release=None) -> list[str]:
    release = release or _release_tool()
    version = release.read_version()
    problems = list(release.collect_problems(tag=f"v{version}", changelog=True))
    for check in (tree_problems, ci_problems):
        problems += check(run)
    return problems + sync_problems(run, release.load_manifest()["tap"])


def main() -> int:
    try:
        problems = collect(_run)
    except subprocess.CalledProcessError as exc:
        print(f"release preflight could not run `{' '.join(exc.cmd)}`: {exc.stderr.strip()}", file=sys.stderr)
        return 1
    except Exception as exc:  # a bad VERSION or a missing `gh` is reported, not a traceback
        print(f"release preflight could not run: {exc}", file=sys.stderr)
        return 1
    for problem in problems:
        print(f"  - {problem}", file=sys.stderr)
    print(TOKENS)
    print("release preflight FAILED" if problems else "release preflight OK")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
