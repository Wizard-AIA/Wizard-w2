"""Autonomous workflow DAGs, sub-agent swarm inspection, and federated SQL routes."""

from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse

from src.api.deps import get_session, require_api_key
from src.api.schemas import (
    SQLQueryRequest,
    SQLQueryResponse,
    SwarmTreeResponse,
    WorkflowCreateRequest,
    WorkflowListResponse,
    WorkflowRunResponse,
)
from src.core.agent.swarm import subagent_manager
from src.core.infra.session_bus import session_bus
from src.core.session import Session
from src.core.tools.sql_tool import ReadOnlySQLError, run_read_only_sql
from src.core.workflows import build_autonomous_dag, workflow_engine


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
        )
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


@router.get("/{run_id}/events")
async def stream_workflow_events(run_id: str, session: Session = Depends(get_session)) -> StreamingResponse:
    run = workflow_engine.get_run(run_id)
    if run is None or run.session_id != session.id:
        raise HTTPException(status_code=404, detail="Workflow run not found.")

    async def event_stream():
        yield f"data: {json.dumps({'type': 'workflow_snapshot', 'run': run.to_dict()})}\n\n"
        async for event in session_bus.subscribe(session.id):
            if event.get("run_id") == run_id or (event.get("run") or {}).get("id") == run_id:
                yield f"data: {json.dumps(event)}\n\n"
                if event.get("type") in {"workflow_completed", "workflow_cancelled"}:
                    break

    return StreamingResponse(event_stream(), media_type="text/event-stream")
