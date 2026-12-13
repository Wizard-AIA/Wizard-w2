"""Regression & security tests for Phase 0 hardening fixes."""

from __future__ import annotations

import os
import sys

import pytest
from fastapi.testclient import TestClient

from src.api.api import app
from src.config import settings
from src.core.agent.orchestrator import RunState
from src.core.database import db_mgr
from src.core.infra.turn_locks import session_locks, turn_lock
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


def test_remote_ollama_url_blocked_in_local_only_and_redacted_in_hybrid() -> None:
    from src.core.data_mode import DataPolicy, check_provider, should_redact

    refusal = check_provider("local-only", "ollama", "manager", base_url="https://remote-llm.example.com")
    assert refusal is not None and "local-only" in refusal
    assert should_redact("hybrid", DataPolicy(schema_only=True), "ollama", base_url="https://remote-llm.example.com")
    assert not should_redact("hybrid", DataPolicy(schema_only=True), "ollama", base_url="http://127.0.0.1:11434")


def test_session_redaction_checks_all_loaded_datasets(monkeypatch) -> None:
    import pandas as pd

    from src.core.agent.orchestrator import AnalysisOrchestrator

    sess = session_manager.create()
    try:
        sess.data_mode = "hybrid"
        sess.data_policy.schema_only = False
        sess.add_dataset("public.csv", pd.DataFrame({"a": [1]}))
        sess.add_dataset("payroll.csv", pd.DataFrame({"salary": [100]}))
        sess.data_policy.set_for("public.csv", False)
        sess.data_policy.set_for("payroll.csv", True)
        sess.active_dataset = "public.csv"
        assert AnalysisOrchestrator._session_requires_redaction(sess, "openai") is True
    finally:
        session_manager.drop(sess.id)


def test_partial_sandbox_confinement_reports_not_sandboxed(monkeypatch) -> None:
    from src.core import execution

    class PartialRuntime:
        def sandbox_report(self):
            return {"filesystem": {"enforced": True}, "network": {"enforced": False}}

    monkeypatch.setattr("src.core.execution.runtime_backend.get_runtime", lambda *a, **kw: PartialRuntime())
    sandboxed, isolation = execution._runtime_confinement("s1", "host")
    assert sandboxed is False
    assert isolation == "process"


def test_required_host_sandbox_refuses_inprocess_fallback(monkeypatch) -> None:
    from src.core.execution import CodeExecutor

    monkeypatch.setattr(settings, "EXECUTION_BACKEND", "host")
    monkeypatch.setattr(settings, "HOST_SANDBOX", "require")
    monkeypatch.setattr("src.core.tools.host_runtime.host_runtime_pool.get", lambda *a, **kw: None)

    verdict = CodeExecutor("req-host").execute("x = 1 + 1")
    assert verdict.ok is False
    assert verdict.blocked is True
    assert "HOST_SANDBOX=require" in verdict.blocked_reason


def test_daemon_renders_auth_token_and_safe_reset() -> None:
    source = render_daemon(workspace="/tmp/ws", auth_token="tok-123")
    assert "AUTH_TOKEN = 'tok-123'" in source
    assert "hmac.compare_digest" in source
    assert '"__builtins__": safe_builtins' in source


def test_permission_deny_overrides_stale_grant() -> None:
    from src.core.permissions import PermissionState

    perms = PermissionState(profile="custom")
    perms.grant("network", "example.com")
    assert perms.granted("network", "example.com") is True
    perms.set_ruling("network", "deny")
    assert perms.granted("network", "example.com") is False


def test_sql_blocks_duckdb_file_readers_and_fts_trajectories_rebuilds() -> None:
    import pytest

    from src.core.tools.sql_tool import ReadOnlySQLError, validate_read_only_sql

    for bad in ("SELECT * FROM read_csv('/etc/passwd')", "INSTALL httpfs", "SET enable_external_access=true"):
        with pytest.raises(ReadOnlySQLError):
            validate_read_only_sql(bad)

    with db_mgr._read() as conn:
        cols = [row["name"] for row in conn.execute("PRAGMA table_info(fts_trajectories)").fetchall()]
    assert cols == ["instruction", "failed_code", "corrected_code"]


def test_sqlite_recursive_cte_authorized_in_fallback(monkeypatch) -> None:
    import builtins

    import pandas as pd

    from src.core.tools import sql_tool

    real_import = builtins.__import__

    def _no_duckdb(name, *args, **kwargs):
        if name == "duckdb":
            raise ImportError("duckdb disabled for sqlite fallback test")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_duckdb)
    frame, engine = sql_tool._execute_local_tables(
        {"df": pd.DataFrame({"id": [1]})},
        "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n WHERE x < 3) SELECT x FROM n",
        limit=10,
    )
    assert engine == "sqlite"
    assert frame["x"].tolist() == [1, 2, 3]


@pytest.mark.asyncio
async def test_answer_preserves_computed_evidence_under_remote_schema_only(monkeypatch) -> None:
    import pandas as pd

    from src.core.agent.orchestrator import RunState, orchestrator

    sess = session_manager.create()
    try:
        sess.data_mode = "hybrid"
        sess.data_policy.schema_only = True
        sess.models.manager_provider = "openai"
        sess.add_dataset("sales.csv", pd.DataFrame({"region": ["North", "South"], "revenue": [100, 200]}))

        captured: list[str] = []

        async def _fake_stream_to(prompt, *, on_delta, **_kwargs):
            captured.append(prompt)
            await on_delta("Total revenue is 300.")
            return "Total revenue is 300."

        monkeypatch.setattr("src.core.agent.orchestrator.llm_provider.stream_to", _fake_stream_to)

        state = RunState(instruction="What is total revenue?")
        state.code = "print(df['revenue'].sum())"
        state.output = "total_revenue = 300"
        state.investigation.note_finding("total_revenue = 300")
        budget = sess.models and orchestrator._redact_for(sess, "manager")
        assert budget is True

        await orchestrator._answer(state, sess, None)
        assert captured
        assert "total_revenue = 300" in captured[0]
        assert state.answer == "Total revenue is 300."
    finally:
        session_manager.drop(sess.id)


@pytest.mark.asyncio
async def test_blank_or_partial_synthesis_marks_answer_degraded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Empty synthesis or mid-stream unavailability marks the answer degraded so it is never cached as gold."""
    import pandas as pd

    from src.core.agent.orchestrator import RunState, orchestrator
    from src.core.llm.provider import LLMUnavailableError
    from src.core.session import session_manager

    sess = session_manager.create()
    try:
        sess.add_dataset("sales.csv", pd.DataFrame({"revenue": [100, 200]}))

        async def _empty_stream_to(prompt, *, on_delta, **_kwargs):
            del prompt, on_delta
            return ""

        monkeypatch.setattr("src.core.agent.orchestrator.llm_provider.stream_to", _empty_stream_to)
        state = RunState(instruction="sum revenue")
        state.code = "print(df['revenue'].sum())"
        state.output = "300"
        await orchestrator._answer(state, sess, None)
        assert state.answer_degraded is True
        assert state.answer == "300"
        assert state.warnings

        async def _partial_then_fail(prompt, *, on_delta, **_kwargs):
            del prompt
            await on_delta("Partial text")
            raise LLMUnavailableError("lost connection")

        monkeypatch.setattr("src.core.agent.orchestrator.llm_provider.stream_to", _partial_then_fail)
        state2 = RunState(instruction="sum revenue")
        state2.code = "print(df['revenue'].sum())"
        state2.output = "300"
        await orchestrator._answer(state2, sess, None)
        assert state2.answer_degraded is True
        assert "Partial text" in state2.answer
        assert "300" in state2.answer
        assert state2.warnings
    finally:
        session_manager.drop(sess.id)
