"""Focused regressions for runtime lifecycle and output hardening."""

from __future__ import annotations

import json
import struct
import threading

import pytest

from src.core.tools.daemon import DaemonClient
from src.core.tools.host_runtime import _write_runtime_artifact
from src.core.tools.sandbox import SandboxPool


def test_docker_pool_replaces_a_session_whose_daemon_no_longer_answers(monkeypatch, tmp_path) -> None:
    pool = SandboxPool()
    pool._client = object()
    pool._client_checked = True
    monkeypatch.setattr(pool, "workspace_for", lambda _session_id: tmp_path)

    class Session:
        def __init__(self, *_args):
            self.stopped = False
            self._lock = threading.Lock()

        def _request(self, *_args, **_kwargs):
            raise ConnectionError("daemon exited")

        def stop(self):
            self.stopped = True

        def start(self):
            pass

    stale = Session()
    pool._sessions["s"] = stale
    monkeypatch.setattr("src.core.tools.sandbox.SandboxSession", Session)

    replacement = pool.get("s")

    assert replacement is not stale
    assert stale.stopped is True
    assert pool._sessions["s"] is replacement


def test_timeout_interrupt_completes_before_next_execution_starts() -> None:
    events: list[str] = []
    first_entered = threading.Event()
    second_started = threading.Event()
    second_attempting = threading.Event()
    allow_first_timeout = threading.Event()

    class Client(DaemonClient):
        def __init__(self):
            self._lock = threading.Lock()
            self.session_id = "s"
            self.calls = 0

        @property
        def is_running(self):
            return True

        def endpoint(self):
            return "127.0.0.1", 0

        def _request(self, payload, on_stdout=None):
            self.calls += 1
            if self.calls == 1:
                events.append("first")
                first_entered.set()
                assert allow_first_timeout.wait(timeout=2)
                raise TimeoutError("late")
            events.append("second")
            second_started.set()
            return {"status": "ok", "stdout": "done"}

        def interrupt(self):
            events.append("interrupt")
            events.append("lock-held" if self._lock.locked() else "lock-released")
            return True

    client = Client()
    first = threading.Thread(target=client.run_code, args=("first",))
    second = threading.Thread(target=lambda: (second_attempting.set(), client.run_code("second")))
    first.start()
    # Wait until the first request holds the lock, then queue the second call
    # before allowing its timeout path to begin.
    assert first_entered.wait(timeout=2)
    second.start()
    assert second_attempting.wait(timeout=2)
    allow_first_timeout.set()
    first.join(timeout=2)
    second.join()

    assert second_started.is_set()
    assert events == ["first", "interrupt", "lock-held", "second"]


def test_streamed_stdout_stops_at_the_same_limit_as_retained_stdout(monkeypatch) -> None:
    class FakeSocket:
        def __init__(self, messages):
            self.data = b"".join(
                struct.pack(">I", len(payload)) + payload
                for payload in (json.dumps(message).encode() for message in messages)
            )

        def settimeout(self, _timeout):
            pass

        def sendall(self, _data):
            pass

        def recv(self, count):
            result, self.data = self.data[:count], self.data[count:]
            return result

        def close(self):
            pass

    messages = [
        {"status": "stdout", "content": "a" * 49_999},
        {"status": "stdout", "content": "bc"},
        {"status": "stdout", "content": "must not be forwarded"},
        {"status": "ok", "stdout": ""},
    ]
    monkeypatch.setattr("src.core.tools.daemon.socket.create_connection", lambda *_a, **_kw: FakeSocket(messages))
    monkeypatch.setattr("src.config.settings.SANDBOX_EXEC_TIMEOUT", 2.0)

    class Client(DaemonClient):
        @property
        def is_running(self):
            return True

        def endpoint(self):
            return "127.0.0.1", 1

    streamed: list[str] = []
    response = Client()._request({"action": "execute"}, streamed.append)

    assert len("".join(streamed).split("\n[OUTPUT TRUNCATED:")[0]) == 50_000
    assert "must not be forwarded" not in "".join(streamed)
    assert "[OUTPUT TRUNCATED:" in "".join(streamed)
    assert "[OUTPUT TRUNCATED:" in response["stdout"]


def test_runtime_artifact_creation_does_not_follow_a_workspace_symlink(tmp_path) -> None:
    target = tmp_path / "sensitive.txt"
    target.write_text("keep me", encoding="utf-8")
    artifact = tmp_path / ".runtime_daemon.py"
    artifact.symlink_to(target)

    with pytest.raises((FileExistsError, OSError)):
        _write_runtime_artifact(artifact, "overwrite")

    assert target.read_text(encoding="utf-8") == "keep me"
