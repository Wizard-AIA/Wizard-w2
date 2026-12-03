"""Sandbox introspection and control."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException

from src.api.deps import get_session, require_api_key
from src.api.schemas import JobResponse, SandboxSelfTestResponse, VariablesResponse
from src.core.infra.queue import get_queue
from src.core.security.code_guard import is_safe_identifier
from src.core.security.sandbox import capability as sandbox_capability, selftest
from src.core.security.sandbox.status import confinement
from src.core.session import Session
from src.core.tools import runtime as runtime_backend


router = APIRouter(prefix="/api/sandbox", tags=["sandbox"], dependencies=[Depends(require_api_key)])
# Jobs are not sandbox-scoped, so they get their own prefix.
jobs_router = APIRouter(prefix="/api/jobs", tags=["jobs"], dependencies=[Depends(require_api_key)])


@router.get("/variables", response_model=VariablesResponse)
async def list_variables(session: Session = Depends(get_session)) -> VariablesResponse:
    """Variables currently live in this session's sandbox namespace."""
    variables = await asyncio.to_thread(session.executor.inspect_variables)
    return VariablesResponse(
        variables=variables,
        sandbox_available=(await asyncio.to_thread(confinement, runtime_backend.active_backend())).enforced,
    )


@router.get("/selftest", response_model=SandboxSelfTestResponse)
async def sandbox_selftest() -> SandboxSelfTestResponse:
    """Spawns a probe that tries to escape, and reports what stopped it.

    Deliberately an action rather than a reading. Everything else on this
    subject reports what was *configured*; this is the only thing that reports
    what the kernel actually did, which is the difference the milestone turns on.

    Off the event loop: it spawns a process and waits for it.
    """
    result = await asyncio.to_thread(selftest.run)
    return SandboxSelfTestResponse(**result.to_dict(), capability=sandbox_capability.detect().to_dict())


@router.post("/interrupt", dependencies=[Depends(require_api_key)])
async def interrupt(session: Session = Depends(get_session)) -> dict:
    """Signals the running cell without destroying the container."""
    interrupted = await asyncio.to_thread(session.executor.interrupt)
    return {"status": "interrupted" if interrupted else "nothing_running"}


@router.post("/variables/{name}/export", dependencies=[Depends(require_api_key)])
async def export_variable(name: str, session: Session = Depends(get_session)) -> dict:
    """Writes a sandbox variable to the session workspace as CSV."""
    # The name is interpolated into generated source, so it must be a bare
    # identifier. The previous version only applied os.path.basename, which does
    # not prevent quote-breaking.
    if not is_safe_identifier(name):
        raise HTTPException(status_code=400, detail="Variable names must be plain Python identifiers.")

    variables = await asyncio.to_thread(session.executor.inspect_variables)
    if name not in variables:
        raise HTTPException(status_code=404, detail=f"No variable named '{name}' in the sandbox.")

    # Where this runtime can actually write. A literal `/workspace` is only
    # right inside a container; on the local backend it names a directory that
    # does not exist, and pandas raises instead of exporting anything.
    target = runtime_backend.workspace_path(session.id, f"{name}.csv")
    export_code = (
        "import pandas as _pd\n"
        f"_value = {name}\n"
        f"_target = {target!r}\n"
        "if isinstance(_value, _pd.DataFrame):\n"
        "    _value.to_csv(_target, index=False)\n"
        "elif isinstance(_value, _pd.Series):\n"
        "    _value.to_frame().to_csv(_target, index=False)\n"
        "else:\n"
        "    _rows = list(_value) if isinstance(_value, (list, tuple, set)) else [_value]\n"
        "    _pd.DataFrame(_rows).to_csv(_target, index=False)\n"
        f"print('exported {name}.csv')\n"
    )

    result = await asyncio.to_thread(session.executor.execute, export_code, None)
    if not result.ok:
        raise HTTPException(status_code=400, detail=f"Export failed: {result.output[:400]}")
    return {"filename": f"{name}.csv"}


@jobs_router.get("/{job_id}", response_model=JobResponse)
async def get_job(job_id: str) -> JobResponse:
    job = get_queue().get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job id.")
    payload = job.to_dict()
    return JobResponse(
        id=payload["id"],
        kind=payload["kind"],
        status=payload["status"],
        progress=payload["progress"],
        message=payload["message"],
        error=payload["error"],
        result=payload["result"],
    )
