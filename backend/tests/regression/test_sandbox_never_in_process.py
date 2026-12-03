"""A host sandbox that failed to start ran the model's code inside the API process.

Under the default best-effort setting there was no boundary at all, in the process
that holds the API keys, and nothing on screen said so.
"""

from __future__ import annotations

import pytest

from src.config import settings
from src.core.execution import CodeExecutor
from src.core.security.sandbox.status import confinement
from src.core.session import Session
from src.core.tools import host_runtime, runtime as runtime_backend
from src.core.tools.daemon import DaemonUnavailableError


class CannotStart:
    def __init__(self, *args: object) -> None:
        pass

    def start(self) -> None:
        raise OSError("no interpreter on PATH")

    def stop(self) -> None:
        pass


@pytest.fixture
def broken_host(monkeypatch: pytest.MonkeyPatch, tmp_path):
    monkeypatch.setattr(settings, "EXECUTION_BACKEND", "host")
    monkeypatch.setattr(host_runtime, "HostSession", CannotStart)
    pool = host_runtime.HostRuntimePool()
    monkeypatch.setattr(pool, "workspace_for", lambda session_id: tmp_path)
    monkeypatch.setattr(host_runtime, "host_runtime_pool", pool)
    return pool


@pytest.mark.parametrize("mode", ["best-effort", "off", "require"])
def test_code_is_refused_and_never_runs_in_process(broken_host, monkeypatch, mode: str) -> None:
    monkeypatch.setattr(settings, "HOST_SANDBOX", mode)

    verdict = CodeExecutor("broken").execute("print('hello')")

    assert verdict.blocked and not verdict.ok
    assert "no interpreter on PATH" in verdict.blocked_reason
    assert "Code was not run" in verdict.blocked_reason
    assert "hello" not in verdict.output


def test_status_says_refused_until_a_start_succeeds(broken_host, monkeypatch) -> None:
    monkeypatch.setattr(settings, "HOST_SANDBOX", "best-effort")
    with pytest.raises(DaemonUnavailableError):
        runtime_backend.get_runtime("broken")

    assert confinement("host").mechanism == "refused"
    session = Session("broken")
    assert session.describe()["sandboxed"] is False
    assert "could not start" in session.describe()["sandbox_detail"]

    broken_host.release("broken")
    broken_host.last_start_error = None
    assert confinement("host").mechanism != "refused"


def test_choosing_in_process_still_works(monkeypatch) -> None:
    monkeypatch.setattr(settings, "EXECUTION_BACKEND", "inprocess")

    assert runtime_backend.get_runtime("chosen") is None


def test_a_workspace_that_cannot_be_made_is_refused_too(broken_host, monkeypatch) -> None:
    def no_workspace(session_id: str):
        raise NotADirectoryError("workspace folder is a file")

    monkeypatch.setattr(broken_host, "workspace_for", no_workspace)

    verdict = CodeExecutor("no-workspace").execute("print('hello')")

    assert verdict.blocked
    assert "workspace folder is a file" in verdict.blocked_reason
    assert confinement("host").mechanism == "refused"


def test_a_workspace_the_guard_cannot_open_is_refused_not_raised(monkeypatch) -> None:
    def no_workspace(session_id: str):
        raise NotADirectoryError("sessions folder is a file")

    monkeypatch.setattr(settings, "EXECUTION_BACKEND", "host")
    monkeypatch.setattr(runtime_backend, "workspace_for", no_workspace)

    verdict = CodeExecutor("no-folder").execute("print('hello')")

    assert verdict.blocked and not verdict.ok
    assert "sessions folder is a file" in verdict.blocked_reason
    assert "hello" not in verdict.output
