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
async def test_required_approval_precedes_profiler_subagent() -> None:
    session = session_manager.create()
    engine = WorkflowEngine()
    profiled = False

    async def profile(run, node, current_session):
        nonlocal profiled
        profiled = True
        return {"profiled": True}

    engine.register_handler("subagent", profile)
    try:
        run = engine.create_run(
            session,
            name="Gated profile",
            goal="Inspect the loaded dataset",
            dag=build_autonomous_dag("Inspect the loaded dataset", require_approval=True),
        )

        result = await engine.execute_run(run.id, session)

        assert result.status == WorkflowStatus.PAUSED
        assert result.dag.nodes["approve"].status == NodeStatus.PAUSED
        assert result.dag.nodes["profile"].status == NodeStatus.PENDING
        assert not profiled
    finally:
        session_manager.drop(session.id)


def test_workflow_builder_rejects_duplicate_step_ids() -> None:
    with pytest.raises(ValueError, match="duplicate IDs: repeated"):
        build_autonomous_dag(
            "Duplicate steps",
            steps=[{"id": "repeated", "action": "analyze"}, {"id": "repeated", "action": "code"}],
        )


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


@pytest.mark.asyncio
async def test_approving_a_web_search_does_not_authorize_it_for_the_next_run(monkeypatch) -> None:
    """The query was also granted to the session, so a later run searched without asking."""
    from src.core.agent.orchestrator import RunResult, orchestrator

    consents: list[frozenset] = []

    async def _wants_search(*, approved_search=None, consented=frozenset(), **_kwargs):
        consents.append(consented)
        done = approved_search is not None
        return RunResult(
            answer="done" if done else "May I search?",
            code="",
            thought="",
            plan="",
            image=None,
            status="completed" if done else "awaiting_approval",
            pending_approval=None if done else {"tool": "web_search", "query": "rates 2026"},
        )

    monkeypatch.setattr(orchestrator, "run", _wants_search)
    session = session_manager.create()
    engine = WorkflowEngine()
    try:
        session.permissions.profile = "ask-always"

        def new_run():
            dag = ExecutionDAG()
            dag.add_node(DAGNode(id="analyze", name="Analyze", action="analyze"))
            return engine.create_run(session, name="Search", goal="Rates", dag=dag)

        first = new_run()
        paused = await engine.execute_run(first.id, session)
        pause = paused.dag.nodes["analyze"].result
        session.permissions.grant(pause["category"], pause["grant"])
        assert (await engine.execute_run(first.id, session)).status == WorkflowStatus.COMPLETED
        assert consents[-1] == frozenset({("network", "rates 2026")})
        assert not session.permissions.granted("network", "rates 2026")

        second = await engine.execute_run(new_run().id, session)

        assert second.status == WorkflowStatus.PAUSED
        assert consents[-1] == frozenset()
    finally:
        session_manager.drop(session.id)


async def test_a_turn_consent_permits_only_that_subject_and_never_overrides_deny(session) -> None:
    from src.core.agent.orchestrator import RunState, orchestrator

    session.permissions.profile = "ask-always"
    state = RunState(instruction="x", consented=frozenset({("network", "rates 2026")}))

    assert await orchestrator._permit(state, session, None, "network", "rates 2026", "Search?")
    assert not await orchestrator._permit(state, session, None, "network", "other query", "Search?")
    assert not session.permissions.granted("network", "rates 2026")

    session.permissions.profile = "custom"
    session.permissions.set_ruling("network", "deny")
    assert not await orchestrator._permit(state, session, None, "network", "rates 2026", "Search?")


@pytest.mark.asyncio
async def test_legacy_paused_gate_without_grant_metadata_approves_via_api(monkeypatch) -> None:
    """Paused nodes saved without a `grant` key still approve using the run-scoped grant."""
    from src.api.routes.workflows import WorkflowGateDecisionRequest, decide_workflow_gate
    from src.core.workflows import workflow_engine as shared_engine

    session = session_manager.create()
    try:
        dag = ExecutionDAG()
        dag.add_node(DAGNode(id="analyze", name="Analyze", action="analyze"))
        run = shared_engine.create_run(session, name="Legacy", goal="Totals", dag=dag)
        node = run.dag.nodes["analyze"]
        node.status = NodeStatus.PAUSED
        node.result = {
            "_pause_workflow": True,
            "category": "tool_use",
            "subject": "analysis_approval:analyze",
            "tool": "execute_plan",
            "pending_plan": "1. Compute totals",
        }
        run.status = WorkflowStatus.PAUSED
        shared_engine._runs[run.id] = run

        from src.core.agent.orchestrator import RunResult, orchestrator

        resumed_plans: list[str | None] = []

        async def _fake_run(*, approved_plan=None, **_kwargs):
            resumed_plans.append(approved_plan)
            return RunResult(answer="done", code="print(1)", thought="", plan="", image=None, status="completed")

        monkeypatch.setattr(orchestrator, "run", _fake_run)

        out = await decide_workflow_gate(
            run_id=run.id,
            node_id="analyze",
            request=WorkflowGateDecisionRequest(approved=True, resume=True, background=False),
            session=session,
        )
        assert out.status == WorkflowStatus.COMPLETED
        assert resumed_plans == ["1. Compute totals"]
    finally:
        shared_engine._runs.pop(run.id, None) if "run" in locals() else None
        session_manager.drop(session.id)
