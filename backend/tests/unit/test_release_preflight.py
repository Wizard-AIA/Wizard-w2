"""scripts/release_preflight.py: what must hold before a tag is pushed.

Both sync workflows had been switched off for inactivity, which no check noticed.
Every command is answered by a fake here: nothing is spawned and nothing dials out.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[3]


def _load():
    spec = importlib.util.spec_from_file_location("release_preflight", ROOT / "scripts" / "release_preflight.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


preflight = _load()
RELEASE = SimpleNamespace(
    read_version=lambda: "9.9.9",
    collect_problems=lambda tag, changelog: [],
    load_manifest=lambda: {"tap": "org/tap"},
)


def fake(*, dirty: str = "", remote: str = "abc", runs: list | None = None, state: str = "active"):
    runs = [{"name": "CI", "status": "completed", "conclusion": "success"}] if runs is None else runs

    def run(command: list[str]) -> str:
        if command[:2] == ["git", "status"]:
            return dirty
        if command[:2] == ["git", "rev-parse"]:
            return remote if command[2] == "origin/master" else "abc"
        if command[:2] == ["git", "fetch"]:
            return ""
        if command[:3] == ["gh", "api", "--paginate"]:
            return "".join(json.dumps(entry) + "\n" for entry in runs)
        names = ["Sync formula", "Sync release"]
        return json.dumps([{"name": name, "state": state} for name in names])

    return run


def test_a_ready_repository_has_no_problems() -> None:
    assert preflight.collect(fake(), RELEASE) == []


def test_a_sync_workflow_that_was_switched_off_stops_the_release() -> None:
    problems = preflight.collect(fake(state="disabled_inactivity"), RELEASE)

    assert len(problems) == 2
    assert "org/tap" in problems[0] and "disabled_inactivity" in problems[0]
    assert preflight.WEBSITE in problems[1]


@pytest.mark.parametrize(
    ("options", "says"),
    [
        ({"dirty": "?? new.py"}, "uncommitted or untracked"),
        ({"remote": "def"}, "HEAD is not origin/master"),
        ({"runs": []}, "no CI run exists"),
        ({"runs": [{"name": "CI", "status": "completed", "conclusion": "skipped"}]}, "no CI run for abc succeeded"),
        ({"runs": [{"name": "CI", "status": "in_progress", "conclusion": ""}]}, "has not finished"),
        ({"runs": [{"name": "CI", "status": "completed", "conclusion": "failure"}]}, "ended failure"),
        ({"runs": [{"name": "CI", "status": "completed", "conclusion": "cancelled"}]}, "ended cancelled"),
    ],
)
def test_each_unready_state_is_named(options: dict, says: str) -> None:
    assert any(says in problem for problem in preflight.collect(fake(**options), RELEASE))


def test_version_and_changelog_drift_comes_from_the_release_tool() -> None:
    drifted = SimpleNamespace(**{**vars(RELEASE), "collect_problems": lambda tag, changelog: [f"no section for {tag}"]})

    assert preflight.collect(fake(), drifted) == ["no section for v9.9.9"]


def test_a_failed_run_past_the_first_hundred_is_still_seen() -> None:
    passed = {"name": "CI", "status": "completed", "conclusion": "success"}
    runs = [passed] * 250 + [{"name": "Late", "status": "completed", "conclusion": "failure"}]

    assert preflight.collect(fake(runs=runs), RELEASE) == ["CI 'Late' ended failure"]


@pytest.mark.parametrize("error", [ValueError("VERSION is not a version"), FileNotFoundError("gh")])
def test_anything_that_stops_the_checks_is_reported_and_fails(monkeypatch, capsys, error: Exception) -> None:
    def broken(run):
        raise error

    monkeypatch.setattr(preflight, "collect", broken)

    assert preflight.main() == 1
    assert f"could not run: {error}" in capsys.readouterr().err
