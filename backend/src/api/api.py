"""FastAPI application assembly."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from src.api.deps import client_ip, client_key, ip_rate_limiter, rate_limiter
from src.api.routes import (
    chat,
    connections,
    datasets,
    dlq,
    export,
    meta,
    sandbox,
    sessions,
    skills,
    workflows,
    workspace,
)
from src.config import settings
from src.core.embeddings import embedding_service
from src.core.infra.backup_scheduler import BackupScheduler
from src.core.infra.metrics import metrics
from src.core.infra.queue import get_queue
from src.core.llm import llm_provider
from src.core.session import session_manager
from src.core.tools import runtime as runtime_backend
from src.core.tools.host_runtime import host_runtime_pool
from src.core.tools.sandbox import sandbox_pool
from src.utils.hostinfo import host_info
from src.utils.logging import configure_logger, logger


configure_logger()

MAINTENANCE_INTERVAL_SECONDS = 300

# Paths whose cost justifies rate limiting. Read-only routes are excluded so a
# polling UI is never throttled.
# `/api/connections` is here because an import reads a remote table, which is at
# least as expensive as an upload -- and unlike an upload, the cost lands on
# somebody else's database too.
# `/api/models` covers starting/cancelling a multi-gigabyte download and
# deleting an installed model -- all three are cheap to fire off and expensive
# (disk, network, an irreversible delete) to actually happen repeatedly.
RATE_LIMITED_PREFIXES = ("/api/chat", "/api/datasets", "/api/connections", "/api/models")

#: File-upload routes stream straight to disk under their own byte ceiling
#: (MAX_UPLOAD_BYTES / CONTEXT_DOC_MAX_BYTES) rather than buffering a parsed
#: JSON object, so MAX_JSON_BODY_BYTES below does not apply to them.
JSON_BODY_LIMIT_EXEMPT_PREFIXES = ("/api/datasets", "/api/documents")

#: Methods a same-origin form or fetch can use to change state. GET is
#: excluded on purpose -- it must stay side-effect-free for this check to mean
#: anything.
MUTATING_METHODS = frozenset({"POST", "PUT", "DELETE", "PATCH"})


async def _maintenance_loop():
    """Periodically reaps idle sessions and finished jobs."""
    while True:
        try:
            await asyncio.sleep(MAINTENANCE_INTERVAL_SECONDS)
            reaped = await asyncio.to_thread(session_manager.reap_expired)
            pruned = get_queue().prune()
            if reaped or pruned:
                logger.info("Maintenance sweep", sessions_reaped=reaped, jobs_pruned=pruned)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.warning("Maintenance sweep failed", error=str(exc))


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    logger.info(
        "Starting Wizard backend",
        env=settings.ENV,
        provider=settings.API_PROVIDER,
        # Sized from the machine at boot, so the log is the record of what it
        # decided -- "why is it only using four threads" has an answer here.
        execution_backend=runtime_backend.active_backend(),
        profile=settings.system_profile,
        cores=host_info().cores,
        ram_gb=None if host_info().ram_gb is None else round(host_info().ram_gb, 1),
        inference_threads=settings.LLM_NUM_THREAD,
        sandbox_mem_limit=settings.SANDBOX_MEM_LIMIT,
        max_sessions=settings.SESSION_MAX_ACTIVE,
    )
    # Containers left behind by a previous process would otherwise accumulate.
    await asyncio.to_thread(sandbox_pool.prune_orphans)

    # Resolve the embedding encoder now, on a background thread, so no question
    # pays for a cold model load. Lazily, the first one did -- and the load
    # overran the request timeout, so a provider that embeds in 50ms once
    # resident was written off and retrieval silently degraded to lexical.
    if settings.EMBEDDINGS_WARM_ON_STARTUP:
        embedding_service.warm()

    # Same reasoning, for the manager and worker: resolve them now so the
    # first real question does not pay for a cold model load mid-answer.
    if settings.LLM_WARM_ON_STARTUP:
        llm_provider.warm()

    task = asyncio.ensure_future(_maintenance_loop())
    backups = BackupScheduler(
        backup_interval_hours=settings.BACKUP_INTERVAL_HOURS,
        checkpoint_interval_hours=settings.BACKUP_CHECKPOINT_INTERVAL_HOURS,
        max_retained=settings.BACKUP_RETAINED_COUNT,
    )
    if settings.BACKUPS_ENABLED:
        await backups.start()
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            _ = await task
        if settings.BACKUPS_ENABLED:
            await backups.stop()
        await get_queue().shutdown()
        await asyncio.to_thread(session_manager.shutdown)
        await asyncio.to_thread(sandbox_pool.shutdown)
        await asyncio.to_thread(host_runtime_pool.shutdown)
        logger.info("Wizard backend stopped")


app = FastAPI(
    title="Wizard w2",
    description="Local-first autonomous data analysis agent.",
    version=meta.API_VERSION,
    lifespan=lifespan,
)


@app.middleware("http")
async def record_http_metrics(request: Request, call_next):
    """Record bounded-cardinality request health metrics from the live path."""
    started = time.monotonic()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    except Exception as exc:
        metrics.record_error(type(exc).__name__)
        raise
    finally:
        # Starlette resolves ``route`` during dispatch. Before that (or for a
        # 404), use one bounded bucket rather than request URLs or query text.
        route = request.scope.get("route")
        endpoint = getattr(route, "path", None) or "unmatched"
        metrics.record_request(request.method, endpoint, status, time.monotonic() - started)


try:
    from src.core.infra.telemetry import setup_telemetry

    setup_telemetry(app)
except Exception as e:
    logger.warning("Failed to setup telemetry", error=str(e))


async def _reject_oversized_body(request: Request, limit: int) -> bool:
    """Reads the body in bounded chunks, caching it for the route handler.

    A ``Content-Length`` check alone only catches a client that reports its
    size honestly; chunked transfer or a lying header would still let the
    whole payload land in memory -- inside ``json.loads``, which needs the
    full body before it can parse anything -- before there was any chance to
    refuse it. Reading in chunks and stopping the moment the running total
    passes ``limit`` means at most one chunk over budget is ever resident.

    ``request._body`` is set on success so a later ``await request.json()``
    in the route handler reuses these bytes instead of trying to re-read an
    already-drained stream -- the same attribute Starlette's own
    ``Request.body()`` populates and checks before touching the stream again.
    """
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            return True
        chunks.append(chunk)
    request._body = b"".join(chunks)  # noqa: SLF001 -- Starlette's own caching contract
    return False


@app.middleware("http")
async def observability_and_limits(request: Request, call_next):
    """Logs each request, blocks cross-site form submissions, and rate-limits.

    When ``API_KEY`` is unset -- the default for a local-first install --
    mutating routes rely on CORS alone, and CORS does not stop a simple
    cross-site request: a plain HTML form on a page the user has open in
    another tab can still POST to this API, because a form submission is not
    subject to CORS's preflight check. A browser does attach an ``Origin``
    header to that request, though, so mutating requests carrying one that
    does not match an allowed origin are refused. A request with no ``Origin``
    at all -- a script, curl, the CLI -- is not this attack and is let
    through; ``API_KEY`` is the control for that case.
    """
    path = request.url.path

    if (
        request.method in MUTATING_METHODS
        and path.startswith("/api/")
        and not any(path.startswith(prefix) for prefix in JSON_BODY_LIMIT_EXEMPT_PREFIXES)
        and await _reject_oversized_body(request, settings.MAX_JSON_BODY_BYTES)
    ):
        logger.warning("Request body too large", path=path)
        return JSONResponse(
            status_code=413,
            content={
                "detail": f"Request body too large. Maximum is {settings.MAX_JSON_BODY_BYTES // (1024 * 1024)}MB."
            },
        )

    if not settings.API_KEY and request.method in MUTATING_METHODS and path.startswith("/api/"):
        origin = request.headers.get("origin")
        if origin and origin not in settings.cors_origins:
            logger.warning("Blocked cross-site request", path=path, origin=origin)
            return JSONResponse(
                status_code=403,
                content={"detail": "Cross-site request blocked. Set API_KEY to allow requests from other origins."},
            )

    if any(path.startswith(prefix) for prefix in RATE_LIMITED_PREFIXES) and request.method in {
        "POST",
        "PUT",
        "DELETE",
    }:
        # Both must pass: the composite key keeps sessions sharing an address
        # from colliding into one bucket, and the IP-only check keeps that
        # fairness from becoming an unbounded multiplier -- a session id is
        # client-supplied, so without a ceiling on the address too, minting a
        # fresh one per request would mint a fresh bucket per request.
        if not (rate_limiter.allow(client_key(request)) and ip_rate_limiter.allow(client_ip(request))):
            logger.warning("Rate limit exceeded", path=path, client=client_key(request))
            return JSONResponse(
                status_code=429,
                content={"detail": "Too many requests. Please wait a moment and try again."},
            )

    started = time.perf_counter()
    response = await call_next(request)
    duration = time.perf_counter() - started

    logger.info(
        "Request processed",
        method=request.method,
        path=path,
        status_code=response.status_code,
        duration_ms=round(duration * 1000, 2),
    )
    return response


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    # Credentials cannot be combined with a wildcard origin; the setting object
    # resolves the two together so the combination is never invalid.
    allow_credentials=settings.cors_allow_credentials,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
    allow_headers=["*"],
    expose_headers=["X-Session-Id", "X-Session-Token", "X-Arrow-Total-Rows", "X-Arrow-Offset"],
)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(status_code=422, content={"detail": exc.errors()})


app.include_router(meta.router)
app.include_router(sessions.router)
app.include_router(datasets.router)
app.include_router(connections.router)
app.include_router(workspace.router)
app.include_router(skills.router)
app.include_router(sandbox.router)
app.include_router(sandbox.jobs_router)
app.include_router(chat.router)
app.include_router(dlq.router)
app.include_router(export.router)
app.include_router(workflows.router)


__all__ = ["app"]
