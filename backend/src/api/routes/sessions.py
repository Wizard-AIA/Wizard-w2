"""Session lifecycle."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response

from src.api.deps import SESSION_HEADER, get_session, require_api_key
from src.api.schemas import (
    ReportResponse,
    SessionExportResponse,
    SessionListItem,
    SessionListResponse,
    SessionResponse,
    WorkflowRunResponse,
)
from src.core.analysis.reports import ReportMode
from src.core.database import db_mgr
from src.core.reporting import reporting_engine
from src.core.session import Session, session_manager


router = APIRouter(prefix="/api", tags=["session"], dependencies=[Depends(require_api_key)])


@router.get("/sessions", response_model=SessionListResponse, dependencies=[Depends(require_api_key)])
async def list_sessions(limit: int = 50) -> SessionListResponse:
    """Lists durable registered sessions ordered by most recent activity."""
    rows = session_manager.list_sessions(limit=max(1, min(int(limit), 200)))
    return SessionListResponse(sessions=[SessionListItem(**row) for row in rows])


@router.get(
    "/sessions/{session_id}/export", response_model=SessionExportResponse, dependencies=[Depends(require_api_key)]
)
async def export_session_bundle(session_id: str) -> SessionExportResponse:
    """Exports a durable session snapshot, chat history, and workflow runs as JSON."""
    session = session_manager.resume(session_id)
    if session is None:
        raise HTTPException(
            status_code=404,
            detail="Session not found or expired. Create a new session and re-upload your data.",
        )
    messages = db_mgr.get_chat_messages(session.id, limit=500, include_meta=True)
    wf_rows = db_mgr.list_workflow_runs(session_id=session.id, limit=100)
    workflows = [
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
        for row in wf_rows
    ]
    return SessionExportResponse(
        session=SessionResponse(**session.describe()),
        messages=messages,
        workflows=workflows,
    )


@router.post("/sessions/{session_id}/resume", response_model=SessionResponse, dependencies=[Depends(require_api_key)])
async def resume_session(session_id: str, response: Response) -> SessionResponse:
    """Rehydrates a durable or runtime-evicted session without minting a new id."""
    session = session_manager.resume(session_id)
    if session is None:
        raise HTTPException(
            status_code=404,
            detail="Session not found or expired. Create a new session and re-upload your data.",
        )
    response.headers[SESSION_HEADER] = session.id
    return SessionResponse(**session.describe())


@router.post("/session", response_model=SessionResponse, dependencies=[Depends(require_api_key)])
async def create_session(response: Response) -> SessionResponse:
    session = session_manager.create()
    response.headers[SESSION_HEADER] = session.id
    return SessionResponse(**session.describe())


@router.get("/session", response_model=SessionResponse)
async def describe_session(response: Response, session: Session = Depends(get_session)) -> SessionResponse:
    """Returns the caller's session, creating one only if no id was sent."""
    response.headers[SESSION_HEADER] = session.id
    return SessionResponse(**session.describe())


@router.delete("/session", dependencies=[Depends(require_api_key)])
async def delete_session(session: Session = Depends(get_session)) -> dict:
    """Drops the session, its container and its persisted rows."""
    session_manager.drop(session.id)
    return {"message": "Session cleared.", "session_id": session.id}


@router.post("/session/reset", response_model=SessionResponse, dependencies=[Depends(require_api_key)])
async def reset_namespace(response: Response, session: Session = Depends(get_session)) -> SessionResponse:
    """Clears sandbox variables while keeping the loaded dataset."""
    session.executor.reset()
    response.headers[SESSION_HEADER] = session.id
    return SessionResponse(**session.describe())


@router.get("/report", response_model=ReportResponse)
async def generate_report(
    hours: int = 24, mode: ReportMode = "executive", session: Session = Depends(get_session)
) -> ReportResponse:
    """Evidence-backed summary of this session's analyses, in one of three modes."""
    payload = reporting_engine.summary_payload(
        timespan_seconds=max(1, hours) * 3600,
        session_id=session.id,
        mode=mode,
    )
    return ReportResponse(**payload)
