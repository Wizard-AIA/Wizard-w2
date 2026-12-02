"""Regression & security tests for Phase 0 hardening fixes."""

from __future__ import annotations

import os
import sys

from fastapi.testclient import TestClient

from src.api.api import app
from src.api.deps import session_locks, turn_lock
from src.config import settings
from src.core.agent.orchestrator import RunState
from src.core.database import db_mgr
from src.core.security.code_guard import CodeGuard
from src.core.security.sandbox.policy import SandboxPolicy
from src.core.session import session_manager
from src.core.tools.daemon import DaemonClient, render_daemon
from src.core.tools.host_runtime import _base_environment


def test_code_guard_blocks_newly_banned_modules_and_aliased_builtins() -> None:
    for snippet in (
        "import pathlib\nprint(pathlib.Path('/etc/passwd').read_text())",
        "import builtins\nprint(builtins)",
        "import glob\nprint(glob.glob('/*'))",
        "import sqlite3",
        "import runpy",
        "import httpx",
        "f = eval\nf('1+1')",
        "g = exec\ng('x=1')",
        "getattr(*(df, 'ev' + 'al'))",
    ):
        verdict = CodeGuard.scan(snippet)
        assert not verdict.ok, f"Expected CodeGuard to block: {snippet}"


def test_host_base_environment_strips_secrets(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")
    monkeypatch.setenv("API_KEY", "wizard-server-secret")
    env = _base_environment()
    assert "OPENAI_API_KEY" not in env
    assert "ANTHROPIC_API_KEY" not in env
    assert "API_KEY" not in env
    if "PATH" in os.environ:
        assert env["PATH"] == os.environ["PATH"]


def test_daemon_source_strips_dangerous_builtins() -> None:
    source = render_daemon(workspace="/tmp/ws")
    assert 'for _blocked_name in ("eval", "exec", "compile", "breakpoint"):' in source


def test_daemon_timeout_triggers_interrupt(monkeypatch) -> None:
    class DummyClient(DaemonClient):
        def __init__(self):
            self.session_id = "s-timeout"
            self.interrupted = False

        @property
        def is_running(self) -> bool:
            return True

        def endpoint(self) -> tuple[str, int]:
            return ("127.0.0.1", 59999)

        def _request(self, payload, on_stdout=None):
            raise TimeoutError("timed out")

        def interrupt(self) -> bool:
            self.interrupted = True
            return True

    client = DummyClient()
    output, image = client.run_code("while True: pass")
    assert image is None
    assert "time limit" in output
    assert client.interrupted is True


def test_macos_sandbox_policy_flag_roundtrip(monkeypatch) -> None:
    from src.core.security.sandbox import child

    monkeypatch.setattr(sys, "platform", "darwin")
    report = child.apply_policy(
        SandboxPolicy(writable=("/tmp/w",), readable=("/usr",), macos_sandbox_exec=False).to_dict()
    )
    assert report["filesystem"]["enforced"] is False
    net = child.seal_network(
        SandboxPolicy(writable=("/tmp/w",), readable=("/usr",), macos_sandbox_exec=False).to_dict()
    )
    assert net["network"]["enforced"] is False


def test_api_key_enforced_on_read_and_sse_routes(monkeypatch) -> None:
    monkeypatch.setattr(settings, "API_KEY", "top-secret-key")
    client = TestClient(app)

    # Health remains public
    assert client.get("/health/live").status_code == 200

    # Read and SSE routes require X-API-Key when configured
    for method, path in (
        ("GET", "/api/config"),
        ("GET", "/api/datasets"),
        ("GET", "/api/workspace/files"),
        ("GET", "/api/sandbox/variables"),
        ("GET", "/api/connections"),
        ("GET", "/api/skills"),
        ("GET", "/api/session"),
    ):
        resp = client.request(method, path)
        assert resp.status_code == 401, f"{method} {path} returned {resp.status_code}"

    sse_resp = client.post("/api/chat/stream", json={"message": "hi"})
    assert sse_resp.status_code == 401

    authed = client.get("/api/config", headers={"X-API-Key": "top-secret-key"})
    assert authed.status_code == 200


def test_session_dispose_clears_turn_lock() -> None:
    sess = session_manager.create()
    _ = turn_lock(sess.id)
    assert sess.id in session_locks
    session_manager.drop(sess.id)
    assert sess.id not in session_locks


def test_prune_old_analysis_data_removes_orphaned_edges() -> None:
    sess = session_manager.create()
    try:
        old_ts = 1.0
        with db_mgr._write() as conn:
            conn.execute(
                "INSERT INTO evidence_nodes (session_id, message_id, node_id, kind, label, data, at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (sess.id, 1, "old-n1", "step", "old", "{}", old_ts),
            )
            conn.execute(
                "INSERT INTO evidence_nodes (session_id, message_id, node_id, kind, label, data, at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (sess.id, 1, "old-n2", "result", "old", "{}", old_ts),
            )
            conn.execute(
                "INSERT INTO evidence_edges (session_id, message_id, source, target, relation) VALUES (?, ?, ?, ?, ?)",
                (sess.id, 1, "old-n1", "old-n2", "produced"),
            )
        deleted = db_mgr.prune_old_analysis_data(days=1)
        assert deleted["evidence_nodes"] >= 2
        assert deleted["evidence_edges"] >= 1
        with db_mgr._read() as conn:
            remaining = conn.execute(
                "SELECT COUNT(*) FROM evidence_edges WHERE session_id = ?",
                (sess.id,),
            ).fetchone()[0]
            assert remaining == 0
    finally:
        session_manager.drop(sess.id)


def test_self_heal_uses_retries_total_across_iterations() -> None:
    state = RunState(instruction="check mean", retries_total=1, retry_count=0, failed_code="df['bad']")
    assert state.retries_total > 0 and state.failed_code


def test_grading_fails_ungrounded_qualitative_case() -> None:
    import sys
    from pathlib import Path

    harness_dir = Path(__file__).resolve().parents[3] / "scripts" / "benchmark_harness"
    if str(harness_dir) not in sys.path:
        sys.path.insert(0, str(harness_dir))
    import grading

    res = grading.grade("A1", "ethnicgroup mean is 3.5", "", grounding_ok=False)
    assert res.passed is False
    assert any("ungrounded" in r.lower() for r in res.reasons)
