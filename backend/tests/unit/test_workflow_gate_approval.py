"""Regression coverage for explicit workflow approval gates."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.core.agent.dag import DAGNode, ExecutionDAG, NodeStatus
from src.core.session import session_manager
from src.core.workflows import WorkflowEngine, WorkflowStatus, build_autonomous_dag


RUN = SimpleNamespace(id="run-1")


@pytest.mark.asyncio
async def test_approval_gate_ignores_auto_approve_profile() -> None:
    session = session_manager.create()
    try:
        session.permissions.profile = "auto-approve"
        dag = build_autonomous_dag("Must be approved", require_approval=True)
        node = dag.nodes["approve"]

        result = await WorkflowEngine._handle_gate(RUN, node, session)  # type: ignore[arg-type]

        assert result["_pause_workflow"] is True
        assert result["subject"] == "workflow_execution"
    finally:
        session_manager.drop(session.id)


@pytest.mark.asyncio
async def test_approval_gate_accepts_only_this_runs_grant() -> None:
    session = session_manager.create()
    try:
        node = DAGNode(id="gate", name="Gate", action="gate", payload={"subject": "export", "auto_approve_gates": True})
        session.permissions.grant("tool_use", "export")
        refused = await WorkflowEngine._handle_gate(RUN, node, session)  # type: ignore[arg-type]
        assert refused["_pause_workflow"] is True

        session.permissions.grant("tool_use", refused["grant"])
        granted = await WorkflowEngine._handle_gate(RUN, node, session)  # type: ignore[arg-type]
        assert granted == {"approved": True, "subject": "export"}
    finally:
        session_manager.drop(session.id)


@pytest.mark.asyncio
async def test_headless_workflow_with_required_gate_stays_paused() -> None:
    session = session_manager.create()
    engine = WorkflowEngine()
    try:
        session.permissions.profile = "auto-approve"
        dag = ExecutionDAG()
        dag.add_node(DAGNode(id="gate", name="Approval", action="gate", payload={"subject": "run:headless"}))
        dag.add_node(DAGNode(id="after", name="After approval", action="test_after"))
        dag.add_edge("gate", "after")

        async def after_approval(run, node, session):
            return {"ran": True}

        engine.register_handler("test_after", after_approval)
        run = engine.create_run(session, name="Headless", goal="Check gate", dag=dag)

        result = await engine.execute_run(run.id, session)

        assert result.status == WorkflowStatus.PAUSED
        assert result.dag.nodes["gate"].status == NodeStatus.PAUSED
        assert result.dag.nodes["after"].status == NodeStatus.PENDING
    finally:
        session_manager.drop(session.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["ask-always", "auto-approve"])
async def test_approving_one_run_does_not_approve_the_next(profile: str) -> None:
    session = session_manager.create()
    engine = WorkflowEngine()
    try:
        session.permissions.profile = profile
        runs = [
            engine.create_run(
                session, name="Gated", goal="g", dag=build_autonomous_dag("g", steps=[{"id": "gate", "action": "gate"}])
            )
            for _ in range(2)
        ]
        first = await engine.execute_run(runs[0].id, session)
        pause = first.dag.nodes["gate"].result
        session.permissions.grant(pause["category"], pause["grant"])
        assert (await engine.execute_run(runs[0].id, session)).status == WorkflowStatus.COMPLETED

        second = await engine.execute_run(runs[1].id, session)

        assert second.status == WorkflowStatus.PAUSED
        assert second.dag.nodes["gate"].result["subject"] == "gate"
    finally:
        session_manager.drop(session.id)


@pytest.mark.asyncio
async def test_reviewed_plan_is_not_released_by_auto_approve_profile(monkeypatch) -> None:
    from src.core.agent.orchestrator import RunResult, orchestrator

    approved_plans: list[str | None] = []

    async def _awaiting_review(*, session, instruction, approved_plan=None, **_kwargs):
        approved_plans.append(approved_plan)
        return RunResult(
            answer="Review the plan.",
            code="",
            thought="",
            plan="1. Total by region",
            image=None,
            status="awaiting_approval",
            pending_approval={"tool": "execute_plan", "plan": "1. Total by region"},
        )

    monkeypatch.setattr(orchestrator, "run", _awaiting_review)
    session = session_manager.create()
    engine = WorkflowEngine()
    try:
        session.permissions.profile = "auto-approve"
        dag = ExecutionDAG()
        dag.add_node(DAGNode(id="analyze", name="Analyze", action="analyze", payload={"mode": "planning"}))
        run = engine.create_run(session, name="Review", goal="Totals", dag=dag)

        await engine.execute_run(run.id, session)
        resumed = await engine.execute_run(run.id, session)

        assert resumed.status == WorkflowStatus.PAUSED
        assert approved_plans == [None]
    finally:
        session_manager.drop(session.id)
