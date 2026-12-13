"""Hierarchical sub-agent swarm management, budgets, and shared mailbox."""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from src.core.infra.session_bus import session_bus
from src.utils.logging import logger


class _Models(Protocol):
    def provider_for(self, role: str) -> str | None:
        """The provider chosen for ``role`` (manager, worker, vision), if any."""


class SwarmSession(Protocol):
    """What the swarm reads of a session. The real one lives in `core.session`, which imports this module."""

    @property
    def id(self) -> str:
        """The session's id."""

    @property
    def models(self) -> _Models:
        """The session's per-role model choices."""


class SpecialistRole(StrEnum):
    GENERAL = "general"
    PROFILER = "profiler"
    SQL_ANALYST = "sql_analyst"
    MODELER = "modeler"
    VISUALIZER = "visualizer"
    CRITIC = "critic"
    RESEARCHER = "researcher"


ROLE_INSTRUCTIONS: dict[SpecialistRole, str] = {
    SpecialistRole.GENERAL: "Investigate the assigned sub-goal thoroughly using verified execution output.",
    SpecialistRole.PROFILER: "Focus on schema grain, missingness, dirty join keys, outliers, and type anomalies.",
    SpecialistRole.SQL_ANALYST: "Prefer bounded SQL/DuckDB aggregations and join checks before loading full slices.",
    SpecialistRole.MODELER: "Validate train/test splits, guard against target leakage, and report cross-validated metrics.",
    SpecialistRole.VISUALIZER: "Produce clear, labelled Plotly or matplotlib charts with explicit axis titles.",
    SpecialistRole.CRITIC: "Stress-test headline claims with alternative statistical methods and sensitivity checks.",
    SpecialistRole.RESEARCHER: "Cross-reference attached reference documents and workspace schemas before computing.",
}


@dataclass(frozen=True)
class SubagentBudget:
    max_depth: int = 2
    max_children: int = 5
    max_iterations: int = 3
    max_tokens: int = 0
    wall_clock_s: float = 120.0


@dataclass
class MailboxMessage:
    id: str
    sender_id: str
    sender_role: str
    kind: str  # finding | artifact | hypothesis_update | warning
    content: str
    data: dict[str, Any] = field(default_factory=dict)
    run_id: str | None = None
    at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class AgentMailbox:
    """Thread-safe blackboard shared among a session's parent and sub-agents."""

    def __init__(self, max_messages: int = 500) -> None:
        self._messages: dict[str, list[MailboxMessage]] = {}
        self._lock = threading.Lock()
        self._max_messages = max_messages

    def post(
        self,
        session_id: str,
        *,
        sender_id: str,
        sender_role: str,
        kind: str,
        content: str,
        data: dict[str, Any] | None = None,
        run_id: str | None = None,
    ) -> MailboxMessage:
        msg = MailboxMessage(
            id=uuid.uuid4().hex[:12],
            sender_id=sender_id,
            sender_role=sender_role,
            kind=kind,
            content=content,
            data=dict(data or {}),
            run_id=run_id,
        )
        with self._lock:
            bucket = self._messages.setdefault(session_id, [])
            bucket.append(msg)
            if len(bucket) > self._max_messages:
                del bucket[: len(bucket) - self._max_messages]
        session_bus.publish(
            session_id,
            {"type": "mailbox_message", "session_id": session_id, "message": msg.to_dict()},
        )
        return msg

    def list(
        self,
        session_id: str,
        *,
        kind: str | None = None,
        run_id: str | None = None,
    ) -> list[MailboxMessage]:
        with self._lock:
            msgs = list(self._messages.get(session_id, ()))
        if kind:
            msgs = [m for m in msgs if m.kind == kind]
        if run_id is not None:
            msgs = [m for m in msgs if m.run_id == run_id]
        return msgs

    def clear(self, session_id: str) -> None:
        with self._lock:
            self._messages.pop(session_id, None)


@dataclass
class SubagentRecord:
    id: str
    session_id: str
    parent_id: str
    role: str
    goal: str
    depth: int = 1
    status: str = "running"  # running | completed | failed | cancelled
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    iterations: int = 0
    summary: str = ""
    error: str | None = None
    artifacts: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class SubagentManager:
    """Tracks hierarchical sub-agent execution, budgets, and consent coalescing."""

    def __init__(self) -> None:
        self._records: dict[str, dict[str, SubagentRecord]] = {}
        self._tasks: dict[str, dict[str, asyncio.Task[Any]]] = {}
        self._lock = threading.Lock()
        self._consent_locks: dict[tuple[str, str, str], asyncio.Lock] = {}
        self.mailbox = AgentMailbox()

    def consent_lock_for(self, session_id: str, category: str, subject: str) -> asyncio.Lock:
        """Serializes concurrent approval prompts from parallel branches for the same subject."""
        key = (session_id, category, subject)
        with self._lock:
            lock = self._consent_locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                self._consent_locks[key] = lock
            return lock

    @staticmethod
    def recommended_concurrency(session: SwarmSession, requested: int) -> int:
        """Caps parallel sub-agents to 1 when any active local model endpoint cannot co-reside."""
        if requested <= 1:
            return 1
        try:
            from src.core.embeddings import embedding_service
            from src.core.llm import llm_provider
            from src.core.llm.admission import endpoint_admission

            providers: set[str | None] = {
                session.models.provider_for("manager"),
                session.models.provider_for("worker"),
                session.models.provider_for("vision"),
            }
            resolved_embed = embedding_service.resolved_remote()
            if resolved_embed is not None:
                providers.add(resolved_embed[0])

            effective = requested
            for provider_name in providers:
                plan = llm_provider.resident_plan(provider_name)
                if plan is not None:
                    cap = endpoint_admission.capacity_for(provider_name, co_resident=plan.co_resident)
                    effective = min(effective, cap)
            return max(1, effective)
        except Exception as exc:
            # Fall back to the caller's requested concurrency when local-provider inspection fails.
            logger.debug("Could not inspect resident model concurrency; using requested bound", error=str(exc))
        return requested

    def register(
        self,
        *,
        session_id: str,
        agent_id: str,
        parent_id: str,
        role: SpecialistRole | str,
        goal: str,
        depth: int = 1,
        budget: SubagentBudget | None = None,
    ) -> SubagentRecord:
        limits = budget or SubagentBudget()
        if depth > limits.max_depth:
            raise ValueError(f"Sub-agent depth {depth} exceeds budget max_depth={limits.max_depth}")

        role_val = role.value if isinstance(role, SpecialistRole) else str(role)
        with self._lock:
            existing = self._records.setdefault(session_id, {})
            active = sum(1 for r in existing.values() if r.status == "running")
            if active >= limits.max_children:
                raise ValueError(f"Active sub-agents ({active}) reached budget max_children={limits.max_children}")
            record = SubagentRecord(
                id=agent_id,
                session_id=session_id,
                parent_id=parent_id,
                role=role_val,
                goal=goal,
                depth=depth,
            )
            existing[agent_id] = record

        session_bus.publish(
            session_id,
            {"type": "swarm_agent_started", "session_id": session_id, "agent": record.to_dict()},
        )
        return record

    def finish(
        self,
        session_id: str,
        agent_id: str,
        *,
        status: str,
        summary: str = "",
        error: str | None = None,
        iterations: int = 0,
        artifacts: list[dict[str, Any]] | None = None,
    ) -> SubagentRecord | None:
        with self._lock:
            record = self._records.get(session_id, {}).get(agent_id)
            if record is None:
                return None
            record.status = status
            record.finished_at = time.time()
            record.summary = summary
            record.error = error
            record.iterations = iterations
            if artifacts:
                record.artifacts.extend(artifacts)
            self._tasks.get(session_id, {}).pop(agent_id, None)

        session_bus.publish(
            session_id,
            {"type": "swarm_agent_finished", "session_id": session_id, "agent": record.to_dict()},
        )
        return record

    async def spawn(
        self,
        session: SwarmSession,
        *,
        role: SpecialistRole | str,
        goal: str,
        runner: Callable[[str, SpecialistRole, str], Awaitable[Any]],
        parent_id: str | None = None,
        depth: int = 1,
        budget: SubagentBudget | None = None,
    ) -> tuple[SubagentRecord, Any]:
        """Spawns and tracks a specialist sub-agent under ``budget``."""
        limits = budget or SubagentBudget()
        role_enum = (
            SpecialistRole(role)
            if isinstance(role, str) and role in SpecialistRole._value2member_map_
            else SpecialistRole.GENERAL
        )
        agent_id = f"{session.id}::sub:{role_enum.value}-{uuid.uuid4().hex[:8]}"
        record = self.register(
            session_id=session.id,
            agent_id=agent_id,
            parent_id=parent_id or session.id,
            role=role_enum,
            goal=goal,
            depth=depth,
            budget=limits,
        )

        async def _execute() -> Any:
            return await asyncio.wait_for(runner(agent_id, role_enum, goal), timeout=limits.wall_clock_s)

        task = asyncio.ensure_future(_execute())
        with self._lock:
            self._tasks.setdefault(session.id, {})[agent_id] = task

        try:
            result = await task
            if isinstance(result, Mapping):
                summary = str(result.get("summary") or result.get("answer") or result.get("output") or "")[:800]
                iterations = int(result.get("iterations") or 0)
                artifacts = list(result.get("artifacts") or [])
                raw_status = str(result.get("status") or "completed").strip().lower()
                err_msg = result.get("error")
            else:
                summary = str(getattr(result, "summary", "") or getattr(result, "answer", "") or result)[:800]
                iterations = int(getattr(result, "iterations", 0) or 0)
                artifacts = list(getattr(result, "artifacts", []) or [])
                raw_status = str(getattr(result, "status", "completed") or "completed").strip().lower()
                err_msg = getattr(result, "error", None)

            if raw_status in {"error", "failed", "cancelled"}:
                final_status = "failed" if raw_status == "error" else raw_status
                self.finish(
                    session.id,
                    agent_id,
                    status=final_status,
                    summary=summary,
                    error=str(err_msg or summary or f"Sub-agent returned status={raw_status}"),
                    iterations=iterations,
                    artifacts=artifacts,
                )
            else:
                self.finish(
                    session.id,
                    agent_id,
                    status="completed",
                    summary=summary,
                    iterations=iterations,
                    artifacts=artifacts,
                )
            return record, result
        except asyncio.CancelledError:
            self.finish(session.id, agent_id, status="cancelled", error="Cancelled")
            raise
        except Exception as exc:
            logger.warning("Specialist sub-agent failed", agent_id=agent_id, role=role_enum.value, error=str(exc))
            self.finish(session.id, agent_id, status="failed", error=str(exc))
            raise

    def tree(self, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            records = list(self._records.get(session_id, {}).values())
        return [r.to_dict() for r in records]

    def kill_tree(self, session_id: str, agent_id: str | None = None) -> int:
        cancelled = 0
        with self._lock:
            tasks = self._tasks.get(session_id, {})
            targets = [agent_id] if agent_id else list(tasks.keys())
            for aid in targets:
                task = tasks.get(aid)
                if task is not None and not task.done():
                    task.cancel()
                    cancelled += 1
        return cancelled

    def forget_session(self, session_id: str) -> None:
        self.kill_tree(session_id)
        self.mailbox.clear(session_id)
        with self._lock:
            self._records.pop(session_id, None)
            self._tasks.pop(session_id, None)
            stale_keys = [k for k in self._consent_locks if k[0] == session_id]
            for k in stale_keys:
                self._consent_locks.pop(k, None)


subagent_manager = SubagentManager()
