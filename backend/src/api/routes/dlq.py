"""Dead-letter queue inspection and replay endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from src.api.deps import require_api_key, require_unhosted
from src.core.database import db_mgr
from src.core.infra.queue import get_queue


router = APIRouter(prefix="/api/dlq", tags=["dlq"], dependencies=[Depends(require_api_key), Depends(require_unhosted)])


@router.get("")
async def list_dead_letters(limit: int = 50):
    """List unresolved dead-letter entries."""
    return db_mgr.get_dead_letters(limit=limit)


@router.post("/{job_id}/replay")
async def replay_dead_letter(job_id: str):
    """Resubmit a dead-letter job and mark it replayed once queued."""
    match = db_mgr.get_dead_letter(job_id)
    if match is None:
        raise HTTPException(status_code=404, detail="Dead-letter entry not found")

    queue = get_queue()
    try:
        replayed_job = queue.replay_dead_letter(job_id, match)
    except LookupError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    db_mgr.mark_dlq_replayed(job_id)
    return {"status": "replayed", "job_id": job_id, "replay_job_id": replayed_job.id}


@router.delete("/{job_id}")
async def delete_dead_letter(job_id: str):
    """Permanently remove a dead-letter entry."""
    if not db_mgr.delete_dead_letter(job_id):
        raise HTTPException(status_code=404, detail="Dead-letter entry not found")
    return {"status": "deleted", "job_id": job_id}
