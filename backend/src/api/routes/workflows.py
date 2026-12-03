"""Autonomous workflow DAGs, sub-agent swarm inspection, and federated SQL routes."""

from __future__ import annotations

import asyncio
import json
import time

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import StreamingResponse

from src.api.deps import get_session, require_api_key
from src.api.schemas import (
    SQLQueryRequest,
    SQLQueryResponse,
    SwarmTreeResponse,
    WorkflowCreateRequest,
    WorkflowGateDecisionRequest,
    WorkflowListResponse,
    WorkflowRunResponse,
)
from src.core.agent.dag import NodeStatus
from src.core.agent.swarm import subagent_manager
from src.core.connectors.spec import ConnectorError, DriverMissing
from src.core.infra.session_bus import session_bus
from src.core.session import Session
from src.core.tools.sql_tool import ReadOnlySQLError, run_read_only_sql
from src.core.workflows import build_autonomous_dag, workflow_engine
from src.core.workflows.engine import _grant_key


router = APIRouter(prefix="/api/workflows", tags=["workflows"], dependencies=[Depends(require_api_key)])


@router.get("/swarm/tree", response_model=SwarmTreeResponse)
async def get_swarm_tree(session: Session = Depends(get_session)) -> SwarmTreeResponse:
    """Returns the session's active/historical sub-agent tree and shared mailbox."""
    return SwarmTreeResponse(
        session_id=session.id,
        agents=subagent_manager.tree(session.id),
        mailbox=[m.to_dict() for m in subagent_manager.mailbox.list(session.id)],
    )


@router.post("/sql", response_model=SQLQueryResponse)
async def execute_read_only_sql(
    request: SQLQueryRequest,
    session: Session = Depends(get_session),
) -> SQLQueryResponse:
    """Executes an AST-validated read-only SQL query against local tables or a saved connection."""
    try:
        res = await asyncio.to_thread(
            run_read_only_sql,
            session=session,
            query=request.query,
            connection_id=request.connection_id,
            limit=request.limit,
            save_as=request.save_as,
            include_preview_rows=True,
        )
    except DriverMissing as exc:
        raise HTTPException(status_code=501, detail=f"{exc.message} {exc.detail}")
    except ConnectorError as exc:
        raise HTTPException(status_code=400, detail=f"{exc.message} {exc.detail}".strip())
    except ReadOnlySQLError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return SQLQueryResponse(**res.to_dict())


@router.post("", response_model=WorkflowRunResponse, status_code=202)
async def create_workflow(
    request: WorkflowCreateRequest,
    session: Session = Depends(get_session),
) -> WorkflowRunResponse:
    """Builds and runs an autonomous DAG workflow for this session."""
    steps = [step.model_dump() for step in request.steps] if request.steps else None
    try:
        dag = build_autonomous_dag(
            request.goal,
            steps=steps,
            require_approval=request.require_approval,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    run = workflow_engine.create_run(session, name=request.name, goal=request.goal, dag=dag)
    if request.background:
        try:
            workflow_engine.start_background(run.id, session)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
    else:
        run = await workflow_engine.execute_run(run.id, session)
    return WorkflowRunResponse(**run.to_dict())


@router.get("", response_model=WorkflowListResponse)
async def list_workflows(session: Session = Depends(get_session)) -> WorkflowListResponse:
    rows = workflow_engine.list_runs(session_id=session.id)
    runs = [
        WorkflowRunResponse(
            id=row["id"],
            session_id=row["session_id"],
            name=row["name"],
            goal=row["goal"],
            status=row["status"],
            data_mode=row["data_mode"],
            error=row["error"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            dag=row["spec"],
        )
        for row in rows
    ]
    return WorkflowListResponse(runs=runs)


@router.get("/{run_id}", response_model=WorkflowRunResponse)
async def get_workflow(run_id: str, session: Session = Depends(get_session)) -> WorkflowRunResponse:
    run = workflow_engine.get_run(run_id)
    if run is None or run.session_id != session.id:
        raise HTTPException(status_code=404, detail="Workflow run not found.")
    return WorkflowRunResponse(**run.to_dict())


@router.post("/{run_id}/pause", response_model=WorkflowRunResponse)
async def pause_workflow(run_id: str, session: Session = Depends(get_session)) -> WorkflowRunResponse:
    run = workflow_engine.get_run(run_id)
    if run is None or run.session_id != session.id:
        raise HTTPException(status_code=404, detail="Workflow run not found.")
    workflow_engine.pause_run(run_id)
    updated = workflow_engine.get_run(run_id) or run
    return WorkflowRunResponse(**updated.to_dict())


@router.post("/{run_id}/resume", response_model=WorkflowRunResponse)
async def resume_workflow(
    run_id: str,
    background: bool = True,
    session: Session = Depends(get_session),
) -> WorkflowRunResponse:
    run = workflow_engine.get_run(run_id)
    if run is None or run.session_id != session.id:
        raise HTTPException(status_code=404, detail="Workflow run not found.")
    if background:
        try:
            workflow_engine.start_background(run_id, session)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
    else:
        try:
            run = await workflow_engine.execute_run(run_id, session)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
    return WorkflowRunResponse(**run.to_dict())


@router.post("/{run_id}/cancel", response_model=WorkflowRunResponse)
async def cancel_workflow(run_id: str, session: Session = Depends(get_session)) -> WorkflowRunResponse:
    run = workflow_engine.get_run(run_id)
    if run is None or run.session_id != session.id:
        raise HTTPException(status_code=404, detail="Workflow run not found.")
    workflow_engine.cancel_run(run_id)
    updated = workflow_engine.get_run(run_id) or run
    return WorkflowRunResponse(**updated.to_dict())


@router.post("/{run_id}/nodes/{node_id}/decide", response_model=WorkflowRunResponse)
async def decide_workflow_gate(
    run_id: str,
    node_id: str,
    request: WorkflowGateDecisionRequest,
    session: Session = Depends(get_session),
) -> WorkflowRunResponse:
    """Explicitly approves or denies a paused workflow gate or analysis-approval node."""
    from src.core.workflows import WorkflowStatus

    run = workflow_engine.get_run(run_id)
    if run is None or run.session_id != session.id:
        raise HTTPException(status_code=404, detail="Workflow run not found.")
    node = run.dag.nodes.get(node_id)
    if node is None:
        raise HTTPException(status_code=404, detail="Workflow node not found.")
    if node.status != NodeStatus.PAUSED:
        raise HTTPException(
            status_code=409, detail=f"Workflow node '{node_id}' is not paused (status={node.status.value})."
        )

    pause_meta = node.result if isinstance(node.result, dict) else {}
    category = str(pause_meta.get("category") or node.payload.get("category") or "tool_use")
    subject = str(pause_meta.get("subject") or node.payload.get("subject") or node.id)

    if not request.approved:
        node.status = NodeStatus.FAILED
        node.error = "Gate denied by user."
        node.finished_at = time.time()
        run.status = WorkflowStatus.FAILED
        run.error = f"{node.id}: Gate denied by user."
        workflow_engine._persist(run)
        session_bus.publish(
            session.id,
            {"type": "workflow_gate_decided", "run_id": run.id, "node_id": node_id, "approved": False},
        )
        session_bus.publish(
            session.id,
            {"type": "workflow_completed", "run_id": run.id, "status": run.status.value, "error": run.error},
        )
        return WorkflowRunResponse(**run.to_dict())

    # The grant key is scoped to this run; the subject is only what the user reads.
    session.permissions.grant(category, str(pause_meta.get("grant") or _grant_key(run.id, subject)))
    session_bus.publish(
        session.id,
        {"type": "workflow_gate_decided", "run_id": run.id, "node_id": node_id, "approved": True},
    )

    if request.resume:
        try:
            if request.background:
                workflow_engine.start_background(run_id, session)
            else:
                run = await workflow_engine.execute_run(run_id, session)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    updated = workflow_engine.get_run(run_id) or run
    return WorkflowRunResponse(**updated.to_dict())


@router.get("/{run_id}/events")
async def stream_workflow_events(
    run_id: str,
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    after_seq: int = Query(default=0, ge=0),
    session: Session = Depends(get_session),
) -> StreamingResponse:
    run = workflow_engine.get_run(run_id)
    if run is None or run.session_id != session.id:
        raise HTTPException(status_code=404, detail="Workflow run not found.")

    resume_cursor = max(
        int(after_seq),
        int(last_event_id) if last_event_id and last_event_id.strip().isdigit() else 0,
    )

    def _matches_run(event: dict) -> bool:
        return event.get("run_id") == run_id or (event.get("run") or {}).get("id") == run_id

    def _sse_frame(payload: dict) -> str:
        seq = int(payload.get("seq", 0) or 0)
        prefix = f"id: {seq}\n" if seq > 0 else ""
        return f"{prefix}data: {json.dumps(payload)}\n\n"

    async def event_stream():
        latest = session_bus.latest_seq(session.id)
        current_run = workflow_engine.get_run(run_id) or run
        snapshot = {"type": "workflow_snapshot", "seq": latest, "run": current_run.to_dict()}
        yield _sse_frame(snapshot)

        if current_run.status.value in {"completed", "failed", "cancelled"}:
            return

        seen_seq = latest
        if resume_cursor > 0:
            for missed in session_bus.history_since(session.id, after_seq=resume_cursor):
                m_seq = int(missed.get("seq", 0) or 0)
                if m_seq <= latest and _matches_run(missed):
                    seen_seq = max(seen_seq, m_seq)
                    yield _sse_frame(missed)
                    if missed.get("type") in {"workflow_completed", "workflow_cancelled", "workflow_failed"}:
                        return

        async for event in session_bus.subscribe(session.id):
            e_seq = int(event.get("seq", 0) or 0)
            if e_seq and e_seq <= seen_seq:
                continue
            if _matches_run(event):
                if e_seq:
                    seen_seq = e_seq
                yield _sse_frame(event)
                if event.get("type") in {"workflow_completed", "workflow_cancelled", "workflow_failed"}:
                    break

    return StreamingResponse(event_stream(), media_type="text/event-stream")
