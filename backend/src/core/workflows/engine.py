"""Durable, resumable DAG workflow engine for autonomous data analysis."""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from src.config import settings
from src.core.agent.consent import consent_broker
from src.core.agent.dag import DAGNode, EdgePredicate, ExecutionDAG, NodeStatus
from src.core.agent.events import Emitter, EventType, emit
from src.core.agent.swarm import SpecialistRole, subagent_manager
from src.core.data_mode import session_requires_redaction, should_redact
from src.core.database import db_mgr
from src.core.execution_output import model_safe_execution_output
from src.core.infra.session_bus import session_bus
from src.utils.logging import logger


if TYPE_CHECKING:
    from src.core.session import Session


class WorkflowStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class WorkflowRun:
    id: str
    session_id: str
    name: str
    goal: str
    dag: ExecutionDAG
    status: WorkflowStatus = WorkflowStatus.PENDING
    data_mode: str = "local-only"
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "session_id": self.session_id,
            "name": self.name,
            "goal": self.goal,
            "status": self.status.value,
            "data_mode": self.data_mode,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "dag": self.dag.to_dict(),
        }


NodeHandler = Callable[["WorkflowRun", DAGNode, "Session"], Awaitable[Any]]


def _grant_key(run_id: str, subject: str) -> str:
    """The permission subject for one run's approval.

    Grants last as long as the session, so a bare subject would let one approval
    pass the same step in every later workflow without asking.
    """
    return f"{run_id}:{subject}"


def build_autonomous_dag(
    goal: str,
    *,
    steps: list[dict[str, Any]] | None = None,
    require_approval: bool = False,
) -> ExecutionDAG:
    """Constructs a structured multi-stage analytical DAG for a high-level goal."""
    dag = ExecutionDAG()
    if steps:
        node_ids = [str(item.get("id") or f"step_{idx + 1}") for idx, item in enumerate(steps)]
        if len(node_ids) != len(set(node_ids)):
            duplicate_ids = sorted({node_id for node_id in node_ids if node_ids.count(node_id) > 1})
            raise ValueError(f"Workflow step IDs must be unique; duplicate IDs: {', '.join(duplicate_ids)}")
        for idx, item in enumerate(steps):
            node = DAGNode(
                id=str(item.get("id") or f"step_{idx + 1}"),
                name=str(item.get("name") or f"Step {idx + 1}"),
                action=str(item.get("action") or "analyze"),
                payload=dict(item.get("payload") or {}),
                max_retries=int(item.get("max_retries", 0) or 0),
                timeout_s=float(item.get("timeout_s", 0.0) or 0.0),
                depends_on_mode=str(item.get("depends_on_mode") or "all"),
            )
            dag.add_node(node)
        for idx, item in enumerate(steps):
            target_id = str(item.get("id") or f"step_{idx + 1}")
            for dep in item.get("depends_on") or []:
                if isinstance(dep, dict):
                    src = str(dep["source_id"])
                    pred = EdgePredicate.from_dict(dep["predicate"]) if "predicate" in dep else None
                    dag.add_edge(src, target_id, predicate=pred)
                else:
                    dag.add_edge(str(dep), target_id)
        return dag

    if require_approval:
        dag.add_node(
            DAGNode(
                id="approve",
                name="Approve execution plan",
                action="gate",
                payload={
                    "category": "tool_use",
                    "subject": "workflow_execution",
                    "detail": f"Run workflow for: {goal}",
                },
            )
        )

    dag.add_node(
        DAGNode(
            id="profile",
            name="Profile data & schemas",
            action="subagent",
            payload={"role": SpecialistRole.PROFILER.value, "goal": f"Profile available tables and risks for: {goal}"},
        )
    )
    if require_approval:
        dag.add_edge("approve", "profile")

    dag.add_node(
        DAGNode(
            id="investigate",
            name="Primary quantitative analysis",
            action="analyze",
            payload={"instruction": goal, "mode": "auto"},
            max_retries=1,
        )
    )
    dag.add_node(
        DAGNode(
            id="critic",
            name="Adversarial verification",
            action="subagent",
            payload={"role": SpecialistRole.CRITIC.value, "goal": f"Cross-check findings and caveats for: {goal}"},
        )
    )
    dag.add_node(
        DAGNode(
            id="synthesize",
            name="Synthesize final report",
            action="synthesize",
            payload={"goal": goal},
        )
    )
    dag.add_edge("profile", "investigate")
    dag.add_edge("investigate", "critic", predicate=EdgePredicate(kind="on_status", value="completed"))
    dag.add_edge("investigate", "synthesize")
    dag.add_edge("critic", "synthesize", predicate=EdgePredicate(kind="always"))
    return dag


def _evidence(session: Session, result: Any) -> str:
    """An upstream result as it may be written into a subagent's instruction.

    The instruction reaches the planner and the coder, so one destination that
    must not see rows decides for both. Rows from a connection belong to no
    loaded dataset, which is why only an SQL step's summary goes then.
    """
    providers = (session.models.manager_provider, session.models.worker_provider)
    from_connection = isinstance(result, dict) and str(result.get("source", "")).startswith("connection:")
    redact = any(
        session_requires_redaction(session, provider)
        or (
            from_connection
            and should_redact(session.data_mode, session.data_policy, settings.resolve_provider(provider))
        )
        for provider in providers
    )
    if not redact:
        return str(result)[:400]
    if isinstance(result, dict) and "rows" in result:
        return str(result.get("summary") or "")[:400]
    text = next(
        (str(result[key]) for key in ("summary", "output", "answer") if isinstance(result, dict) and result.get(key)),
        "",
    )
    if not text:
        return "completed; details withheld under schema-only policy."
    frames = [handle.df for handle in session.datasets.values()]
    return model_safe_execution_output(text, frames)[:400]


class WorkflowEngine:
    """Durable async DAG scheduler with SQLite checkpoints, retries, and pause/resume."""

    def __init__(self) -> None:
        self._runs: dict[str, WorkflowRun] = {}
        self._active_tasks: dict[str, asyncio.Task[WorkflowRun]] = {}
        self._pause_flags: set[str] = set()
        self._cancel_flags: set[str] = set()
        self._lock = threading.Lock()
        self._handlers: dict[str, NodeHandler] = {}
        self._register_default_handlers()

    def register_handler(self, action: str, handler: NodeHandler) -> None:
        self._handlers[action] = handler

    def _register_default_handlers(self) -> None:
        self._handlers["code"] = self._handle_code
        self._handlers["sql"] = self._handle_sql
        self._handlers["analyze"] = self._handle_analyze
        self._handlers["subagent"] = self._handle_subagent
        self._handlers["gate"] = self._handle_gate
        self._handlers["synthesize"] = self._handle_synthesize

    def _persist(self, run: WorkflowRun) -> None:
        run.updated_at = time.time()
        nodes_payload = [
            {
                "node_id": node.id,
                "name": node.name,
                "action": node.action,
                "status": node.status.value,
                "attempt": node.retries,
                "result": node.result,
                "error": node.error,
                "started_at": node.started_at,
                "finished_at": node.finished_at,
            }
            for node in run.dag.nodes.values()
        ]
        db_mgr.save_workflow_checkpoint(
            run_id=run.id,
            session_id=run.session_id,
            name=run.name,
            goal=run.goal,
            status=run.status.value,
            data_mode=run.data_mode,
            spec=run.dag.to_dict(),
            error=run.error,
            created_at=run.created_at,
            updated_at=run.updated_at,
            nodes=nodes_payload,
        )

    def create_run(
        self,
        session: Session,
        *,
        name: str,
        goal: str,
        dag: ExecutionDAG,
    ) -> WorkflowRun:
        run = WorkflowRun(
            id=f"wf-{uuid.uuid4().hex[:12]}",
            session_id=session.id,
            name=name,
            goal=goal,
            dag=dag,
            status=WorkflowStatus.PENDING,
            data_mode=session.data_mode,
        )
        with self._lock:
            self._runs[run.id] = run
        self._persist(run)
        session_bus.publish(session.id, {"type": "workflow_created", "run": run.to_dict()})
        return run

    def get_run(self, run_id: str) -> WorkflowRun | None:
        with self._lock:
            run = self._runs.get(run_id)
        if run is not None:
            return run
        stored = db_mgr.get_workflow_run(run_id)
        if stored is None:
            return None
        restored = WorkflowRun(
            id=stored["id"],
            session_id=stored["session_id"],
            name=stored["name"],
            goal=stored["goal"],
            dag=ExecutionDAG.from_dict(stored["spec"]),
            status=WorkflowStatus(stored["status"]),
            data_mode=stored["data_mode"],
            error=stored["error"],
            created_at=stored["created_at"],
            updated_at=stored["updated_at"],
        )
        with self._lock:
            self._runs[run_id] = restored
        return restored

    def list_runs(self, session_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        return db_mgr.list_workflow_runs(session_id=session_id, limit=limit)

    def pause_run(self, run_id: str) -> bool:
        run = self.get_run(run_id)
        if run is None or run.status not in {WorkflowStatus.PENDING, WorkflowStatus.RUNNING}:
            return False
        with self._lock:
            self._pause_flags.add(run_id)
        run.status = WorkflowStatus.PAUSED
        self._persist(run)
        session_bus.publish(run.session_id, {"type": "workflow_paused", "run_id": run_id})
        return True

    def cancel_run(self, run_id: str) -> bool:
        run = self.get_run(run_id)
        if run is None or run.status in {WorkflowStatus.COMPLETED, WorkflowStatus.FAILED, WorkflowStatus.CANCELLED}:
            return False
        with self._lock:
            self._cancel_flags.add(run_id)
            task = self._active_tasks.get(run_id)
        if task is not None and not task.done():
            task.cancel()
        run.status = WorkflowStatus.CANCELLED
        self._persist(run)
        session_bus.publish(run.session_id, {"type": "workflow_cancelled", "run_id": run_id})
        return True

    def start_background(
        self,
        run_id: str,
        session: Session,
        *,
        emitter: Emitter | None = None,
        max_concurrency: int = 4,
    ) -> asyncio.Task[WorkflowRun]:
        with self._lock:
            existing = self._active_tasks.get(run_id)
            if existing is not None and not existing.done():
                raise RuntimeError(f"Workflow run {run_id!r} is already running.")
            task = asyncio.ensure_future(
                self.execute_run(run_id, session, emitter=emitter, max_concurrency=max_concurrency)
            )
            self._active_tasks[run_id] = task
            return task

    async def execute_run(
        self,
        run_id: str,
        session: Session,
        *,
        emitter: Emitter | None = None,
        max_concurrency: int = 4,
    ) -> WorkflowRun:
        run = self.get_run(run_id)
        if run is None:
            raise KeyError(f"Unknown workflow run: {run_id}")

        current_task = asyncio.current_task()
        with self._lock:
            active = self._active_tasks.get(run_id)
            if active is not None and active is not current_task and not active.done():
                raise RuntimeError(f"Workflow run {run_id!r} is already active.")
            if current_task is not None:
                self._active_tasks[run_id] = current_task
            self._pause_flags.discard(run_id)
            self._cancel_flags.discard(run_id)

        run.status = WorkflowStatus.RUNNING
        run.error = None
        for node in run.dag.nodes.values():
            if node.status == NodeStatus.PAUSED:
                node.status = NodeStatus.PENDING
            elif node.status == NodeStatus.RUNNING:
                node.status = NodeStatus.FAILED
                node.error = node.error or "Interrupted before commit."
                node.finished_at = node.finished_at or time.time()
        self._persist(run)
        session_bus.publish(session.id, {"type": "workflow_started", "run_id": run.id, "goal": run.goal})

        effective_conc = subagent_manager.recommended_concurrency(session, max(1, max_concurrency))
        sem = asyncio.Semaphore(effective_conc)

        try:
            while not run.dag.is_finished():
                with self._lock:
                    if run_id in self._cancel_flags:
                        run.status = WorkflowStatus.CANCELLED
                        self._persist(run)
                        return run
                    if run_id in self._pause_flags:
                        run.status = WorkflowStatus.PAUSED
                        self._persist(run)
                        return run

                skipped = run.dag.mark_unreachable_skipped()
                if skipped:
                    self._persist(run)

                ready = run.dag.get_ready_nodes()
                if not ready:
                    if run.dag.is_finished():
                        break
                    if any(n.status == NodeStatus.PAUSED for n in run.dag.nodes.values()):
                        run.status = WorkflowStatus.PAUSED
                        self._persist(run)
                        session_bus.publish(session.id, {"type": "workflow_paused", "run_id": run.id})
                        return run
                    run.status = WorkflowStatus.FAILED
                    run.error = "Workflow stalled with unsatisfied dependencies."
                    self._persist(run)
                    return run

                await asyncio.gather(*(self._run_node(run, node, session, sem, emitter) for node in ready))

                with self._lock:
                    if run_id in self._cancel_flags:
                        run.status = WorkflowStatus.CANCELLED
                        self._persist(run)
                        session_bus.publish(session.id, {"type": "workflow_cancelled", "run_id": run.id})
                        return run
                    if run_id in self._pause_flags:
                        run.status = WorkflowStatus.PAUSED
                        self._persist(run)
                        session_bus.publish(session.id, {"type": "workflow_paused", "run_id": run.id})
                        return run

                if any(n.status == NodeStatus.PAUSED for n in run.dag.nodes.values()):
                    run.status = WorkflowStatus.PAUSED
                    self._persist(run)
                    session_bus.publish(session.id, {"type": "workflow_paused", "run_id": run.id})
                    return run

            with self._lock:
                if run_id in self._cancel_flags:
                    run.status = WorkflowStatus.CANCELLED
                    self._persist(run)
                    return run
                if run_id in self._pause_flags:
                    run.status = WorkflowStatus.PAUSED
                    self._persist(run)
                    return run

            failed_nodes = [n for n in run.dag.nodes.values() if n.status == NodeStatus.FAILED]
            run.status = WorkflowStatus.FAILED if failed_nodes else WorkflowStatus.COMPLETED
            if failed_nodes:
                run.error = (
                    "; ".join(f"{n.id}: {n.error}" for n in failed_nodes if n.error) or "One or more nodes failed."
                )
            self._persist(run)
            session_bus.publish(
                session.id,
                {"type": "workflow_completed", "run_id": run.id, "status": run.status.value, "error": run.error},
            )
            return run
        except asyncio.CancelledError:
            run.status = WorkflowStatus.CANCELLED
            self._persist(run)
            session_bus.publish(session.id, {"type": "workflow_cancelled", "run_id": run.id})
            raise
        finally:
            with self._lock:
                if self._active_tasks.get(run_id) is current_task:
                    self._active_tasks.pop(run_id, None)

    async def _run_node(
        self,
        run: WorkflowRun,
        node: DAGNode,
        session: Session,
        sem: asyncio.Semaphore,
        emitter: Emitter | None,
    ) -> None:
        handler = self._handlers.get(node.action)
        if handler is None:
            node.status = NodeStatus.FAILED
            node.error = f"Unsupported workflow action: {node.action!r}"
            node.finished_at = time.time()
            self._persist(run)
            return

        async with sem:
            node.status = NodeStatus.RUNNING
            node.started_at = node.started_at or time.time()
            node.error = None
            self._persist(run)
            session_bus.publish(
                session.id,
                {
                    "type": "workflow_node_started",
                    "run_id": run.id,
                    "node_id": node.id,
                    "name": node.name,
                    "action": node.action,
                },
            )
            await emit(emitter, EventType.STATUS, content=f"Workflow step: {node.name}")

            while True:
                try:
                    coro = handler(run, node, session)
                    result = await (asyncio.wait_for(coro, timeout=node.timeout_s) if node.timeout_s > 0 else coro)
                    if isinstance(result, dict) and result.get("_pause_workflow"):
                        node.status = NodeStatus.PAUSED
                        node.result = result
                        self._persist(run)
                        return
                    node.result = result
                    node.status = NodeStatus.COMPLETED
                    node.finished_at = time.time()
                    self._persist(run)
                    session_bus.publish(
                        session.id,
                        {
                            "type": "workflow_node_completed",
                            "run_id": run.id,
                            "node_id": node.id,
                            "status": node.status.value,
                        },
                    )
                    return
                except asyncio.CancelledError:
                    node.status = NodeStatus.FAILED
                    node.error = "Cancelled"
                    node.finished_at = time.time()
                    self._persist(run)
                    raise
                except Exception as exc:
                    if node.retries < node.max_retries:
                        node.retries += 1
                        logger.warning(
                            "Retrying workflow node",
                            run_id=run.id,
                            node_id=node.id,
                            attempt=node.retries,
                            error=str(exc),
                        )
                        self._persist(run)
                        continue
                    node.status = NodeStatus.FAILED
                    node.error = str(exc)
                    node.finished_at = time.time()
                    self._persist(run)
                    session_bus.publish(
                        session.id,
                        {
                            "type": "workflow_node_failed",
                            "run_id": run.id,
                            "node_id": node.id,
                            "error": node.error,
                        },
                    )
                    return

    # ------------------------------------------------------------------ #
    # Default Node Action Handlers
    # ------------------------------------------------------------------ #
    @staticmethod
    async def _handle_code(run: WorkflowRun, node: DAGNode, session: Session) -> dict[str, Any]:
        code = str(node.payload.get("code") or "")
        if not code.strip():
            raise ValueError("Workflow 'code' node requires non-empty 'code' payload.")
        result = await asyncio.to_thread(
            session.executor.execute,
            code,
            session.df,
            None,
            session.tables,
            session.permissions.extra_roots,
        )
        if result.blocked or not result.ok:
            raise RuntimeError(result.output)
        subagent_manager.mailbox.post(
            session.id,
            sender_id=node.id,
            sender_role="workflow_code",
            kind="finding",
            content=result.output[:600],
            data={"node_id": node.id},
            run_id=run.id,
        )
        return {"output": result.output, "image": result.image, "sandboxed": result.sandboxed}

    @staticmethod
    async def _handle_sql(run: WorkflowRun, node: DAGNode, session: Session) -> dict[str, Any]:
        from src.core.tools.sql_tool import run_read_only_sql

        query = str(node.payload.get("query") or "")
        connection_id = node.payload.get("connection_id")
        limit = int(node.payload.get("limit", 1000) or 1000)
        res = await asyncio.to_thread(
            run_read_only_sql,
            session=session,
            query=query,
            connection_id=connection_id,
            limit=limit,
        )
        subagent_manager.mailbox.post(
            session.id,
            sender_id=node.id,
            sender_role="sql_analyst",
            kind="finding",
            content=res.summary,
            data={"columns": res.columns, "rows": res.row_count, "table_key": res.table_key},
            run_id=run.id,
        )
        return res.to_dict()

    @staticmethod
    async def _handle_analyze(run: WorkflowRun, node: DAGNode, session: Session) -> dict[str, Any]:
        from src.core.agent.events import EventCollector
        from src.core.agent.orchestrator import orchestrator

        instruction = str(node.payload.get("instruction") or run.goal)
        mode = str(node.payload.get("mode") or "auto")
        approved_plan = str(node.payload["approved_plan"]) if node.payload.get("approved_plan") else None
        approved_search = str(node.payload["approved_search"]) if node.payload.get("approved_search") else None

        consent: dict[str, Any] = {}
        prior = node.result if isinstance(node.result, dict) and node.result.get("_pause_workflow") else None
        if prior is not None:
            category = str(prior.get("category") or "tool_use")
            subject = str(prior.get("subject") or f"analysis_approval:{node.id}")
            grant = str(prior.get("grant") or _grant_key(run.id, subject))
            tool = str(prior.get("tool") or "execute_plan")
            search_query = str(prior.get("query") or "")
            pending_plan = prior.get("pending_plan") or approved_plan or session.task.pending_plan

            if tool == "web_search":
                approved = (
                    session.permissions.granted("network", search_query)
                    or session.permissions.granted(category, grant)
                    or session.permissions.ruling_for("network") == "allow"
                )
                if not approved:
                    return prior
                approved_search = search_query or None
                # Handed to this turn only: a session grant would let a later run
                # repeat the search without asking.
                if approved_search:
                    consent = {"consented": frozenset({("network", approved_search)})}
                approved_plan = None
            else:
                # A plan the user asked to review is not covered by the
                # permission profile; only an explicit decision releases it.
                approved = session.permissions.granted(category, grant) or bool(node.payload.get("approved_plan"))
                if not approved:
                    return prior
                if not pending_plan:
                    raise RuntimeError(f"Approved analyze node '{node.id}' has no pending plan to resume.")
                approved_plan = str(pending_plan)
                if session.task.pending_plan == approved_plan:
                    session.task.pending_plan = None
                mode = "auto" if mode == "planning" else mode

        collector = EventCollector()
        res = await orchestrator.run(
            session=session,
            instruction=instruction,
            mode=mode,
            emitter=collector,
            approved_plan=approved_plan,
            approved_search=approved_search,
            **consent,
        )
        if res.status in {"error", "failed"}:
            raise RuntimeError(res.answer or f"Analysis ended with status={res.status}")
        if res.status == "awaiting_approval":
            pending = dict(res.pending_approval or {})
            tool = str(pending.get("tool") or "execute_plan")
            subject = f"analysis_approval:{node.id}"
            category = "network" if tool == "web_search" else "tool_use"
            return {
                "_pause_workflow": True,
                "category": category,
                "subject": subject,
                "grant": _grant_key(run.id, subject),
                "tool": tool,
                "query": str(pending.get("query") or ""),
                "pending_plan": str(pending.get("plan") or res.plan or ""),
                "detail": res.answer or str(pending.get("prompt") or "Approval required to continue analysis."),
            }
        subagent_manager.mailbox.post(
            session.id,
            sender_id=node.id,
            sender_role="orchestrator",
            kind="finding",
            content=res.answer[:800],
            data={"status": res.status, "iterations": res.iterations},
            run_id=run.id,
        )
        return res.to_dict()

    @staticmethod
    async def _handle_subagent(run: WorkflowRun, node: DAGNode, session: Session) -> dict[str, Any]:
        from src.core.agent.events import EventCollector
        from src.core.agent.orchestrator import orchestrator
        from src.core.agent.swarm import ROLE_INSTRUCTIONS

        role_name = str(node.payload.get("role") or SpecialistRole.GENERAL.value)
        role = SpecialistRole(role_name) if role_name in SpecialistRole._value2member_map_ else SpecialistRole.GENERAL
        goal = str(node.payload.get("goal") or run.goal)

        upstream_evidence = [
            f"[{edge.source_id}] {_evidence(session, run.dag.nodes[edge.source_id].result)}"
            for edge in run.dag.incoming_edges(node.id)
            if run.dag.nodes[edge.source_id].status == NodeStatus.COMPLETED
            and run.dag.nodes[edge.source_id].result is not None
        ]

        async def _runner(agent_id: str, specialist: SpecialistRole, subgoal: str) -> dict[str, Any]:
            if session.df is None:
                msg = f"[{specialist.value}] No dataset loaded; skipped computation for '{subgoal}'."
                subagent_manager.mailbox.post(
                    session.id,
                    sender_id=agent_id,
                    sender_role=specialist.value,
                    kind="warning",
                    content=msg,
                    run_id=run.id,
                )
                return {"summary": msg, "iterations": 0, "artifacts": [], "status": "completed"}

            child = session.subagent(agent_id)
            await session.prepare_subagent_workspace(child.id)
            try:
                collector = EventCollector()
                evidence_block = (
                    "\nUpstream committed findings:\n" + "\n".join(upstream_evidence) if upstream_evidence else ""
                )
                prompt = (
                    f"[Specialist Role: {specialist.value}] {ROLE_INSTRUCTIONS[specialist]}\n"
                    f"Task: {subgoal}{evidence_block}"
                )
                res = await orchestrator.run(
                    session=child,  # type: ignore[arg-type]
                    instruction=prompt,
                    mode="fast",
                    emitter=collector,
                )
                if res.status in {"error", "failed"}:
                    raise RuntimeError(res.answer or f"Subagent failed with status={res.status}")
                subagent_manager.mailbox.post(
                    session.id,
                    sender_id=agent_id,
                    sender_role=specialist.value,
                    kind="finding",
                    content=(res.answer or res.output or "")[:800],
                    data={"status": res.status},
                    run_id=run.id,
                )
                return {
                    "summary": res.answer or res.output,
                    "iterations": res.iterations,
                    "artifacts": res.artifacts,
                    "status": res.status,
                }
            finally:
                session.dispose_subagent(child.id)

        _record, out = await subagent_manager.spawn(session, role=role, goal=goal, runner=_runner)
        return out

    @staticmethod
    async def _handle_gate(run: WorkflowRun, node: DAGNode, session: Session) -> dict[str, Any]:
        from src.config import settings
        from src.core.agent.consent import ConsentRequest

        category = str(node.payload.get("category") or "tool_use")
        subject = str(node.payload.get("subject") or node.id)
        grant = _grant_key(run.id, subject)
        detail = str(node.payload.get("detail") or f"Approve workflow step {node.name}")
        if session.permissions.granted(category, grant):
            return {"approved": True, "subject": subject}

        if node.payload.get("interactive"):
            lock = subagent_manager.consent_lock_for(session.id, category, grant)
            async with lock:
                if session.permissions.granted(category, grant):
                    return {"approved": True, "subject": subject}
                decision = await consent_broker.ask(
                    session.id,
                    ConsentRequest(category=category, subject=subject, prompt=detail, detail=detail),
                    None,
                    timeout=float(getattr(settings, "CONSENT_TIMEOUT_SECONDS", 120.0)),
                )
            if not decision.approved:
                raise PermissionError(decision.reason or f"Gate '{node.id}' denied.")
            session.permissions.grant(category, grant)
            return {"approved": True, "subject": subject}

        # Non-interactive gate pauses workflow cleanly until API/CLI calls /resume or grants consent.
        return {"_pause_workflow": True, "category": category, "subject": subject, "grant": grant, "detail": detail}

    @staticmethod
    async def _handle_synthesize(run: WorkflowRun, node: DAGNode, session: Session) -> dict[str, Any]:
        mailbox_findings = subagent_manager.mailbox.list(session.id, run_id=run.id)
        upstream_results: list[dict[str, Any]] = []
        for edge in run.dag.incoming_edges(node.id):
            src_node = run.dag.nodes[edge.source_id]
            if src_node.status == NodeStatus.COMPLETED:
                upstream_results.append({"node_id": src_node.id, "action": src_node.action, "result": src_node.result})

        summary_lines = [m.content for m in mailbox_findings[-10:] if m.content]
        if not summary_lines:
            summary_lines = [
                f"{item['node_id']}: {str(item['result'])[:600]}"
                for item in upstream_results
                if item.get("result") is not None
            ]
        return {
            "goal": node.payload.get("goal") or run.goal,
            "upstream_count": len(upstream_results),
            "upstream": upstream_results,
            "findings": summary_lines,
        }


workflow_engine = WorkflowEngine()
