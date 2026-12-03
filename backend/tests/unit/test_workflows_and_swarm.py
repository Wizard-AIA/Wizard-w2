"""Tests for durable WorkflowEngine, ExecutionDAG predicates, SubagentManager, SQL tool, and Hybrid RAG."""

from __future__ import annotations

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from src.api.api import app
from src.core.agent.dag import DAGNode, EdgePredicate, ExecutionDAG, NodeStatus
from src.core.agent.swarm import SpecialistRole, SubagentBudget, SubagentManager
from src.core.rag.retriever import ContextRetriever
from src.core.session import session_manager
from src.core.tools.sql_tool import ReadOnlySQLError, run_read_only_sql, validate_read_only_sql
from src.core.workflows import WorkflowStatus, workflow_engine


def test_dag_predicates_and_patch_serialization() -> None:
    dag = ExecutionDAG()
    dag.add_node(DAGNode(id="a", name="Step A", action="code"))
    dag.add_node(DAGNode(id="b", name="Step B", action="code"))
    dag.add_node(DAGNode(id="c", name="Step C", action="code"))
    dag.add_edge("a", "b", predicate=EdgePredicate(kind="output_contains", value="ok"))
    dag.add_edge("a", "c", predicate=EdgePredicate(kind="output_contains", value="fail"))

    dag.nodes["a"].status = NodeStatus.COMPLETED
    dag.nodes["a"].result = "status: ok"
    ready = [n.id for n in dag.get_ready_nodes()]
    assert ready == ["b"]

    skipped = dag.mark_unreachable_skipped()
    assert skipped == ["c"]

    restored = ExecutionDAG.from_dict(dag.to_dict())
    assert restored.edges[0].predicate is not None
    assert restored.edges[0].predicate.value == "ok"

    restored.apply_patch(
        add_nodes=[DAGNode(id="d", name="Step D", action="synthesize")],
        add_edges=[("b", "d", EdgePredicate(kind="always"))],
    )
    assert "d" in restored.nodes


@pytest.mark.asyncio
async def test_workflow_engine_pause_resume_and_gate() -> None:
    sess = session_manager.create()
    try:
        dag = ExecutionDAG()
        dag.add_node(DAGNode(id="n1", name="Compute", action="test_ok"))
        dag.add_node(DAGNode(id="n2", name="Approval Gate", action="gate", payload={"subject": "wf_gate"}))
        dag.add_node(DAGNode(id="n3", name="Synthesize", action="synthesize"))
        dag.add_edge("n1", "n2")
        dag.add_edge("n2", "n3")

        async def _ok_handler(run, node, session):
            return {"value": 42}

        workflow_engine.register_handler("test_ok", _ok_handler)
        run = workflow_engine.create_run(sess, name="Test WF", goal="Check pause/resume", dag=dag)

        paused = await workflow_engine.execute_run(run.id, sess)
        assert paused.status == WorkflowStatus.PAUSED
        assert paused.dag.nodes["n1"].status == NodeStatus.COMPLETED
        assert paused.dag.nodes["n2"].status == NodeStatus.PAUSED

        # Grant consent and resume cleanly from SQLite/memory
        sess.permissions.grant("tool_use", paused.dag.nodes["n2"].result["grant"])
        resumed = await workflow_engine.execute_run(run.id, sess)
        assert resumed.status == WorkflowStatus.COMPLETED
        assert resumed.dag.nodes["n3"].status == NodeStatus.COMPLETED
    finally:
        session_manager.drop(sess.id)


@pytest.mark.asyncio
async def test_workflow_node_retry_and_timeout() -> None:
    sess = session_manager.create()
    try:
        attempts = 0

        async def _flaky(run, node, session):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("transient error")
            return {"ok": True}

        workflow_engine.register_handler("test_flaky", _flaky)
        dag = ExecutionDAG()
        dag.add_node(DAGNode(id="flaky", name="Flaky", action="test_flaky", max_retries=1))
        run = workflow_engine.create_run(sess, name="Retry WF", goal="Retry", dag=dag)

        completed = await workflow_engine.execute_run(run.id, sess)
        assert completed.status == WorkflowStatus.COMPLETED
        assert attempts == 2
        assert completed.dag.nodes["flaky"].retries == 1
    finally:
        session_manager.drop(sess.id)


@pytest.mark.asyncio
async def test_subagent_manager_budget_and_mailbox() -> None:
    sess = session_manager.create()
    mgr = SubagentManager()
    try:
        with pytest.raises(ValueError, match="max_depth"):
            mgr.register(
                session_id=sess.id,
                agent_id="deep",
                parent_id=sess.id,
                role=SpecialistRole.PROFILER,
                goal="too deep",
                depth=3,
                budget=SubagentBudget(max_depth=2),
            )

        async def _runner(agent_id: str, role: SpecialistRole, goal: str):
            mgr.mailbox.post(
                sess.id,
                sender_id=agent_id,
                sender_role=role.value,
                kind="finding",
                content="Found dirty key",
            )
            return {"summary": "done", "iterations": 1, "artifacts": []}

        rec, _ = await mgr.spawn(sess, role=SpecialistRole.PROFILER, goal="Check keys", runner=_runner)
        assert rec.status == "completed"
        assert len(mgr.tree(sess.id)) == 1
        assert len(mgr.mailbox.list(sess.id, kind="finding")) == 1
    finally:
        mgr.forget_session(sess.id)
        session_manager.drop(sess.id)


def test_dag_apply_patch_updates_adjacency_and_toposort() -> None:
    dag = ExecutionDAG()
    dag.add_node(DAGNode(id="a", name="A", action="code"))
    dag.add_node(DAGNode(id="b", name="B", action="code"))
    dag.add_edge("a", "b")

    dag.apply_patch(
        add_nodes=[DAGNode(id="c", name="C", action="synthesize")],
        add_edges=[("b", "c", None)],
    )
    assert [n.id for n in dag.topological_sort()] == ["a", "b", "c"]
    with pytest.raises(ValueError, match="cycle"):
        dag.add_edge("c", "a")


@pytest.mark.asyncio
async def test_workflow_analyze_resumes_paused_plan_with_approval(monkeypatch) -> None:
    from src.core.agent.orchestrator import RunResult, orchestrator

    sess = session_manager.create()
    try:
        calls: list[dict[str, object]] = []

        async def _fake_run(
            *, session, instruction, mode="auto", emitter=None, approved_plan=None, approved_search=None, **_kwargs
        ):
            calls.append(
                {
                    "instruction": instruction,
                    "mode": mode,
                    "approved_plan": approved_plan,
                    "approved_search": approved_search,
                }
            )
            if approved_plan is None:
                return RunResult(
                    answer="Review the plan and confirm to run it.",
                    code="",
                    thought="",
                    plan="1. Compute totals by region",
                    image=None,
                    status="awaiting_approval",
                    pending_approval={"tool": "execute_plan", "plan": "1. Compute totals by region"},
                )
            return RunResult(
                answer="North total is 250.",
                code="print(250)",
                thought="",
                plan=approved_plan,
                image=None,
                status="completed",
                iterations=1,
            )

        monkeypatch.setattr(orchestrator, "run", _fake_run)

        dag = ExecutionDAG()
        dag.add_node(
            DAGNode(
                id="analyze_1",
                name="Analyze",
                action="analyze",
                payload={"instruction": "Compute totals", "mode": "planning"},
            )
        )
        run = workflow_engine.create_run(sess, name="Plan Resume WF", goal="Compute totals", dag=dag)

        paused = await workflow_engine.execute_run(run.id, sess)
        assert paused.status == WorkflowStatus.PAUSED
        assert paused.dag.nodes["analyze_1"].status == NodeStatus.PAUSED
        assert paused.dag.nodes["analyze_1"].result["pending_plan"] == "1. Compute totals by region"
        assert len(calls) == 1

        # Resuming before granting consent keeps the node paused without regenerating the plan.
        still_paused = await workflow_engine.execute_run(run.id, sess)
        assert still_paused.status == WorkflowStatus.PAUSED
        assert still_paused.dag.nodes["analyze_1"].status == NodeStatus.PAUSED
        assert len(calls) == 1

        # Granting approval resumes execution using the persisted approved plan and auto mode.
        sess.permissions.grant("tool_use", paused.dag.nodes["analyze_1"].result["grant"])
        completed = await workflow_engine.execute_run(run.id, sess)
        assert completed.status == WorkflowStatus.COMPLETED
        assert completed.dag.nodes["analyze_1"].status == NodeStatus.COMPLETED
        assert len(calls) == 2
        assert calls[1]["approved_plan"] == "1. Compute totals by region"
        assert calls[1]["mode"] == "auto"
    finally:
        session_manager.drop(sess.id)


def test_read_only_sql_validation_and_execution() -> None:
    for bad in (
        "",
        "DROP TABLE users",
        "DELETE FROM users WHERE id = 1",
        "SELECT 1; DROP TABLE users",
        "PRAGMA table_info(users)",
    ):
        with pytest.raises(ReadOnlySQLError):
            validate_read_only_sql(bad)

    assert validate_read_only_sql("SELECT a, b FROM df WHERE a > 1;") == "SELECT a, b FROM df WHERE a > 1"

    sess = session_manager.create()
    try:
        df = pd.DataFrame({"region": ["North", "South", "North"], "revenue": [100, 200, 150]})
        sess.add_dataset("sales.csv", df)
        res = run_read_only_sql(
            session=sess,
            query="SELECT region, SUM(revenue) AS total FROM df GROUP BY region ORDER BY total DESC, region ASC",
            save_as="regional_totals",
        )
        assert res.row_count == 2
        assert res.rows[0]["region"] == "North"
        assert res.rows[0]["total"] == 250
        assert res.table_key is not None
        assert res.table_key in sess.tables
    finally:
        session_manager.drop(sess.id)


def test_hybrid_retriever_ranks_memories(monkeypatch) -> None:
    import time

    from src.core.database import db_mgr

    sess = session_manager.create()
    try:
        now = time.time()
        db_mgr.save_memory(now, "calculate monthly customer churn", "p", "c", "churn was 4.2%", session_id=sess.id)
        db_mgr.save_memory(
            now, "plot housing median price distribution", "p", "c", "plotted histogram", session_id=sess.id
        )
        retriever = ContextRetriever(top_k=2, min_similarity=0.05)
        chunks = retriever.retrieve_memories("monthly customer churn", session_id=sess.id)
        assert chunks
        assert "churn" in chunks[0].text.lower()
    finally:
        session_manager.drop(sess.id)


def test_workflows_api_endpoints() -> None:
    client = TestClient(app)
    sess_resp = client.post("/api/session")
    assert sess_resp.status_code == 200
    sid = sess_resp.headers["X-Session-Id"]
    headers = {"X-Session-Id": sid}

    # Execute custom workflow via API
    wf_resp = client.post(
        "/api/workflows",
        headers=headers,
        json={
            "name": "API Test WF",
            "goal": "Test API execution",
            "background": False,
            "steps": [{"id": "s1", "name": "Synthesize", "action": "synthesize", "payload": {"goal": "done"}}],
        },
    )
    assert wf_resp.status_code == 202
    wf = wf_resp.json()
    assert wf["status"] == "completed"

    listed = client.get("/api/workflows", headers=headers)
    assert listed.status_code == 200
    assert any(item["id"] == wf["id"] for item in listed.json()["runs"])

    swarm = client.get("/api/workflows/swarm/tree", headers=headers)
    assert swarm.status_code == 200
    assert swarm.json()["session_id"] == sid

    # Read-only SQL endpoint rejects DDL
    bad_sql = client.post("/api/workflows/sql", headers=headers, json={"query": "DROP TABLE df"})
    assert bad_sql.status_code == 400
    client.delete("/api/session", headers=headers)


def test_dag_patch_is_atomic_on_cycle_failure() -> None:
    dag = ExecutionDAG()
    dag.add_node(DAGNode(id="a", name="A", action="code"))
    dag.add_node(DAGNode(id="b", name="B", action="code"))
    dag.add_edge("a", "b")

    with pytest.raises(ValueError, match="cycle"):
        dag.apply_patch(
            add_nodes=[DAGNode(id="c", name="C", action="code")],
            add_edges=[("b", "a", None)],
        )
    assert "c" not in dag.nodes


@pytest.mark.asyncio
async def test_workflow_prevents_duplicate_background_and_recovers_stranded_running() -> None:
    import asyncio

    sess = session_manager.create()
    try:
        started = asyncio.Event()
        release = asyncio.Event()

        async def _slow(run, node, session):
            started.set()
            await release.wait()
            return {"ok": True}

        workflow_engine.register_handler("test_slow", _slow)
        dag = ExecutionDAG()
        dag.add_node(DAGNode(id="s1", name="Slow", action="test_slow"))
        run = workflow_engine.create_run(sess, name="Dup Test", goal="Prevent duplicate", dag=dag)

        task = workflow_engine.start_background(run.id, sess)
        await started.wait()
        with pytest.raises(RuntimeError, match="already running"):
            workflow_engine.start_background(run.id, sess)
        release.set()
        await task

        # Stranded RUNNING node after restart recovers deterministically to FAILED instead of hanging
        dag2 = ExecutionDAG()
        n = DAGNode(id="stranded", name="Stranded", action="synthesize")
        n.status = NodeStatus.RUNNING
        dag2.add_node(n)
        run2 = workflow_engine.create_run(sess, name="Recover", goal="Recover stranded", dag=dag2)
        resumed = await workflow_engine.execute_run(run2.id, sess)
        assert resumed.status == WorkflowStatus.FAILED
        assert resumed.dag.nodes["stranded"].status == NodeStatus.FAILED
    finally:
        session_manager.drop(sess.id)


@pytest.mark.asyncio
async def test_subagent_child_session_and_mailbox_run_isolation() -> None:
    sess = session_manager.create()
    mgr = SubagentManager()
    try:
        child = sess.subagent("profiler-1")
        assert child.id != sess.id
        assert sess.id in child.id

        mgr.mailbox.post(sess.id, sender_id="n1", sender_role="profiler", kind="finding", content="Run 1", run_id="r1")
        mgr.mailbox.post(sess.id, sender_id="n2", sender_role="profiler", kind="finding", content="Run 2", run_id="r2")
        assert [m.content for m in mgr.mailbox.list(sess.id, run_id="r1")] == ["Run 1"]

        async def _fail_runner(agent_id, role, goal):
            return {"summary": "bad", "iterations": 1, "artifacts": [], "status": "failed"}

        rec, _ = await mgr.spawn(sess, role=SpecialistRole.CRITIC, goal="Check", runner=_fail_runner)
        assert rec.status == "failed"
    finally:
        mgr.forget_session(sess.id)
        session_manager.drop(sess.id)
