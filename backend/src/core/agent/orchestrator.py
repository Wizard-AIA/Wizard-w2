"""The analysis loop.

This is an observe -> decide -> act agent, not a pipeline. Each iteration the
manager sees what has actually been run and what it produced, and chooses the
next move; the loop ends when the agent says it can answer, or when its budget
runs out.

    orient  ->  [approval gate]  ->  loop  ->  verify  ->  answer
                                      |
                       inspect / code+execute / consult / reflect
                                      |
                                 (correct on failure)

Why not the previous shape
--------------------------
It used to fix a plan before touching the data, then execute it step by step,
feeding 200 characters of each step's output into the next. That cannot recover
when the data contradicts the plan -- which is the ordinary case for a real
question, where you learn the join key is dirty or the status column has four
spellings only after you look. `DABstep <https://arxiv.org/abs/2506.23719>`_
measures this directly: its hard tasks need six or more dependent steps, the
best model scores 14.55% on them against 76.39% on single-step ones, and the
largest error category is planning -- agents "missed necessary intermediate
calculations" or "hallucinate incorrect analysis plans" precisely because the
plan was committed before the evidence existed.

Sizing
------
Every iteration costs a manager round-trip, so the budget comes from
``settings.budget_for(mode, parameter_size)``. A 1.5B local model gets four
iterations, no reflection and no verification pass; a frontier model gets
twenty-four. Same code, three shapes.

Fixes carried in from the earlier audit, still load-bearing
-----------------------------------------------------------
* ``error`` is cleared on a successful execution, so the semantic cache and the
  trajectory memory are written after a self-heal -- the exact situation they
  exist to capture.
* Guard verdicts distinguish "malformed code" (retry) from "policy violation"
  (stop), rather than terminating the run as ``completed`` in both cases.
* The Council and the vision model are awaited concurrently and are individually
  optional, rather than serialising extra LLM calls into every response.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import posixpath
import re
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, cast

from src.config import TierBudget, settings
from src.core.agent import export
from src.core.agent.actions import ActionKind, Decision, Investigation, Step, parse_decision
from src.core.agent.consent import ConsentRequest, consent_broker
from src.core.agent.conversation import (
    NEEDS_DATA_REPLY,
    EscalationGate,
    create_conversation_prompt,
    dataset_brief,
    render_last_task,
)
from src.core.agent.council import ReviewGuard, TheCouncil
from src.core.agent.events import BranchEmitter, Emitter, EventType, Phase, emit
from src.core.agent.grounding import (
    GroundingReport,
    assumptions_from_code,
    assumptions_from_profile,
    check_grounding,
    check_table_grounding,
)
from src.core.agent.routing import (
    Complexity,
    Intent,
    PlanPolicy,
    Route,
    TurnContext,
    Workflow,
    apply_mode,
    escalate,
    route_turn,
)
from src.core.agent.swarm import subagent_manager
from src.core.agent.trace import TurnTrace
from src.core.analysis import competing, confidence, critic, stopping, understanding
from src.core.analysis.objective import AnalyticalObjective
from src.core.analysis.runs import ExecutedStep, capture, dataset_files_from_session, dataset_manifest_from_session
from src.core.analysis.state import AnalyticalState
from src.core.analysis.validation.base import ValidationContext
from src.core.analysis.validation.registry import cache_key as validation_cache_key, run_validators
from src.core.data_mode import session_requires_redaction, tool_allowed, tool_refusal
from src.core.execution import ExecutionResult
from src.core.execution_output import (
    PlaceholderStream,
    mask_values,
    model_safe_execution_output,
    restore_placeholders,
)
from src.core.feedback_store import FeedbackStore
from src.core.infra.session_bus import session_bus
from src.core.ingest.documents import select_small_documents
from src.core.llm import LLMRole, TaskTier, llm_provider, model_registry
from src.core.llm.generation import resolve_generation
from src.core.llm.provider import CHOOSE_ANOTHER, DataModeViolation, LLMProvider, LLMUnavailableError
from src.core.llm.reasoning import ReasoningStream, split_reasoning, strip_reasoning
from src.core.llm.resources import LOCAL_PROVIDERS
from src.core.llm.usage import SessionUsage, usage_ledger
from src.core.memory import working_memory
from src.core.permissions import denial_reason, unattended_reason
from src.core.prompts import (
    create_answer_prompt,
    create_decision_prompt,
    create_planning_prompt,
    create_prompt,
    create_reflection_prompt,
    create_replan_prompt,
    create_verification_prompt,
    load_trusted_project_instructions,
)
from src.core.rag.retriever import context_retriever
from src.core.security.code_guard import imported_modules
from src.core.security.untrusted_context import ContextKind, UntrustedContext, render_untrusted_context
from src.core.semantic_cache import semantic_cache
from src.core.skills import promotion
from src.core.skills.registry import skill_registry
from src.core.tools import packages, runtime as runtime_backend
from src.core.tools.evaluator import Evaluator
from src.providers import is_cloud
from src.utils.errors import safe_error_message
from src.utils.logging import logger


if TYPE_CHECKING:
    from src.core.session import Session


SEARCH_PATTERN = re.compile(r'SEARCH:\s*"(.*?)"')

#: Lines the verification step is asked to print, and what they mean.
VERIFIED_MARKER = "VERIFIED:"
MISMATCH_MARKER = "MISMATCH:"

VISUAL_KEYWORDS = frozenset(
    {"color", "colour", "legend", "font", "axis", "label", "grid", "title", "theme", "style", "palette", "annotate"}
)

#: Modes accepted from the transport. ``planning`` is the legacy name for
#: "investigate thoroughly but let me approve the plan first", kept so existing
#: clients and stored sessions keep working.
MODES = ("auto", "fast", "deep", "planning")


@dataclass
class IterationCheckpoint:
    """Snapshot of a verified iteration's state for quality rollback."""

    iteration: int
    code: str
    output: str
    confidence: float
    verified: bool
    timestamp: float = field(default_factory=time.monotonic)


@dataclass
class RunState:
    """Everything one analysis turn needs to carry."""

    instruction: str
    mode: str = "auto"
    task_tier: TaskTier = TaskTier.STANDARD
    manager_model: str | None = None
    phase: Phase = Phase.IDLE
    #: What routing decided for this message. Set once per turn (twice when a
    #: conversational reply escalates), before any model is called.
    route: Route | None = None
    #: What this turn decided and cost. Written to the log when the turn ends.
    trace: TurnTrace = field(default_factory=lambda: TurnTrace(turn_id=uuid.uuid4().hex[:8]))

    thought: str = ""
    plan: str = ""
    code: str = ""
    output: str = ""
    answer: str = ""
    image: str | None = None
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    checkpoints: list[IterationCheckpoint] = field(default_factory=list)
    best_checkpoint: IterationCheckpoint | None = None

    error: str | None = None
    retry_count: int = 0
    blocked: bool = False

    investigation: Investigation = field(default_factory=Investigation)
    #: Structured beliefs about this turn's analysis. `__post_init__` wires
    #: `.investigation` to the field above so `.findings`/`.assumptions` stay live.
    analysis: AnalyticalState = field(default_factory=AnalyticalState)
    iterations_used: int = 0
    tier: str = "balanced"

    failed_code: str = ""
    failed_error: str = ""
    from_cache: bool = False
    cache_scope: str = ""
    cached_answer: str | None = None
    cached_output_hash: str | None = None
    verification_status: str = ""
    grounding_warnings: list[str] = field(default_factory=list)
    #: The answer has gaps or is raw output standing in for one; never replay it.
    answer_degraded: bool = False
    warnings: list[str] = field(default_factory=list)
    pending_approval: dict[str, Any] | None = None
    #: Whether the caller can carry a consent question back to a human. False for
    #: REST and the CLI, where an `ask` has nobody to ask and must resolve to a
    #: stated denial rather than parking the request.
    can_prompt: bool = False
    #: ``(category, subject)`` pairs the user approved for this turn alone.
    consented: frozenset[tuple[str, str]] = frozenset()
    verification: str = ""
    grounding: GroundingReport = field(default_factory=GroundingReport)
    usage: dict[str, Any] = field(default_factory=dict)
    #: Snapshot captured before this turn starts. The final usage readout is a
    #: delta from this exact point, never the session's historical aggregate.
    usage_snapshot: SessionUsage = field(default_factory=SessionUsage, repr=False)
    #: Names of the skills that reached this turn, in the order they were used.
    #: Reported on the final frame so an answer can say what informed it.
    skills_used: list[str] = field(default_factory=list)
    #: Composite ids of subagents spawned by a `parallel` action this turn.
    #: `_finalize` merges their usage-ledger totals into the turn's own, since
    #: each books under its own id rather than this session's.
    subagent_ids: list[str] = field(default_factory=list)
    #: Whether any decision this turn was a fallback rather than a reasoned model choice --
    #: Phase 9's `confidence.py` model_uncertainty component input. See `Decision.inferred`.
    any_decision_inferred: bool = False
    action_log: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    approval_gates: list[dict[str, Any]] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    execution_durations_ms: list[int] = field(default_factory=list)
    retries_total: int = 0
    started_at: float = field(default_factory=time.time)
    #: The persisted `chat_messages` row id for this turn's answer, set by
    #: `_finalize`. What a later "export this turn" request keys on -- see
    #: `routes/export.py` -- since the workspace's `analysis.py` is overwritten
    #: by the next turn and cannot be relied on after the fact.
    message_id: int | None = None

    def __post_init__(self) -> None:
        self.analysis.investigation = self.investigation
        self.analysis.objective = AnalyticalObjective.infer(self.instruction)
        question_id = self.analysis.evidence.add_node("question", self.instruction)
        objective_id = self.analysis.evidence.add_node(
            "objective",
            self.analysis.objective.analytical_type or "Unclassified objective",
            objective=self.analysis.objective.to_dict(),
        )
        self.analysis.evidence.add_edge(question_id, objective_id, "informs")

    @property
    def elapsed_ms(self) -> int:
        return int((time.time() - self.started_at) * 1000)


@dataclass
class RunResult:
    answer: str
    code: str
    thought: str
    plan: str
    image: str | None
    status: str  # "completed" | "awaiting_approval" | "failed"
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    pending_approval: dict[str, Any] | None = None
    downloads: list[str] = field(default_factory=list)
    elapsed_ms: int = 0
    findings: list[str] = field(default_factory=list)
    assumptions: list[str] = field(default_factory=list)
    iterations: int = 0
    tier: str = "balanced"
    mode: str = "auto"
    task_tier: str = TaskTier.STANDARD.value
    verification: str = ""
    grounding: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, Any] = field(default_factory=dict)
    skills_used: list[str] = field(default_factory=list)
    #: The persisted chat-message id for this answer, or `None` when the turn
    #: never reached `_finalize` (e.g. it errored before an answer existed).
    #: What `GET /api/export/{message_id}` is keyed on.
    message_id: int | None = None
    #: The turn's structured analytical state -- see `core/analysis/state.py`.
    analysis: dict[str, Any] = field(default_factory=dict)
    #: Which workflow this message was given, and why. See `core/agent/routing.py`.
    route: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "response": self.answer,
            "code": self.code,
            "thought": self.thought,
            "plan": self.plan,
            "image": self.image,
            "status": self.status,
            "artifacts": self.artifacts,
            "warnings": self.warnings,
            "approval": self.pending_approval,
            "downloads": self.downloads,
            "elapsed_ms": self.elapsed_ms,
            "findings": self.findings,
            "assumptions": self.assumptions,
            "iterations": self.iterations,
            "tier": self.tier,
            "mode": self.mode,
            "task_tier": self.task_tier,
            "verification": self.verification,
            "grounding": self.grounding,
            "usage": self.usage,
            "skills_used": self.skills_used,
            "message_id": self.message_id,
            "analysis": self.analysis,
            "route": self.route,
        }


@dataclass
class SubagentResult:
    """What one branch of a `parallel` action produced."""

    branch: str
    goal: str
    investigation: Investigation
    ok: bool
    warnings: list[str] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)


class AnalysisOrchestrator:
    """Drives one analysis turn for one session."""

    def __init__(self):
        self.council = TheCouncil()
        self.feedback = FeedbackStore()

    # ------------------------------------------------------------------ #
    # Routing helpers
    # ------------------------------------------------------------------ #
    @staticmethod
    def is_visual_revision(instruction: str, previous_code: str | None) -> bool:
        if not previous_code:
            return False
        if not any(marker in previous_code for marker in ("plt.", "sns.", "px.", "go.")):
            return False
        lowered = instruction.lower()
        return any(keyword in lowered for keyword in VISUAL_KEYWORDS)

    @staticmethod
    def normalise_mode(mode: str | None) -> str:
        candidate = (mode or "auto").strip().lower()
        return candidate if candidate in MODES else "auto"

    @staticmethod
    def _manager_model(state: RunState, session: Session) -> str | None:
        return state.manager_model or session.models.manager

    @staticmethod
    def _session_requires_redaction(session: Session, provider: str | None) -> bool:
        return session_requires_redaction(session, provider)

    @staticmethod
    def _budget(state: RunState, session: Session, purpose: str, prompt: str, role: LLMRole) -> int:
        """The output allowance for one model call, and the record that it was made.

        Every model call in a turn passes through here, so the turn's trace counts
        calls and prompt size from one place rather than from each call site.
        """
        if role is LLMRole.MANAGER:
            model = state.manager_model or session.models.manager
            provider = session.models.manager_provider
        else:
            model = session.models.worker
            provider = session.models.worker_provider
        route = state.route
        resolved = resolve_generation(
            purpose,
            mode="deep" if route is not None and route.deep else state.mode,
            workflow=route.workflow.value if route is not None else "agentic",
            provider=provider,
            model=model,
        )
        state.trace.record_call(purpose, resolved.config.max_output_tokens, len(prompt), model or "")
        logger.debug("Generation budget", detail=resolved.explain())
        return resolved.config.max_output_tokens

    @staticmethod
    def _redact_for(session: Session, role: str) -> bool:
        """Whether schema/history/vision prompts for ``role`` must strip sample values.

        Checked per role and across all loaded datasets so a multi-table turn
        cannot leak values from another sensitive table, while honoring remote
        URL endpoints configured for Ollama or OpenAI-compatible providers.
        """
        return AnalysisOrchestrator._session_requires_redaction(session, session.models.provider_for(role))

    @staticmethod
    def _output_for_model(
        session: Session,
        role: str,
        text: str | None,
        *,
        error: bool = False,
        placeholders: dict[str, str] | None = None,
    ) -> str:
        """Filter execution text only when this prompt's destination requires it."""
        if not AnalysisOrchestrator._redact_for(session, role):
            return text or ""
        if not text:
            return ""
        frames = [handle.df for handle in session.datasets.values()]
        return model_safe_execution_output(text, frames, error=error, placeholders=placeholders)

    @staticmethod
    def _code_for_model(
        session: Session, role: str, code: str | None, *, placeholders: dict[str, str] | None = None
    ) -> str:
        """Code can quote values it filters on; mask those where the destination requires it."""
        if not code or not AnalysisOrchestrator._redact_for(session, role):
            return code or ""
        frames = [handle.df for handle in session.datasets.values()]
        return mask_values(code, frames, placeholders=placeholders)

    @staticmethod
    def _memory_policy_scope(session: Session) -> str:
        """Scoping key separating working memories recorded under different data-mode/schema policies."""
        redact = AnalysisOrchestrator._session_requires_redaction(session, session.models.manager_provider)
        return f"{session.data_mode}:schema_only={int(redact)}"

    async def _budget_for(self, session: Session, mode: str, manager_model: str | None = None) -> TierBudget:
        """Sizes this turn to the model actually behind the manager role.

        Discovery is a blocking HTTP call with its own cache, so it runs off the
        event loop and never fails the turn -- an unreachable daemon simply
        yields the mid tier.
        """
        parameter_size: str | None = None
        try:
            spec = llm_provider.resolve(
                LLMRole.MANAGER,
                model=manager_model or session.models.manager,
                provider=session.models.manager_provider,
                # The session's mode, not the configured default: sizing a turn
                # must not be the one call that disagrees about which provider
                # is in play.
                data_mode=session.data_mode,
            )
            parameter_size = await asyncio.to_thread(model_registry.parameter_size_of, spec.model, spec.provider)
        except Exception as exc:
            logger.debug("Could not size the agent budget from the model", error=str(exc))
        return settings.budget_for(mode, parameter_size)

    # ------------------------------------------------------------------ #
    # Consent for actions within a run
    # ------------------------------------------------------------------ #
    async def _permit(
        self,
        state: RunState,
        session: Session,
        emitter: Emitter | None,
        category: str,
        subject: str,
        prompt: str,
        detail: str = "",
    ) -> bool:
        """Whether one gated action may proceed, asking the user if the profile says to.

        The single place the permission profile is consulted. Every gated action
        goes through here so that adding one is a call site rather than another
        bespoke pause somewhere in the loop -- which is what the plan gate and the
        old web-search prompt had each grown into separately.

        A denial is recorded as a warning rather than raising: the turn continues
        and the loop can route around the step, which is the same way it already
        treats a sub-task that failed.
        """
        permissions = session.permissions

        def record(decision: str) -> None:
            state.approval_gates.append({"category": category, "subject": subject, "decision": decision})

        if permissions.granted(category, subject):
            record("previously_granted")
            return True

        ruling = permissions.ruling_for(category)
        if ruling == "allow":
            record("allowed")
            return True

        if ruling != "deny" and (category, subject) in state.consented:
            record("approved")
            return True

        if ruling == "deny":
            record("denied")
            await self._refuse(state, emitter, denial_reason(category, subject, asked=False))
            return False

        if not state.can_prompt:
            record("unattended_denial")
            await self._refuse(state, emitter, unattended_reason(category, subject))
            return False

        root_session_id = getattr(getattr(session, "_parent", None), "id", session.id)
        async with subagent_manager.consent_lock_for(root_session_id, category, subject):
            if permissions.granted(category, subject):
                record("previously_granted")
                return True

            resume_phase = state.phase
            state.phase = Phase.AWAITING_APPROVAL
            decision = await consent_broker.ask(
                session.id,
                ConsentRequest(category=category, subject=subject, prompt=prompt, detail=detail),
                emitter,
                timeout=settings.AGENT_CONSENT_TIMEOUT,
            )
            # Back to whatever the turn was doing, not to a fixed phase: this gate is
            # reached from planning and from execution alike.
            state.phase = resume_phase

            if not decision.approved:
                record("denied")
                reason = decision.reason or denial_reason(category, subject, asked=True)
                await self._refuse(state, emitter, reason)
                return False

            # Remembered for the rest of the session, so an investigation that needs
            # the same library at iterations 4, 5 and 6 asks once rather than thrice.
            permissions.grant(category, subject)
            record("approved")
            return True

    def _manager_name(self, state: RunState, session: Session) -> str:
        model = self._manager_model(state, session)
        return f"'{model}'" if model else "in the manager role"

    async def _report_model_failure(
        self, state: RunState, emitter: Emitter | None, skipped: str, error: Exception | str
    ) -> None:
        """A failed model call is never silent: what was skipped, which model, why."""
        note = f"{skipped} {error}"
        if note not in state.warnings:
            state.warnings.append(note)
            await emit(emitter, EventType.WARNING, content=note)

    async def _refuse(self, state: RunState, emitter: Emitter | None, reason: str) -> None:
        state.warnings.append(reason)
        await emit(emitter, EventType.WARNING, content=reason)

    async def _permit_install(self, state: RunState, session: Session, emitter: Emitter | None, code: str) -> bool:
        """Gates an install the generated code would otherwise trigger.

        Checked statically, before execution, because a gate waiting for the
        runtime's own ``ModuleNotFoundError`` would be asking permission for
        something that had already begun.

        Consent is also where the install now *happens*, on every backend but
        Docker. Doing it in the child would put it behind that child's network
        policy -- which denies outbound traffic -- and would separate the
        decision from the action by a whole process boundary.
        """
        missing = runtime_backend.missing_modules(imported_modules(code), session.id)
        if not missing:
            return True

        if not settings.SANDBOX_ALLOW_RUNTIME_PIP:
            # Nothing to consent to. Let the code run and fail on its own import
            # error, which is retryable and lets the loop write something else --
            # asking a question whose only possible answer is "no" is worse.
            return True

        subject = ", ".join(sorted(missing))
        allowed = await self._permit(
            state,
            session,
            emitter,
            "library_install",
            subject,
            f"The analysis needs {subject}, which is not installed. Install it?",
            detail="Installs into this session's own library directory, not into your system Python.",
        )
        if not allowed:
            return False

        if runtime_backend.active_backend() == "docker":
            # The container installs into itself and is thrown away with the
            # session; there is no environment of the user's to protect.
            return True

        ok, detail = await asyncio.to_thread(packages.install, runtime_backend.workspace_for(session.id), missing)
        if not ok:
            await self._refuse(state, emitter, f"Could not install {subject}: {detail}")
            return False

        # The runtime reported these as absent; it can import them now.
        runtime_backend.forget_capabilities(session.id)
        await emit(emitter, EventType.STATUS, content=detail)
        return True

    async def _permit_paths(self, state: RunState, session: Session, emitter: Emitter | None, paths: list[str]) -> bool:
        """Gates a read or write the guard rejected for being outside the workspace."""
        subject = ", ".join(sorted(set(paths)))
        allowed = await self._permit(
            state,
            session,
            emitter,
            "workspace_write",
            subject,
            f"The analysis wants to use a file outside its workspace: {subject}. Allow it?",
            detail="Grants access for the rest of this session.",
        )
        if not allowed:
            return False

        # The grant widens the guard's roots rather than bypassing the guard, so
        # everything else it checks still applies to the re-scan.
        for path in set(paths):
            session.permissions.allow_root(posixpath.dirname(path.replace("\\", "/")) or path)

        # The OS sandbox fixed its roots when the child started and cannot be
        # widened in place, so without this the grant passes the guard and is
        # then refused by the kernel.
        if await asyncio.to_thread(runtime_backend.rebind_roots, session.id):
            await emit(
                emitter,
                EventType.STATUS,
                content="Restarted the runtime so it can reach that directory; loaded tables are restored.",
            )
        return True

    @staticmethod
    def _drop_search(state: RunState, reason: str) -> None:
        """Strips the SEARCH directive so the run continues without it.

        The plan is still worth carrying out; it just has to be carried out from
        the data at hand. Leaving the directive in would send the model's own
        unmet request into every later prompt as if it had been satisfied.
        """
        state.plan = SEARCH_PATTERN.sub("", state.plan).strip() or state.instruction
        state.analysis.plan.revise(state.plan, why=reason or "Web search directive dropped.")
        if reason:
            state.warnings.append(reason)

    # ------------------------------------------------------------------ #
    # Main entry point
    # ------------------------------------------------------------------ #
    def _decide_route(
        self,
        session: Session,
        instruction: str,
        mode: str,
        last_task: dict[str, Any] | None,
        approved_plan: str | None,
        approved_search: str | None,
    ) -> tuple[Route, str, str | None]:
        """Routes one message. Returns the route, the instruction to run, and a plan to resume.

        A button-approved plan or search skips routing: the user has already
        decided, and re-deciding could downgrade what they approved. A typed
        confirmation ("execute the plan") resolves to the waiting plan and the
        request it belongs to, so the words of the confirmation are never run.
        """
        if approved_plan is not None or approved_search is not None:
            approved = Route(
                intent=Intent.INVESTIGATION,
                workflow=Workflow.AGENTIC,
                complexity=Complexity.MODERATE,
                verify=True,
                reasons=("continues a plan or search the user approved",),
                source="approval",
            )
            return approved, instruction, approved_plan

        route = route_turn(instruction, TurnContext(**session.turn_context(last_task)), mode)
        if route.workflow is Workflow.EXECUTE_PLAN:
            plan = session.task.pending_plan
            if plan:
                return route, session.task.pending_instruction or instruction, plan
            # Nothing is waiting after all; it was only conversation.
            route = route.with_(
                intent=Intent.CONVERSATION,
                workflow=Workflow.CONVERSE,
                complexity=Complexity.TRIVIAL,
                escalate=True,
                source="rules",
            )
        return self._apply_deployment_policy(route), instruction, None

    @staticmethod
    def _apply_deployment_policy(route: Route) -> Route:
        """Deployment-wide plan approval is a *policy*, applied over intent like a mode.

        `AGENT_REQUIRE_APPROVAL` used to gate whatever reached the planner. A
        route that plans nothing (a greeting, a schema question, one figure)
        would now slip past it, so the setting is applied as the `planning` mode
        for every route that would run analysis.
        """
        if settings.AGENT_REQUIRE_APPROVAL and route.source != "approval":
            return apply_mode(route, "planning")
        return route

    async def _announce(self, state: RunState, route: Route, emitter: Emitter | None) -> None:
        state.trace.escalated = state.trace.escalated or state.route is not None
        state.trace.observe_route(route)
        state.route = route
        state.task_tier = route.task_tier
        await emit(emitter, EventType.ROUTE, **route.to_dict(), mode=state.mode)

    async def run(
        self,
        session: Session,
        instruction: str,
        mode: str = "auto",
        emitter: Emitter | None = None,
        approved_plan: str | None = None,
        approved_search: str | None = None,
        previous_code: str | None = None,
        can_prompt: bool = False,
        consented: frozenset[tuple[str, str]] = frozenset(),
    ) -> RunResult:
        """Executes one turn. Returns when the run completes or pauses for approval.

        ``can_prompt`` says whether this transport can deliver a mid-run consent
        question and carry an answer back. Only the WebSocket can; a REST turn
        has no reply channel, so there an `ask` becomes a denial with a reason
        rather than a request nobody will ever see.

        Every message is routed fresh (`routing.route_turn`). What a finished
        turn leaves behind is the small `Session.task` record and nothing else,
        so the next message is judged on what it says, not on what came before.
        """
        mode = self.normalise_mode(mode)
        # Routed before the state exists: a typed "execute the plan" resolves to
        # the request that plan belongs to, and everything the state derives from
        # the instruction (its objective, its evidence graph) must be built from
        # that request, not from the words of the confirmation.
        last_task = session.last_task_digest()
        route, instruction, resumed_plan = self._decide_route(
            session, instruction, mode, last_task, approved_plan, approved_search
        )
        state = RunState(instruction=instruction, mode=mode, can_prompt=can_prompt, consented=consented)
        state.usage_snapshot = usage_ledger.snapshot_many([session.id])
        state.trace.mode = mode
        started = time.monotonic()
        session.begin_turn()
        session_bus.publish(
            session.id,
            {"type": "turn_started", "session_id": session.id, "instruction": instruction[:200], "mode": mode},
        )
        try:
            result = await self._run(
                state,
                session,
                emitter,
                route,
                last_task,
                resumed_plan if resumed_plan is not None else approved_plan,
                approved_search,
                previous_code or session.task.last_code,
            )
        except BaseException as exc:
            # Cancelled, crashed or interrupted: nothing transient outlives the
            # turn, so no plan is left waiting and no code left to revise.
            session.end_turn()
            self._log_trace(state, "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed", started)
            raise

        pending = result.pending_approval or {}
        waiting_plan = pending.get("plan") if pending.get("tool") == "execute_plan" else None
        session.end_turn(
            code=state.code if result.status == "completed" and state.code else None,
            awaiting_plan=waiting_plan,
            instruction=state.instruction,
        )
        self._log_trace(state, result.status, started)
        session_bus.publish(
            session.id,
            {
                "type": "turn_finished",
                "session_id": session.id,
                "status": result.status,
                "iterations": result.iterations,
                "elapsed_ms": result.elapsed_ms,
            },
        )
        return result

    @staticmethod
    def _log_trace(state: RunState, reason: str, started: float) -> None:
        trace = state.trace
        trace.termination_reason = reason if reason in ("completed", "cancelled", "awaiting_approval") else "failed"
        trace.actions = [entry["kind"] for entry in state.action_log]
        trace.latency_ms = int((time.monotonic() - started) * 1000)
        logger.info("Turn trace", **trace.to_log())

    async def _run(
        self,
        state: RunState,
        session: Session,
        emitter: Emitter | None,
        route: Route,
        last_task: dict[str, Any] | None,
        approved_plan: str | None,
        approved_search: str | None,
        previous_code: str | None,
    ) -> RunResult:
        mode = state.mode
        try:
            state.phase = Phase.ROUTING
            await emit(emitter, EventType.STATUS, content="Understanding the request", phase=Phase.ROUTING.value)
            await self._announce(state, route, emitter)

            if route.workflow is Workflow.CONVERSE:
                if await self._converse(state, session, emitter, route, last_task):
                    return self._result(state, "completed")
                # The reply said this needs the data: same turn, analysis workflow.
                route = self._apply_deployment_policy(escalate(route, session.has_data, mode))
                await self._announce(state, route, emitter)

            if session.df is None:
                await emit(
                    emitter, EventType.ERROR, content="No dataset is loaded for this session.", code="no_dataset"
                )
                return self._result(state, "failed")

            selector = getattr(llm_provider, "model_for_task", None)
            if selector is not None:
                state.manager_model = await asyncio.to_thread(
                    selector,
                    LLMRole.MANAGER,
                    state.task_tier,
                    session.models.manager,
                    session.models.manager_provider,
                )
            budget = await self._budget_for(session, route.budget_mode(mode), state.manager_model)
            state.tier = budget.tier

            if approved_search is not None:
                await self._run_search(state, session, approved_search, emitter)
            elif approved_plan is not None:
                # The user confirmed a plan produced by an earlier turn.
                state.plan = approved_plan
                state.analysis.plan.revise(state.plan, why="Plan approved by the user in a prior turn.")
            else:
                should_continue = await self._orient(state, session, emitter, previous_code, budget)
                if not should_continue:
                    return self._result(state, "awaiting_approval")

            if not budget.allow_decisions:
                # `_decide_deterministically` never returns REFLECT/CONSULT/
                # PARALLEL and never calls the manager -- see its own
                # docstring -- so on this budget the manager is provably idle
                # from here until `_answer` (or a rare Statistician
                # escalation inside `_review`; both reload it naturally).
                llm_provider.release(
                    LLMRole.MANAGER,
                    self._manager_model(state, session),
                    session.models.manager_provider,
                    keep_if_shared_with=(LLMRole.WORKER, session.models.worker),
                )

            await self._investigate(state, session, emitter, previous_code, budget)

            if state.blocked:
                await self._finalize(state, session, emitter)
                return self._result(state, "failed")

            await self._verify(state, session, emitter, budget)
            while not self._out_of_time(state) and self._confidence_requires_more_work(state, budget):
                state.tool_calls.append(
                    {
                        "tool": "stopping_policy",
                        "decision": "continue",
                        "reason": state.analysis.confidence.get("stop", {}).get("reason", "continue"),
                    }
                )
                await self._investigate(
                    state,
                    session,
                    emitter,
                    previous_code,
                    budget,
                    start_iteration=state.iterations_used + 1,
                    force_code=True,
                )
                if state.blocked:
                    await self._finalize(state, session, emitter)
                    return self._result(state, "failed")
                await self._verify(state, session, emitter, budget)
            await self._review(state, session, emitter)
            if settings.VISION_ENABLED and state.image:
                # `_review` awaits vision and council together and returns
                # only once both are done -- vision is one-shot per turn, so
                # its slot is free the instant this returns, before `_answer`
                # needs the manager again.
                llm_provider.release(
                    LLMRole.VISION,
                    session.models.vision,
                    session.models.vision_provider,
                    keep_if_shared_with=(LLMRole.MANAGER, session.models.manager),
                )
            await self._answer(state, session, emitter)
            await self._finalize(state, session, emitter)
            return self._result(state, self._terminal_status(state))

        except DataModeViolation as exc:
            # A policy decision, not a fault: the user's own words back, with no
            # "check that the provider is running" advice attached to them.
            logger.info("Run refused by the data mode", reason=str(exc))
            await emit(emitter, EventType.ERROR, content=str(exc), code="data_mode")
            state.answer = str(exc)
            return self._result(state, "failed")
        except LLMUnavailableError as exc:
            err_msg = str(exc)
            message = self._unavailable_message(session, err_msg)
            logger.error("Run aborted, LLM unavailable", error=err_msg)
            await emit(emitter, EventType.ERROR, content=message, code="llm_unavailable")
            state.answer = message
            return self._result(state, "failed")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            message = safe_error_message(exc, "Run failed unexpectedly", session=session.id)
            await emit(emitter, EventType.ERROR, content=message, code="internal")
            state.answer = f"The analysis failed unexpectedly: {message}"
            return self._result(state, "failed")

    @staticmethod
    def _unavailable_message(session: Session, error: str) -> str:
        """What the user is told when a model call fails.

        "Check that a model is installed" is advice for a server on this machine.
        A hosted provider's own message (busy, quota, key) already says what to do.
        """
        providers = (session.models.manager_provider, session.models.worker_provider)
        hosted = any(is_cloud(settings.resolve_provider(provider)) for provider in providers)
        explained = ("quota", "rate limit", "authentication", "api key", "not found", "pick another", "empty response")
        if hosted or any(phrase in error.lower() for phrase in explained):
            return error
        return (
            f"Could not reach the language model: {error.rstrip('.')}. "
            "Check that the provider is running and that a model is installed."
        )

    # ------------------------------------------------------------------ #
    # Conversation: one reply, no tools
    # ------------------------------------------------------------------ #
    async def _converse(
        self,
        state: RunState,
        session: Session,
        emitter: Emitter | None,
        route: Route,
        last_task: dict[str, Any] | None,
    ) -> bool:
        """Replies in conversation. Returns False when the reply handed the turn to the loop.

        No planner, no code, no execution, no verification, no cache and no
        working memory: see `conversation.py`. Where routing was unsure whether
        this was chat or a request, the model may answer or ask for the data.
        """
        state.phase = Phase.RESPONDING
        await emit(emitter, EventType.STATUS, content="Replying", phase=Phase.RESPONDING.value)

        can_escalate = route.escalate and session.has_data
        redact = self._redact_for(session, "manager")
        prompt = create_conversation_prompt(
            state.instruction,
            history=session.history_prompt(limit=6, redact_sensitive=redact),
            dataset=dataset_brief(session),
            last_task=self._output_for_model(
                session,
                "manager",
                render_last_task(last_task, redact_sensitive=redact),
            ),
            needs_data=route.needs_data or (route.escalate and not session.has_data),
            can_escalate=can_escalate,
        )

        selector = getattr(llm_provider, "model_for_task", None)
        if selector is not None:
            state.manager_model = await asyncio.to_thread(
                selector,
                LLMRole.MANAGER,
                state.task_tier,
                session.models.manager,
                session.models.manager_provider,
            )

        chunks: list[str] = []
        gate = EscalationGate(can_escalate)
        provider = session.models.manager_provider or getattr(settings, "API_PROVIDER", "unknown")
        model = self._manager_model(state, session) or getattr(settings, "MODEL_NAME", "unknown")
        splitter = ReasoningStream(provider=provider, model=model)

        async def emit_visible(text: str) -> None:
            shown = gate.feed(text)
            if shown:
                chunks.append(shown)
                await emit(emitter, EventType.CONTENT_DELTA, content=shown)

        async def emit_pieces(pieces: list[tuple[bool, str]]) -> None:
            for is_reasoning, text in pieces:
                if not text:
                    continue
                if is_reasoning:
                    await emit(emitter, EventType.REASONING_DELTA, content=text)
                else:
                    await emit_visible(text)

        async def on_delta(delta: str) -> None:
            await emit_pieces(splitter.feed(delta))

        await llm_provider.stream_to(
            prompt,
            on_delta=on_delta,
            role=LLMRole.MANAGER,
            model=self._manager_model(state, session),
            temperature=session.models.temperature,
            provider=session.models.manager_provider,
            max_tokens=self._budget(state, session, "converse", prompt, LLMRole.MANAGER),
            data_mode=session.data_mode,
            session_id=session.id,
        )
        await emit_pieces(splitter.flush())
        tail = gate.flush()
        if tail:
            chunks.append(tail)
            await emit(emitter, EventType.CONTENT_DELTA, content=tail)
        if gate.escalated:
            if session.has_data:
                return False
            chunks = [NEEDS_DATA_REPLY]
            await emit(emitter, EventType.CONTENT_DELTA, content=NEEDS_DATA_REPLY)

        state.answer = "".join(chunks).strip()
        if not state.answer:
            raise LLMUnavailableError(
                f"The model {self._manager_name(state, session)} returned an empty response. "
                f"Try again, or {CHOOSE_ANOTHER}."
            )

        await self._finalize_conversation(state, session, emitter)
        return True

    async def _finalize_conversation(self, state: RunState, session: Session, emitter: Emitter | None) -> None:
        """Persists a conversational reply and ends the turn. Nothing else is learned from it."""
        state.message_id = session.append_message(
            "assistant",
            state.answer,
            {"instruction": state.instruction, "workflow": Workflow.CONVERSE.value},
        )
        state.phase = Phase.DONE
        state.usage = usage_ledger.totals_since(state.usage_snapshot, [session.id])
        if state.usage.get("any_cloud"):
            await emit(emitter, EventType.USAGE, **state.usage)
        await emit(
            emitter,
            EventType.FINAL,
            response=state.answer,
            code="",
            artifacts=[],
            warnings=state.warnings,
            downloads=[],
            elapsed_ms=state.elapsed_ms,
            findings=[],
            assumptions=[],
            iterations=0,
            tier=state.tier,
            grounding=state.grounding.to_dict(),
            verification="",
            usage=state.usage,
            skills_used=[],
            message_id=state.message_id,
            analysis={},
            route=state.route.to_dict() if state.route else {},
            status=self._terminal_status(state),
        )

    # ------------------------------------------------------------------ #
    # Orientation: the opening plan
    # ------------------------------------------------------------------ #
    @staticmethod
    def _cache_scope(session: Session, route: Route | None = None, state: RunState | None = None) -> str:
        """Identity dimensions that must never share a generated-code cache.

        The scope contains answer-affecting configuration, never credentials.
        This keeps code generated for another dataset, model/provider, run mode,
        or redaction policy from becoming a cache hit.
        """
        handle = session.active_handle
        dataset_hash = handle.content_hash if handle is not None else "no-dataset"
        active_key = handle.table_key if handle is not None else ""
        models = session.models
        manager_provider = settings.resolve_provider(models.manager_provider)
        worker_provider = settings.resolve_provider(models.worker_provider)
        vision_provider = settings.resolve_provider(models.vision_provider)
        manager_model = (
            (state.manager_model if state and state.manager_model else None)
            or models.manager
            or LLMProvider._pinned_model_for(LLMRole.MANAGER, manager_provider)
            or "auto"
        )
        worker_model = models.worker or LLMProvider._pinned_model_for(LLMRole.WORKER, worker_provider) or "auto"
        vision_model = models.vision or LLMProvider._pinned_model_for(LLMRole.VISION, vision_provider) or "auto"
        # One-shot answers (direct/inspect) are not verified; an investigation is.
        # Keeping them apart means a solution that was never re-derived cannot be
        # replayed as if it had been.
        family = "agentic" if route is None or route.workflow not in (Workflow.DIRECT, Workflow.INSPECT) else "direct"
        # What else the code was written against: all loaded tables, all attached
        # documents (keyed and sorted cleanly), and prior user turns.
        asked = state.instruction.strip() if state else ""
        context = {
            "tables": [[tbl.table_key, name, tbl.content_hash] for name, tbl in sorted(session.datasets.items())],
            "active_table_key": active_key,
            "documents": [[name, document.content_hash] for name, document in sorted(session.documents.items())],
            "history": [
                text
                for message in session.history()
                if message["role"] == "user" and (text := (message.get("content") or "").strip()) != asked
            ],
        }
        context_hash = hashlib.sha256(json.dumps(context, sort_keys=True).encode("utf-8")).hexdigest()[:16]
        # A provider name can stay the same while its user-configured endpoint
        # changes. Hash endpoints so credentials embedded in an endpoint URL do
        # not become part of the cache key itself.
        endpoint_scopes = {
            role: hashlib.sha256(settings.provider_root_url(provider).encode("utf-8")).hexdigest()[:16]
            for role, provider in (
                ("manager", manager_provider),
                ("worker", worker_provider),
                ("vision", vision_provider),
            )
        }

        return "|".join(
            (
                "v=2",
                f"dataset={dataset_hash}",
                f"active_table={active_key}",
                f"context={context_hash}",
                f"data_mode={session.data_mode}",
                f"redaction=manager:{int(AnalysisOrchestrator._redact_for(session, 'manager'))},"
                f"worker:{int(AnalysisOrchestrator._redact_for(session, 'worker'))},"
                f"vision:{int(AnalysisOrchestrator._redact_for(session, 'vision'))}",
                f"flow={family}",
                f"mode={state.mode if state else 'auto'}",
                f"deep={int(bool(route and route.deep))}",
                f"tier={state.task_tier.value if state else 'standard'}",
                f"manager={manager_model}@{manager_provider}",
                f"worker={worker_model}@{worker_provider}",
                f"vision={vision_model}@{vision_provider}",
                f"endpoints=manager:{endpoint_scopes['manager']},worker:{endpoint_scopes['worker']},"
                f"vision:{endpoint_scopes['vision']}",
                f"temperature={models.temperature if models.temperature is not None else 'default'}",
            )
        )

    async def _orient(
        self,
        state: RunState,
        session: Session,
        emitter: Emitter | None,
        previous_code: str | None,
        budget: TierBudget,
    ) -> bool:
        """Produces the opening plan. Returns False when the run pauses for approval.

        The plan is a starting hypothesis, not a contract -- the loop revises it
        as evidence arrives. It is still worth producing: it orients the first
        few actions and it is what the user reads to decide whether the agent
        understood the question.
        """
        columns = [str(c) for c in session.df.columns]
        self._ensure_understanding(state, session)

        route = state.route or Route(Intent.INVESTIGATION, Workflow.AGENTIC, Complexity.MODERATE)

        # 1. Exact/semantic cache: a verified solution for this exact question.
        # Skipped when the user asked to see a plan first: a cache hit would run
        # code they were promised a chance to approve.
        cached = None
        # Taken once, so the solution is stored under the identity it was asked in.
        state.cache_scope = self._cache_scope(session, route, state)
        if route.plan not in (PlanPolicy.GATED, PlanPolicy.ONLY):
            cached = semantic_cache.lookup_entry(state.instruction, columns, scope=state.cache_scope)
        if cached:
            state.code = runtime_backend.rebind_workspace_paths(cached["code"], session.id)
            state.cached_answer = cached.get("answer")
            state.cached_output_hash = cached.get("output_hash")
            state.from_cache = True
            state.plan = "Reused a previously verified solution for this question."
            state.analysis.plan.revise(state.plan, why="Reused a previously verified solution for this question.")
            await emit(emitter, EventType.STATUS, content="Reusing a verified solution", phase=Phase.GENERATING.value)
            return True

        # 2. Routing decided this message does not need a planner: the loop's
        # first action is enough. Planning costs a manager round-trip and a row
        # in the UI, and buys nothing for one figure or a schema question.
        if route.plan is PlanPolicy.NONE:
            state.plan = f"Answer directly: {state.instruction}"
            state.analysis.plan.revise(state.plan, why=f"Routed as {route.workflow.value}; no planning step needed.")
            await emit(emitter, EventType.STATUS, content="Working on it", phase=Phase.GENERATING.value)
            return True

        state.phase = Phase.PLANNING
        await emit(emitter, EventType.STEP_START, id="plan", label="Planning the analysis", kind="plan")
        await emit(emitter, EventType.STATUS, content="Planning the analysis", phase=Phase.PLANNING.value)

        # Retrieved, not asked for: this is a ranking over local files and costs
        # no round-trip. It is reached only past the cache and fast-path returns
        # above, so a turn that never plans never pays for it either.
        skills_block = await self._consult_skills(state, session, emitter)

        policy_scope = self._memory_policy_scope(session)
        # Every lookup of stored work embeds the question, so none runs on the loop.
        memory = await asyncio.to_thread(
            working_memory.get_context_string,
            state.instruction,
            session_id=session.id,
            policy_scope=policy_scope,
        )
        prompt = create_planning_prompt(
            state.instruction,
            session.df,
            catalog=session.catalog,
            # A compact model gets the terse prompt whatever the mode. The
            # standard one asks for a `<thought>` block, which on a reasoning
            # distill means it thinks twice -- once natively and once to order --
            # for a plan that the loop is about to revise from real output anyway.
            mode="fast" if state.mode == "fast" or budget.tier == "compact" else "standard",
            memory_context=self._output_for_model(session, "manager", memory),
            previous_code=(
                self._code_for_model(session, "manager", previous_code)
                if self.is_visual_revision(state.instruction, previous_code)
                else None
            ),
            session_id=session.id,
            history=session.history_prompt(redact_sensitive=self._redact_for(session, "manager")),
            max_columns=budget.max_columns,
            redact=self._redact_for(session, "manager"),
            skills=skills_block,
            reference_documents=self._reference_documents(state, session, budget, "manager"),
            understanding=state.analysis.understanding,
            project_instructions=load_trusted_project_instructions(),
            tables=session.tables,
            active_table_key=session.active_handle.table_key if session.active_handle else None,
        )

        raw = await self._stream_plan(prompt, session, emitter, state)

        # Reasoning is separated here, not just rendered separately. `state.plan`
        # is embedded in every later decision prompt and in the answer prompt, so
        # a chain of thought left in it is re-read by the model on every
        # subsequent call -- which is how one unrecognised tag pair turned into
        # most of a turn.
        state.thought, state.plan = split_reasoning(raw)
        if not state.plan:
            # The model spent its whole budget thinking. Its reasoning is the
            # only thing it produced, and it is better than an empty plan.
            state.plan = state.thought[:1000] or f"Answer the question directly: {state.instruction}"
        state.analysis.plan.revise(state.plan, why="Initial plan from the manager.")

        await emit(emitter, EventType.STEP_END, id="plan", ok=True, duration_ms=state.elapsed_ms)

        # A plan may request a web search, which leaves the machine. Two layers
        # decide, in this order and never the other way round: the data mode says
        # whether it is possible at all, and only then the permission profile
        # says whether to ask. No profile can consent past the mode.
        search_match = SEARCH_PATTERN.search(state.plan)
        if search_match and not tool_allowed(session.data_mode, "web_search"):
            # Not an approval prompt: under local-only there is no consent that
            # would make this allowed, so asking would be theatre.
            self._drop_search(state, tool_refusal("web_search"))
            await emit(emitter, EventType.WARNING, content=state.warnings[-1])
        elif search_match:
            query = search_match.group(1)
            prompt = f"Wizard wants to search the web for: “{query}”. Allow?"
            if state.can_prompt:
                # Suspend rather than end the turn: the plan is already made, and
                # the old two-turn dance re-planned from scratch on resume.
                allowed = await self._permit(state, session, emitter, "network", query, prompt, detail="Web search")
                if not allowed:
                    self._drop_search(state, "")
                else:
                    await self._run_search(state, session, query, emitter)
            elif session.permissions.ruling_for("network") == "allow":
                await self._run_search(state, session, query, emitter)
            elif session.permissions.ruling_for("network") == "deny":
                self._drop_search(state, denial_reason("network", query, asked=False))
                await emit(emitter, EventType.WARNING, content=state.warnings[-1])
            else:
                # No reply channel, but the search is genuinely worth asking
                # about, so this is the one place the old turn-terminating gate
                # is still the right shape: REST returns and the caller re-asks.
                state.pending_approval = {
                    "tool": "web_search",
                    "query": query,
                    "prompt": prompt,
                    "plan": state.plan,
                }
                state.phase = Phase.AWAITING_APPROVAL
                await emit(emitter, EventType.APPROVAL_REQUIRED, **state.pending_approval)
                return False

        # Plan approval is a routing policy: an explicit plan request, the legacy
        # `planning` mode and AGENT_REQUIRE_APPROVAL all arrive here as the
        # route's plan policy, so there is one place that decides it.
        if route.plan in (PlanPolicy.GATED, PlanPolicy.ONLY):
            state.pending_approval = {
                "tool": "execute_plan",
                "plan": state.plan,
                "prompt": "Review the plan and confirm to run it.",
            }
            state.phase = Phase.AWAITING_APPROVAL
            await emit(emitter, EventType.APPROVAL_REQUIRED, **state.pending_approval)
            return False

        return True

    async def _stream_plan(self, prompt: str, session: Session, emitter: Emitter | None, state: RunState) -> str:
        """Streams the manager response, splitting reasoning from plan as it arrives.

        The model emits a reasoning block then the plan. Rather than waiting for
        the whole response and regex-splitting it afterwards, the tag boundary is
        tracked incrementally so the UI can render a live "thinking" panel that
        switches to the plan at the right moment.

        The tags come from :mod:`src.core.llm.reasoning` rather than being
        spelled out here, because the set that matters is not the one this
        prompt asks for -- a reasoning model emits ``<think>`` whatever it was
        asked for, and that block was previously streamed to the UI as the plan.
        """
        buffer: list[str] = []
        provider = session.models.manager_provider or getattr(settings, "API_PROVIDER", "unknown")
        model = self._manager_model(state, session) or getattr(settings, "MODEL_NAME", "unknown")
        splitter = ReasoningStream(provider=provider, model=model)

        async def emit_chunks(chunks: list[tuple[bool, str]]):
            for is_reasoning, text in chunks:
                if not text:
                    continue
                # Text outside a reasoning block is the plan, whether or not a
                # block was ever seen. It previously became a `reasoning_delta`
                # until the first tag arrived, so a plan produced without one --
                # which is every `fast` plan, since that prompt asks for no
                # reasoning block at all -- streamed entirely into the thinking
                # panel and left the plan panel empty.
                await emit(
                    emitter,
                    EventType.REASONING_DELTA if is_reasoning else EventType.PLAN_DELTA,
                    content=text,
                )

        async def on_delta(delta: str):
            buffer.append(delta)
            await emit_chunks(splitter.feed(delta))

        await llm_provider.stream_to(
            prompt,
            on_delta=on_delta,
            role=LLMRole.MANAGER,
            model=self._manager_model(state, session),
            temperature=session.models.temperature,
            provider=session.models.manager_provider,
            max_tokens=self._budget(state, session, "plan", prompt, LLMRole.MANAGER),
            data_mode=session.data_mode,
            session_id=session.id,
        )
        await emit_chunks(splitter.flush())
        return "".join(buffer)

    # ------------------------------------------------------------------ #
    # Web search
    # ------------------------------------------------------------------ #
    async def _run_search(self, state: RunState, session: Session, query: str, emitter: Emitter | None):
        # Re-checked here: the mode or permission profile can change between approval and run.
        if not tool_allowed(session.data_mode, "web_search"):
            refusal = tool_refusal("web_search")
            state.warnings.append(refusal)
            await emit(emitter, EventType.WARNING, content=refusal)
            return
        if session.permissions.ruling_for("network") == "deny" and not session.permissions.granted("network", query):
            refusal = denial_reason("network", query, asked=False)
            state.warnings.append(refusal)
            await emit(emitter, EventType.WARNING, content=refusal)
            return
        if not await self._permit(state, session, emitter, "network", query, f"Search the web for: {query}"):
            return

        state.phase = Phase.SEARCHING
        await emit(emitter, EventType.STEP_START, id="search", label=f"Searching: {query}", kind="tool")

        from src.core.tools.search import WebSearchTool

        try:
            results = await asyncio.to_thread(WebSearchTool().search, query)
        except Exception as exc:
            logger.warning("Web search failed", error=str(exc))
            results = []
            warning = f"Web search failed ({exc}); planning continued without it."
            state.warnings.append(warning)
            await emit(emitter, EventType.WARNING, content=warning)

        await emit(emitter, EventType.STEP_END, id="search", ok=bool(results), duration_ms=state.elapsed_ms)

        prompt = create_replan_prompt(state.instruction, results, state.thought)
        state.plan = await self._stream_plan(prompt, session, emitter, state)
        state.analysis.plan.revise(state.plan, why="Plan revised after a web search.")

    # ------------------------------------------------------------------ #
    # The loop
    # ------------------------------------------------------------------ #
    async def _investigate(
        self,
        state: RunState,
        session: Session,
        emitter: Emitter | None,
        previous_code: str | None,
        budget: TierBudget,
        *,
        start_iteration: int = 1,
        force_code: bool = False,
    ):
        """Runs the observe -> decide -> act loop until the agent answers."""
        if settings.SKILLS_ENABLED:
            # The first load embeds every skill: on the event loop it freezes every session.
            await asyncio.to_thread(lambda: skill_registry.any_installed)
        allowed = self._allowed_actions(session, budget)

        for iteration in range(start_iteration, budget.iterations + 1):
            # Checked before the iteration is claimed, never during it: a call
            # in flight is already paid for, and cancelling it would leave the
            # provider mid-generation with nothing to show for the tokens. It
            # also must not increment `iterations_used` first -- the turn would
            # then report an iteration it abandoned before doing any work.
            if iteration > 1 and self._out_of_time(state):
                note = (
                    f"Stopped exploring after {state.elapsed_ms // 1000}s and answered from what was "
                    f"already established. Raise AGENT_TURN_TIMEOUT, or use a smaller model, for a longer run."
                )
                state.warnings.append(note)
                await emit(emitter, EventType.WARNING, content=note)
                logger.info("Turn deadline reached", elapsed_ms=state.elapsed_ms, iteration=iteration)
                break

            state.iterations_used = iteration
            remaining = budget.iterations - iteration

            await emit(
                emitter,
                EventType.ITERATION_START,
                n=iteration,
                budget=budget.iterations,
                mode=state.mode,
            )

            if force_code and iteration == start_iteration:
                decision = Decision(
                    kind=ActionKind.CODE,
                    goal=(state.analysis.open_questions[-1] if state.analysis.open_questions else state.instruction),
                    rationale="The stopping policy found unresolved evidence; investigate it before answering.",
                )
            else:
                decision = await self._decide(state, session, emitter, iteration, remaining, allowed, budget)
            state.any_decision_inferred = state.any_decision_inferred or decision.inferred
            state.action_log.append(
                {
                    "iteration": iteration,
                    "kind": decision.kind.value,
                    "goal": decision.goal,
                    "rationale": decision.rationale,
                    "inferred": decision.inferred,
                }
            )

            await emit(
                emitter,
                EventType.ACTION,
                kind=decision.kind.value,
                goal=decision.goal,
                rationale=decision.rationale,
                inferred=decision.inferred,
            )

            if decision.kind is ActionKind.ANSWER:
                break

            if decision.kind is ActionKind.INSPECT:
                await self._act_inspect(state, session, emitter, decision, budget)
            elif decision.kind is ActionKind.CONSULT:
                await self._act_consult(state, session, emitter, decision, budget)
            elif decision.kind is ActionKind.REFLECT:
                await self._act_reflect(state, session, emitter, decision, budget)
            elif decision.kind is ActionKind.PARALLEL:
                await self._act_parallel(state, session, emitter, decision, previous_code, budget)
                if state.blocked:
                    return
            else:
                await self._act_code(state, session, emitter, decision, previous_code, budget)
                if state.blocked:
                    return

        # Whatever the loop produced is what the answer is built from.
        state.output = state.investigation.executed_output or state.output
        state.code = state.investigation.last_successful_code or state.code

    @staticmethod
    def _confidence_requires_more_work(state: RunState, budget: TierBudget) -> bool:
        """Return whether the policy authorizes another bounded iteration for a named gap.

        Unknown confidence components alone are not a useful task for another model call. A
        continuation requires structured unresolved evidence (an open question, plan uncertainty,
        or unresolved hypothesis), which is the evidence the next action can actually address.
        """
        stop = (state.analysis.confidence or {}).get("stop") or {}
        unresolved_hypotheses = any(
            hypothesis.status == "unresolved" for hypothesis in state.analysis.hypotheses.items.values()
        )
        has_named_gap = bool(
            state.analysis.open_questions or state.analysis.plan.open_uncertainties or unresolved_hypotheses
        )
        return bool(stop.get("should_stop") is False and has_named_gap and state.iterations_used < budget.iterations)

    def _allowed_actions(self, session: Session, budget: TierBudget) -> tuple[ActionKind, ...]:
        """The menu offered this turn.

        Options are removed when they cannot succeed: a session with nothing to
        consult has no use for ``consult``, and a compact-tier model reliably
        wastes a reflection iteration restating the question.

        ``consult`` now has two possible corpora, so it survives either one being
        empty -- a session with no uploaded documents can still reach the
        installed skills, which on a fresh install is the usual case.
        """
        allowed = [ActionKind.INSPECT, ActionKind.CODE, ActionKind.ANSWER]
        if budget.allow_reflection:
            allowed.insert(2, ActionKind.REFLECT)
        if settings.SUBAGENT_ENABLED and budget.allow_subagents and budget.max_subagents >= 2:
            allowed.insert(2, ActionKind.PARALLEL)

        has_documents = settings.CONTEXT_DOCS_ENABLED and session.has_documents
        has_skills = settings.SKILLS_ENABLED and skill_registry.any_installed
        if has_documents or has_skills:
            allowed.insert(2, ActionKind.CONSULT)
        return tuple(allowed)

    async def _decide(
        self,
        state: RunState,
        session: Session,
        emitter: Emitter | None,
        iteration: int,
        remaining: int,
        allowed: tuple[ActionKind, ...],
        budget: TierBudget,
    ) -> Decision:
        """Chooses the next action.

        The first iteration is not put to the model: there is nothing to observe
        yet, so asking costs a round-trip to be told what is already known --
        write the code. In ``fast`` mode that is the only iteration, which makes
        a fast run exactly as cheap as the old single-shot pipeline.
        """
        if iteration == 1:
            if state.route is not None and state.route.workflow is Workflow.INSPECT:
                # A question about the frame's shape is answered from the frame:
                # no code to write, nothing to execute, no model call here.
                return Decision(kind=ActionKind.INSPECT, goal=state.instruction)
            return Decision(kind=ActionKind.CODE, goal=state.instruction)

        # A cached solution is executed, not re-decided.
        if state.from_cache and not state.error:
            return Decision(kind=ActionKind.ANSWER, goal="Report the cached result.")

        # Below the balanced tier the loop decides for itself. See
        # `TierBudget.allow_decisions`: the round-trip is real and the choice is
        # not, so it is made from what actually happened instead.
        if not budget.allow_decisions:
            return self._decide_deterministically(state)

        state.phase = Phase.DECIDING
        await emit(emitter, EventType.STATUS, content="Deciding what to do next", phase=Phase.DECIDING.value)

        prompt = create_decision_prompt(
            instruction=state.instruction,
            plan=self._output_for_model(session, "manager", state.plan),
            transcript=self._output_for_model(session, "manager", state.investigation.render(budget.observation_chars)),
            iteration=iteration,
            remaining=remaining,
            allowed=[kind.value for kind in allowed],
            findings=[self._output_for_model(session, "manager", item) for item in state.investigation.findings],
            max_subagents=budget.max_subagents,
        )

        try:
            raw = await llm_provider.acomplete(
                prompt,
                role=LLMRole.MANAGER,
                model=self._manager_model(state, session),
                temperature=session.models.temperature,
                provider=session.models.manager_provider,
                max_tokens=self._budget(state, session, "decision", prompt, LLMRole.MANAGER),
                data_mode=session.data_mode,
                session_id=session.id,
            )
        except LLMUnavailableError as exc:
            # Losing the manager mid-run should not lose the work already done.
            logger.warning("Manager unavailable mid-loop; answering with what is known")
            await self._report_model_failure(
                state, emitter, "The next step could not be decided, so the investigation stopped early.", exc
            )
            return Decision(kind=ActionKind.ANSWER, goal="Report what has been established.", inferred=True)

        # Parsed from the visible text only. A chain of thought names every
        # option while it weighs them, so parsing the raw response makes the
        # choice a race between whichever keyword the model happened to mention
        # first while deliberating.
        visible = strip_reasoning(raw)

        # On the last iteration the only useful choice is to answer, so it is
        # made here rather than trusted to a model watching its own budget.
        default = self._decide_deterministically(state).kind if remaining > 0 else ActionKind.ANSWER
        decision = parse_decision(visible, allowed=allowed, default=default)
        if remaining <= 0:
            decision.kind = ActionKind.ANSWER
        return decision

    @staticmethod
    def _decide_deterministically(state: RunState) -> Decision:
        """What to do next, read off what has already happened.

        Used as the whole decision on the compact tier, and as the *default* on
        every tier when the model's answer is unparseable. The old default was
        ``code`` unconditionally, which spent another generate-and-execute cycle
        every time a small model returned prose -- so the failure mode of asking
        a weak model to choose was to keep working rather than to stop.

        Succeeding is the signal to stop. An analysis that ran and printed
        something has produced the material an answer is written from; carrying
        on is how a one-step question turns into a four-iteration turn.
        """
        last = state.investigation.steps[-1] if state.investigation.steps else None
        if last is not None and last.ok and (last.observation or "").strip():
            return Decision(
                kind=ActionKind.ANSWER,
                goal="Report the result that has already been computed.",
                inferred=True,
            )
        return Decision(kind=ActionKind.CODE, goal=state.instruction, inferred=True)

    @staticmethod
    def _out_of_time(state: RunState) -> bool:
        """Whether this turn has spent its wall-clock budget."""
        limit = settings.AGENT_TURN_TIMEOUT
        return limit > 0 and state.elapsed_ms >= limit * 1000

    # ------------------------------------------------------------------ #
    # Actions
    # ------------------------------------------------------------------ #
    async def _act_inspect(
        self,
        state: RunState,
        session: Session,
        emitter: Emitter | None,
        decision: Decision,
        budget: TierBudget,
    ):
        """Answers a question about the data's shape without an LLM call.

        Schema, dtypes, null structure and value distributions are facts about a
        frame, not something a model needs to write code to discover. Serving
        them directly makes ``inspect`` free, which is what makes it worth
        offering as an action at all.
        """
        state.phase = Phase.INSPECTING
        await emit(emitter, EventType.STATUS, content="Examining the data", phase=Phase.INSPECTING.value)

        # Sized for the model that will read it: under a schema-only policy with a
        # cloud manager the description keeps the shape and drops every value.
        summary = await asyncio.to_thread(
            session.inspect, decision.goal, budget.max_columns, self._redact_for(session, "manager")
        )

        profile = self._ensure_understanding(state, session)
        notes = understanding.render(profile) if profile else ""
        if notes:
            summary = f"{summary}\n\n{notes}"

        state.investigation.record(
            Step(
                index=state.iterations_used,
                kind=ActionKind.INSPECT,
                goal=decision.goal,
                observation=summary,
                ok=True,
            )
        )
        if state.route is not None and state.route.workflow is Workflow.INSPECT:
            state.output = summary
        await emit(
            emitter,
            EventType.OBSERVATION,
            summary=summary[: budget.observation_chars],
            ok=True,
            truncated=len(summary) > budget.observation_chars,
            chars=len(summary),
        )

    def _reference_documents(self, state: RunState, session: Session, budget: TierBudget, role: str) -> str:
        """Attached documents small enough to hand over whole.

        A glossary that is only found if the manager thinks to ``consult`` it is
        usually not found: the definition it holds changes the first answer.
        Larger documents stay behind retrieval.
        """
        if not settings.CONTEXT_DOCS_ENABLED:
            return ""
        allowance = budget.doc_chunks * settings.CONTEXT_CHUNK_CHARS
        # Room for the untrusted-content wrapper and source label of each one.
        selected = select_small_documents(
            session.documents,
            max_chars=max(0, allowance - 300 * budget.doc_chunks),
            max_documents=budget.doc_chunks,
        )
        rendered_documents: list[str] = []
        size = 0
        for document in selected:
            rendered, decision = render_untrusted_context(
                UntrustedContext(ContextKind.DOCUMENT, document.name, document.text),
                redact_sensitive=self._redact_for(session, role),
            )
            if size + len(rendered) > allowance:
                continue
            rendered_documents.append(rendered)
            size += len(rendered)
            warning = f"Small reference document was quarantined: {document.name}."
            if decision.quarantined and warning not in state.warnings:
                state.warnings.append(warning)
        return "".join(rendered_documents)

    async def _report_embedding_failure(self, state: RunState, emitter: Emitter | None) -> None:
        """Says once per turn that the documents were searched without the chosen embedding model."""
        from src.core.embeddings import embedding_service

        notice = embedding_service.failure_notice()
        if notice and notice not in state.warnings:
            state.warnings.append(notice)
            await emit(emitter, EventType.WARNING, content=notice)

    async def _consult_skills(self, state: RunState, session: Session, emitter: Emitter | None, query: str = "") -> str:
        """Ranks the installed skills against the question and reports what matched.

        Returns the rendered prompt block, and records every match on
        ``state.skills_used`` so the answer can name what informed it. Retrieval
        is deterministic and local -- no LLM call, no network -- so this is safe
        to do on the critical path of a turn.
        """
        if not settings.SKILLS_ENABLED:
            return ""

        try:
            matches = await asyncio.to_thread(skill_registry.search, query or state.instruction)
        except Exception as exc:
            # Retrieval failing must degrade the turn, not end it. Same rule the
            # embeddings service and every other retrieval path here follow.
            logger.warning("Skill retrieval failed", error=str(exc))
            return ""

        for match in matches:
            if match.skill.name not in state.skills_used:
                state.skills_used.append(match.skill.name)
            await emit(
                emitter,
                EventType.SKILL,
                name=match.skill.name,
                description=match.skill.description,
                layer=match.skill.layer.value,
                score=round(match.score, 4),
                phase=state.phase.value,
            )
        raw_block = skill_registry.render_block(matches)
        if not raw_block:
            return ""
        # The registry already applies the configured cap to its surrounding
        # `<skills>` block. Reserve enough of that cap for the fixed authority
        # boundary instead of allowing an untrusted skill to expand the prompt.
        opening, closing = "<skills>\n", "\n</skills>"
        content = raw_block.removeprefix(opening).removesuffix(closing)
        content = content[: max(0, settings.SKILLS_MAX_CHARS - 320)]
        rendered, decision = render_untrusted_context(
            UntrustedContext(ContextKind.SKILL, "installed-skills", content),
            redact_sensitive=self._redact_for(session, "manager"),
        )
        if decision.quarantined:
            state.warnings.append("Installed skill context was quarantined by prompt-injection policy.")
        return f"<skills>\n{rendered.strip()}\n</skills>"

    async def _act_consult(
        self,
        state: RunState,
        session: Session,
        emitter: Emitter | None,
        decision: Decision,
        budget: TierBudget,
    ):
        """Retrieves from the session's reference documents and the installed skills.

        Both, because they answer the same kind of question from different
        places: a data dictionary says what this column means here, a skill says
        how this kind of analysis is done anywhere. The passages are labelled by
        source so the model can attribute what it read rather than treating a
        general practice as a fact about the user's data.
        """
        state.phase = Phase.CONSULTING
        await emit(emitter, EventType.STATUS, content="Consulting reference material", phase=Phase.CONSULTING.value)

        query = decision.goal or state.instruction
        passages = await asyncio.to_thread(session.search_documents, query, budget.doc_chunks)
        if session.has_documents:
            await self._report_embedding_failure(state, emitter)

        sections = []
        for hit in passages:
            rendered, decision = render_untrusted_context(
                UntrustedContext(ContextKind.DOCUMENT, hit.citation.label(), hit.text),
                redact_sensitive=self._redact_for(session, "manager"),
            )
            sections.append(rendered.strip())
            if decision.quarantined:
                state.warnings.append(f"Retrieved document context was quarantined: {hit.citation.label()}.")
            else:
                state.investigation.note_finding(hit.text.strip().splitlines()[0][:200])
            source_id = state.analysis.evidence.add_node(
                "source", hit.citation.label(), **hit.citation.to_dict(), score=hit.score, methods=list(hit.methods)
            )
            state.analysis.evidence_refs.append(source_id)

        skill_matches = []
        if settings.SKILLS_ENABLED:
            try:
                skill_matches = await asyncio.to_thread(skill_registry.search, query)
            except Exception as exc:
                logger.warning("Skill retrieval failed", error=str(exc))

        for match in skill_matches:
            if match.skill.name not in state.skills_used:
                state.skills_used.append(match.skill.name)
            sections.append(f"From skill `{match.skill.name}`:\n{match.text}")
            await emit(
                emitter,
                EventType.SKILL,
                name=match.skill.name,
                description=match.skill.description,
                layer=match.skill.layer.value,
                score=round(match.score, 4),
                phase=Phase.CONSULTING.value,
            )

        if sections:
            body = "\n\n".join(sections)
        else:
            body = "No relevant passage was found in the attached documents or the installed skills."

        state.investigation.record(
            Step(
                index=state.iterations_used,
                kind=ActionKind.CONSULT,
                goal=query,
                observation=body,
                ok=bool(sections),
            )
        )
        await emit(
            emitter,
            EventType.OBSERVATION,
            summary=body[: budget.observation_chars],
            ok=bool(passages),
            truncated=len(body) > budget.observation_chars,
            chars=len(body),
        )

    async def _act_reflect(
        self,
        state: RunState,
        session: Session,
        emitter: Emitter | None,
        decision: Decision,
        budget: TierBudget,
    ):
        """Rewrites the plan from what execution actually showed."""
        state.phase = Phase.REFLECTING
        await emit(emitter, EventType.STATUS, content="Revising the plan", phase=Phase.REFLECTING.value)

        prompt = create_reflection_prompt(
            state.instruction,
            self._output_for_model(session, "manager", state.plan),
            self._output_for_model(session, "manager", state.investigation.render(budget.observation_chars)),
        )
        try:
            revised = await llm_provider.acomplete(
                prompt,
                role=LLMRole.MANAGER,
                model=self._manager_model(state, session),
                temperature=session.models.temperature,
                provider=session.models.manager_provider,
                max_tokens=self._budget(state, session, "plan", prompt, LLMRole.MANAGER),
                data_mode=session.data_mode,
                session_id=session.id,
            )
        except LLMUnavailableError as exc:
            await self._report_model_failure(state, emitter, "The plan could not be revised.", exc)
            return

        # The revised plan replaces `state.plan`, which every later prompt
        # embeds, so a chain of thought left in here is paid for repeatedly.
        revised = strip_reasoning(revised)
        if not revised:
            return

        previous, state.plan = state.plan, revised
        lead = revised.splitlines()[0].strip() if revised.splitlines() else ""
        if lead:
            state.investigation.note_finding(lead)
        state.analysis.plan.revise(revised, why=lead or "Plan revised from what execution showed.")

        state.investigation.record(
            Step(
                index=state.iterations_used,
                kind=ActionKind.REFLECT,
                goal=decision.goal or "Revise the plan",
                observation=revised,
                ok=True,
            )
        )
        await emit(emitter, EventType.PLAN_REVISED, plan=revised, why=lead, previous=previous)

    @staticmethod
    def _split_subgoals(goal: str, budget: TierBudget) -> list[str]:
        """Parses the ``|``-delimited sub-questions off a ``parallel`` decision's goal.

        Never raises. Fewer than two usable parts is treated as a malformed
        choice by the caller, the same way an unparseable decision anywhere
        else in the loop falls back to a default rather than failing.

        Splits on ``" | "`` (with the spaces the decision prompt specifies),
        not a bare ``|`` -- a goal like "count rows where status matches A|B"
        would otherwise be read as two sub-goals instead of one.
        """
        parts = [part.strip() for part in re.split(r"\s+\|\s+", goal or "")]
        seen: list[str] = []
        for part in parts:
            if part and part not in seen:
                seen.append(part)
        return seen[: max(0, budget.max_subagents)]

    async def _act_parallel(
        self,
        state: RunState,
        session: Session,
        emitter: Emitter | None,
        decision: Decision,
        previous_code: str | None,
        budget: TierBudget,
    ):
        """Fans one step out into isolated, concurrent subagents.

        Real concurrency needs one runtime per branch -- the daemon protocol is
        single-in-flight, so multiplexing calls into one session's own daemon
        is not an option (see `tools/daemon.py`). Each branch gets its own
        bounded, deterministic budget: no decision or verification round-trip
        inside it, since the *parent* verifies once at the end over everything
        folded back (`_verify`/`check_grounding` need no changes for that to
        cover a subagent's numbers -- see the `Step.observation` built below).
        A branch that fails or times out contributes nothing rather than a
        half-written step, the same "everything degrades" rule the rest of the
        loop already follows.
        """
        subgoals = self._split_subgoals(decision.goal, budget)
        if len(subgoals) < 2:
            # Not actually parallelizable -- `parallel` was chosen without a
            # usable `|`-delimited goal. Degrade to a plain code step rather
            # than failing the turn or spawning one pointless subagent.
            await self._act_code(state, session, emitter, decision, previous_code, budget)
            return

        state.phase = Phase.INVESTIGATING_PARALLEL
        await emit(
            emitter,
            EventType.STATUS,
            content=f"Investigating {len(subgoals)} sub-questions in parallel",
            phase=Phase.INVESTIGATING_PARALLEL.value,
        )

        remaining_iterations = max(1, budget.iterations - state.iterations_used)
        # `max(1, ...)` even though the config validator already floors
        # SUBAGENT_MAX_ITERATIONS to 1: this is the computation that would
        # otherwise start a branch, hand it zero iterations, and have it fold
        # back nothing -- silent data loss rather than a visible failure --
        # if either input to `min()` were ever 0 by some path the validator
        # doesn't cover.
        child_budget = replace(
            budget,
            iterations=max(1, min(settings.SUBAGENT_MAX_ITERATIONS, remaining_iterations)),
            allow_decisions=False,
            allow_verification=False,
            allow_reflection=False,
        )

        group = f"parallel-{state.iterations_used}"
        inprocess = runtime_backend.active_backend() == "inprocess"
        sequential = inprocess or subagent_manager.recommended_concurrency(session, len(subgoals)) == 1
        # The child id is qualified by `group`, not just the branch label: a
        # second `parallel` decision later in the same turn reuses "sub1",
        # and an unqualified id would collide with the first branch's still
        # -- or already -- torn-down workspace and usage-ledger bucket.
        branches = [
            (f"sub{index + 1}", subgoal, session.spawn_subagent_id(f"{group}-sub{index + 1}"))
            for index, subgoal in enumerate(subgoals)
        ]

        for branch, subgoal, _ in branches:
            await emit(emitter, EventType.SUBAGENT_START, branch=branch, goal=subgoal, group=group)

        async def run_one(branch: str, child_id: str, subgoal: str) -> SubagentResult:
            return await self._run_subagent(state, session, emitter, branch, child_id, subgoal, child_budget)

        results: list[SubagentResult | BaseException | None]
        if sequential:
            # inprocess has no per-call isolation (a single, process-global
            # matplotlib/pyplot state, among other things) -- it is dev/test
            # only, so branches run one at a time through the identical code
            # path rather than adding locking machinery to `execution.py` for
            # a backend that never promised isolation in the first place.
            results = []
            for branch, subgoal, child_id in branches:
                try:
                    results.append(await run_one(branch, child_id, subgoal))
                except Exception as exc:  # noqa: BLE001 - folded into a failed branch below
                    results.append(exc)
        else:
            deadline = settings.SUBAGENT_TIMEOUT
            if settings.AGENT_TURN_TIMEOUT > 0:
                deadline = min(deadline, max(10.0, settings.AGENT_TURN_TIMEOUT - state.elapsed_ms / 1000))
            tasks = [
                asyncio.ensure_future(run_one(branch, child_id, subgoal)) for branch, subgoal, child_id in branches
            ]
            try:
                results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=deadline)
            except TimeoutError:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                results = [
                    task.result() if task.done() and not task.cancelled() and task.exception() is None else None
                    for task in tasks
                ]

        summary_lines: list[str] = []
        route_results: list[competing.RouteResult] = []
        for (branch, subgoal, child_id), result in zip(branches, results, strict=True):
            # Registered -- and its usage read -- whether or not the branch
            # finished: a timeout or an exception can still land after it has
            # already spent a call or two, and that cost is real even though
            # the branch contributed no `Step`.
            state.subagent_ids.append(child_id)
            branch_usage = usage_ledger.totals(child_id)
            if isinstance(result, BaseException) or result is None:
                reason = str(result) if isinstance(result, BaseException) else "did not finish in time"
                summary_lines.append(f"[{branch}] did not complete: {reason}")
                route_results.append(competing.RouteResult(branch, competing.detect_method(subgoal), "", False))
                await emit(
                    emitter,
                    EventType.SUBAGENT_END,
                    branch=branch,
                    group=group,
                    ok=False,
                    cost_usd=branch_usage.get("cost_usd"),
                    total_tokens=branch_usage.get("total_tokens", 0),
                    calls=branch_usage.get("calls", 0),
                )
            else:
                observation = result.investigation.executed_output or "No output was produced."
                route_results.append(
                    competing.RouteResult(
                        branch,
                        competing.detect_method(subgoal),
                        observation,
                        result.ok,
                        code=result.investigation.last_successful_code or "",
                    )
                )
                state.investigation.record(
                    Step(
                        index=state.iterations_used,
                        kind=ActionKind.CODE,
                        goal=f"[{branch}] {subgoal}",
                        observation=observation,
                        ok=result.ok,
                        code=result.investigation.last_successful_code,
                    )
                )
                for finding in result.investigation.findings:
                    state.investigation.note_finding(finding)
                for assumption in result.investigation.assumptions:
                    state.investigation.note_assumption(assumption)
                state.warnings.extend(result.warnings)
                state.artifacts.extend(result.artifacts)
                first_line = observation.strip().splitlines()[0][:120] if observation.strip() else ""
                status = "completed" if result.ok else "failed"
                summary_lines.append(f"[{branch}] {status}: {first_line}")
                await emit(
                    emitter,
                    EventType.SUBAGENT_END,
                    branch=branch,
                    group=group,
                    ok=result.ok,
                    cost_usd=branch_usage.get("cost_usd"),
                    total_tokens=branch_usage.get("total_tokens", 0),
                    calls=branch_usage.get("calls", 0),
                )
            session.release_subagent_runtime(child_id)

        completed = sum(
            1 for result in results if not isinstance(result, BaseException) and result is not None and result.ok
        )
        summary = f"{completed}/{len(branches)} sub-investigations completed:\n" + "\n".join(summary_lines)
        await emit(
            emitter,
            EventType.OBSERVATION,
            summary=summary[: budget.observation_chars],
            ok=completed > 0,
            truncated=len(summary) > budget.observation_chars,
            chars=len(summary),
            # The top-level `action` frame fires before this handler even
            # computes `group` (it's emitted generically in `_investigate`
            # before dispatch), so this is the only frame that can carry it --
            # a client associates the trail entry with its branches from here.
            group=group,
        )

        if budget.tier == "full" and competing.is_high_impact_or_ambiguous(state.analysis.objective):
            await self._compare_routes(state, session, emitter, route_results, group)

    @staticmethod
    async def _compare_routes(
        state: RunState,
        session: Session,
        emitter: Emitter | None,
        route_results: list[competing.RouteResult],
        group: str,
    ) -> None:
        """Phase 8: when a `parallel` fan-out ran competing routes on a high-impact or
        ambiguous objective, compares what came back deterministically -- see
        `analysis.competing.compare_routes`. Never picks a winner silently."""
        if len(route_results) < 2:
            return
        comparison = competing.compare_routes(route_results, df=session.df)
        state.analysis.route_comparisons.append(comparison.to_dict())
        await emit(
            emitter,
            EventType.ROUTE_COMPARISON,
            group=group,
            verdict=comparison.verdict,
            routes=comparison.routes,
            agreement_detail=comparison.agreement_detail,
            more_appropriate=comparison.more_appropriate,
            why=comparison.why,
            residual_uncertainty=comparison.residual_uncertainty,
        )

    async def _run_subagent(
        self,
        parent_state: RunState,
        session: Session,
        emitter: Emitter | None,
        branch: str,
        child_id: str,
        goal: str,
        budget: TierBudget,
    ) -> SubagentResult:
        """Runs one bounded, deterministic mini-loop for a single sub-question.

        Reuses `_act_code` verbatim against a `SubagentSession` proxy and a
        branch-tagged emitter, so every frame it emits, every consent check it
        makes and every dollar it spends is indistinguishable in *kind* from
        the main loop's own -- only tagged with `branch` (frames), or booked
        under a different id (cost; permission grants stay session-wide by
        design, see `SubagentSession`). Deterministic like the compact tier:
        the model is not asked to choose an action inside a branch, since the
        round-trip is real and the choice is not what a branch needs.
        """
        # Off the event loop, and here rather than in `spawn_subagent_id`, so
        # that under real concurrency each branch's copy proceeds on its own
        # thread instead of serialising every branch's disk I/O onto whichever
        # coroutine minted the ids first.
        await session.prepare_subagent_workspace(child_id)
        child_session = session.subagent(child_id)
        child_state = RunState(instruction=goal, mode="auto", can_prompt=parent_state.can_prompt)
        branch_emitter = BranchEmitter(emitter, branch)
        decision = Decision(kind=ActionKind.CODE, goal=goal)

        for i in range(1, budget.iterations + 1):
            child_state.iterations_used = i
            await emit(branch_emitter, EventType.ITERATION_START, n=i, budget=budget.iterations, mode=child_state.mode)
            await emit(
                branch_emitter,
                EventType.ACTION,
                kind=decision.kind.value,
                goal=decision.goal,
                rationale=decision.rationale,
                inferred=decision.inferred,
            )
            # `SubagentSession` is a structural proxy, not a `Session` subclass
            # -- `_act_code` only ever touches the attributes it forwards or
            # overrides, so this is sound at runtime; `cast` tells the checker
            # what duck typing already guarantees.
            await self._act_code(child_state, cast("Session", child_session), branch_emitter, decision, None, budget)
            if child_state.blocked:
                break
            last = child_state.investigation.steps[-1] if child_state.investigation.steps else None
            if last is not None and last.ok and (last.observation or "").strip():
                break
            decision = Decision(kind=ActionKind.CODE, goal=goal, rationale="Retrying after a failed attempt.")

        last = child_state.investigation.steps[-1] if child_state.investigation.steps else None
        return SubagentResult(
            branch=branch,
            goal=goal,
            investigation=child_state.investigation,
            ok=bool(last and last.ok),
            warnings=child_state.warnings,
            artifacts=child_state.artifacts,
        )

    @staticmethod
    def _ensure_understanding(state: RunState, session: Session) -> dict[str, Any] | None:
        """Computes the turn's data-understanding profile once, cached on `state.analysis`.

        Built on the catalog already profiled at upload, so this costs no LLM round trip and is
        safe to run before the very first prompt of a turn -- unlike `_verify` or code generation,
        nothing here waits on a model. Resolves a target (from an explicit "predict/target/
        classify <column>" phrase in the instruction) and a time column (the one column already
        profiled as temporal) so leakage and temporal checks actually fire in the live loop --
        both stay `None`, and both checks stay silent, rather than guess.

        Phase 14: also cached across turns, keyed by every loaded table's content hash plus the
        resolved target/time_column/analytical_type -- `understand()` is a pure function of these,
        so a repeated turn against unchanged data reuses the result instead of rescanning a
        dataframe that has not moved (`understanding.cache_key`, `session.*_understanding` cache).
        """
        if state.analysis.understanding is not None:
            return state.analysis.understanding
        if session.df is None:
            return None
        try:
            objective = state.analysis.objective
            objective.resolve_variables(session.df.columns)
            target = (objective.likely_variables.get("dependent") or [None])[0]
            time_column = understanding.resolve_time_column(session.catalog)
            table_hashes = tuple((handle.table_key, handle.content_hash) for handle in session.datasets.values())
            key = understanding.cache_key(
                table_hashes, target=target, time_column=time_column, analytical_type=objective.analytical_type
            )
            cached = session.get_cached_understanding(key)
            if cached is not None:
                state.analysis.understanding = cached
                return cached
            result = understanding.understand(
                session.df,
                tables=session.tables,
                catalog=session.catalog,
                target=target,
                time_column=time_column,
                analytical_type=objective.analytical_type,
            )
            session.cache_understanding(key, result)
            state.analysis.understanding = result
        except Exception as exc:
            logger.error("Could not compute data understanding", error=str(exc))
            state.analysis.understanding = {}
        return state.analysis.understanding

    @staticmethod
    def _record_execution_evidence(state: RunState, session: Session, goal: str) -> None:
        """Wires one successful step into the provenance graph: dataset -> code -> execution.

        Never allowed to cost a turn that already produced a result -- a hashing failure on an
        exotic dtype is bookkeeping's problem, not the analysis's.
        """
        try:
            graph = state.analysis.evidence
            handle = session.active_handle
            dataset_id = graph.ensure_dataset(handle.content_hash, handle.name) if handle is not None else None
            step_id = graph.add_node("step", goal)
            code_id = graph.add_node("code", goal, code=state.code)
            execution_id = graph.add_node("execution", goal, output=state.output[:2000])
            result_id = graph.add_node("result", goal, output=state.output[:2000])
            objective_id = graph.last("objective")
            if objective_id:
                graph.add_edge(objective_id, step_id, "informs")
            graph.add_edge(step_id, code_id, "informs")
            graph.add_edge(code_id, execution_id, "produced")
            graph.add_edge(execution_id, result_id, "produced")
            if dataset_id:
                graph.add_edge(dataset_id, execution_id, "derived_from")
            state.analysis.evidence_refs.extend((execution_id, result_id))
        except Exception as exc:
            logger.error("Could not record execution evidence", error=str(exc))

    async def _act_code(
        self,
        state: RunState,
        session: Session,
        emitter: Emitter | None,
        decision: Decision,
        previous_code: str | None,
        budget: TierBudget,
    ):
        """Writes and runs Python for one subgoal, correcting on failure."""
        goal = decision.goal or state.instruction
        state.error = None
        state.retry_count = 0

        while True:
            await self._generate(state, session, emitter, previous_code, goal, budget)
            if state.error and not state.code:
                state.investigation.record(
                    Step(
                        index=state.iterations_used,
                        kind=ActionKind.CODE,
                        goal=goal,
                        observation=state.error,
                        ok=False,
                    )
                )
                return

            if not await self._permit_install(state, session, emitter, state.code):
                state.investigation.record(
                    Step(
                        index=state.iterations_used,
                        kind=ActionKind.CODE,
                        goal=goal,
                        observation=state.warnings[-1] if state.warnings else "Permission declined.",
                        ok=False,
                        code=state.code,
                    )
                )
                # Not `state.blocked`: the turn continues and the loop can try a
                # route that does not need the library, the same way it routes
                # around a step that failed for any other reason.
                return

            result = await self._execute(state, session, emitter)

            if result.blocked and result.blocked_paths:
                if await self._permit_paths(state, session, emitter, result.blocked_paths):
                    result = await self._execute(state, session, emitter)

            if result.static_guard_rejection:
                # A static refusal describes invalid generated code, not an
                # ungranted permission. CodeExecutor has stopped the program
                # before it reaches any runtime, so ask the worker to correct it.
                result.output = (
                    f"CodeGuard refused this generated code: {result.blocked_reason}. "
                    "Remove the refused construct and solve the task with the preloaded `df` "
                    "and `tables[...]`; do not import or call the refused capability."
                )
                result.blocked = False
                result.retryable_error = True

            if result.blocked:
                state.blocked = True
                state.output = result.output
                state.answer = result.output
                return

            if result.ok:
                # Clearing the error here is what makes caching and trajectory
                # learning fire after a successful self-heal.
                state.error = None
                state.output = result.output
                state.image = result.image or state.image
                state.warnings.extend(result.warnings)
                for note in assumptions_from_code(state.code):
                    state.investigation.note_assumption(note)
                    await emit(emitter, EventType.ASSUMPTION, text=note, kind="code")

                state.investigation.record(
                    Step(
                        index=state.iterations_used,
                        kind=ActionKind.CODE,
                        goal=goal,
                        observation=result.output,
                        ok=True,
                        code=state.code,
                        duration_ms=state.execution_durations_ms[-1] if state.execution_durations_ms else 0,
                        retries=state.retry_count,
                    )
                )
                self._record_execution_evidence(state, session, goal)
                await emit(
                    emitter,
                    EventType.OBSERVATION,
                    summary=result.output[: budget.observation_chars],
                    ok=True,
                    truncated=len(result.output) > budget.observation_chars,
                    chars=len(result.output),
                )

                # Save iteration checkpoint after successful execution
                checkpoint = IterationCheckpoint(
                    iteration=state.iterations_used,
                    code=state.code,
                    output=state.output,
                    confidence=0.0,
                    verified=False,
                )
                state.checkpoints.append(checkpoint)

                return

            state.failed_code = state.code
            state.failed_error = result.output
            state.error = result.output
            state.retry_count += 1
            state.retries_total += 1
            state.from_cache = False

            if state.retry_count > settings.MAX_CORRECTION_RETRIES:
                state.output = result.output
                logger.warning("Exhausted correction retries", attempts=state.retry_count)
                state.investigation.record(
                    Step(
                        index=state.iterations_used,
                        kind=ActionKind.CODE,
                        goal=goal,
                        observation=result.output,
                        ok=False,
                        code=state.code,
                    )
                )
                await emit(
                    emitter,
                    EventType.OBSERVATION,
                    summary=result.output[: budget.observation_chars],
                    ok=False,
                    truncated=False,
                    chars=len(result.output),
                )
                # The loop continues: a failed sub-task is information, and the
                # agent can route around it on the next iteration.
                return

            state.phase = Phase.CORRECTING
            await emit(
                emitter,
                EventType.STATUS,
                content=f"Fixing an execution error (attempt {state.retry_count} of {settings.MAX_CORRECTION_RETRIES})",
                phase=Phase.CORRECTING.value,
            )

    async def _generate(
        self,
        state: RunState,
        session: Session,
        emitter: Emitter | None,
        previous_code: str | None,
        goal: str,
        budget: TierBudget,
    ):
        if state.from_cache and state.code and not state.error:
            await emit(emitter, EventType.CODE, content=state.code, language="python", cached=True)
            return

        state.phase = Phase.GENERATING
        step_id = f"code-{state.iterations_used}-{state.retry_count}"
        await emit(emitter, EventType.STEP_START, id=step_id, label="Writing Python", kind="code")
        await emit(emitter, EventType.STATUS, content="Writing Python", phase=Phase.GENERATING.value)

        instruction = goal
        if state.investigation.steps:
            # Prior results are carried in full rather than as a 200-character
            # comment, which is what previously made later steps guess at values
            # earlier steps had already computed.
            instruction = (
                f"Overall question: {state.instruction}\n\n"
                f"Work already done:\n{self._output_for_model(session, 'worker', state.investigation.render(budget.observation_chars))}\n\n"
                f"Your task now: {goal}\n\n"
                "Variables defined by earlier successful steps are still in scope. "
                "Write code for THIS task only."
            )

        columns = [str(c) for c in session.df.columns]
        negative = await asyncio.to_thread(context_retriever.retrieve_trajectories, state.instruction, columns)
        negative_example = runtime_backend.rebind_workspace_paths(negative.text, session.id) if negative else None

        # Stored examples can carry another session's workspace path the same
        # way a cached solution can (see rebind_workspace_paths) -- spliced
        # in as an <avoid_this>/few-shot block, a small model can imitate the
        # literal path into otherwise-fresh code rather than treat it as
        # illustrative.
        few_shot_examples = await asyncio.to_thread(self.feedback.get_similar_examples, state.instruction)
        for example in few_shot_examples:
            if example.get("code"):
                example["code"] = runtime_backend.rebind_workspace_paths(example["code"], session.id)
                example["code"] = self._code_for_model(session, "worker", example["code"])
            if example.get("task"):
                example["task"] = self._code_for_model(session, "worker", example["task"])

        reference_documents = self._reference_documents(state, session, budget, "worker")

        # Code written earlier can quote values this destination must not see.
        # They are numbered, so revised code still carries them back here.
        placeholders: dict[str, str] = {}

        def safe_code(text: str | None) -> str | None:
            return self._code_for_model(session, "worker", text, placeholders=placeholders) if text else text

        prompt = create_prompt(
            instruction,
            session.df,
            plan=self._output_for_model(session, "worker", state.plan),
            previous_error=self._output_for_model(session, "worker", state.error, error=True),
            catalog=session.catalog,
            few_shot_examples=few_shot_examples,
            previous_code=safe_code(previous_code)
            if self.is_visual_revision(state.instruction, previous_code)
            else None,
            session_id=session.id,
            negative_example=safe_code(negative_example),
            max_columns=budget.max_columns,
            redact=self._redact_for(session, "worker"),
            understanding=self._ensure_understanding(state, session),
            failed_code=safe_code(state.failed_code),
            tables=session.tables,
            active_table_key=session.active_handle.table_key if session.active_handle else None,
            reference_documents=reference_documents,
        )

        raw = await llm_provider.acomplete(
            prompt,
            role=LLMRole.WORKER,
            model=session.models.worker,
            temperature=session.models.temperature,
            provider=session.models.worker_provider,
            max_tokens=self._budget(state, session, "code", prompt, LLMRole.WORKER),
            data_mode=session.data_mode,
            session_id=session.id,
        )
        state.code = restore_placeholders(self._extract_code(raw), placeholders)
        if not state.code and settings.resolve_provider(session.models.worker_provider) in LOCAL_PROVIDERS:
            nudge = (
                f"{prompt}\n\nYour previous reply contained no Python code. "
                "Output ONLY one ```python ... ``` block solving the task using `df` and `tables`."
            )
            raw = await llm_provider.acomplete(
                nudge,
                role=LLMRole.WORKER,
                model=session.models.worker,
                temperature=session.models.temperature,
                provider=session.models.worker_provider,
                max_tokens=self._budget(state, session, "code", nudge, LLMRole.WORKER),
                data_mode=session.data_mode,
                session_id=session.id,
            )
            state.code = restore_placeholders(self._extract_code(raw), placeholders)

        await emit(emitter, EventType.STEP_END, id=step_id, ok=bool(state.code), duration_ms=state.elapsed_ms)
        if state.code:
            await emit(emitter, EventType.CODE, content=state.code, language="python", cached=False)
        else:
            state.error = "The model did not return any code."

    @staticmethod
    def _extract_code(response: str) -> str:
        """Pulls the python block out of a model response.

        Reasoning is removed *first*, and that ordering is the whole point: a
        model thinking out loud drafts code inside ``<think>``, discards it, and
        writes the real answer afterwards -- while this takes the **first**
        fenced block it finds. Searching the raw response therefore runs the
        draft the model already rejected.
        """
        response = strip_reasoning(response)
        fenced = re.search(r"```(?:python|py)?\s*\n(.*?)```", response, re.DOTALL)
        if fenced:
            extracted = fenced.group(1).strip()
        else:
            stripped = response.strip()
            if stripped.startswith("```"):
                lines = stripped.splitlines()
                if lines:
                    lines = lines[1:]
                if lines and lines[-1].strip().startswith("```"):
                    lines = lines[:-1]
                extracted = "\n".join(lines).strip()
            else:
                extracted = stripped

        # Remove standalone leading language header lines (e.g. "python", "py", "```python")
        lines = extracted.splitlines()
        while lines and lines[0].strip().lower() in ("python", "py", "```python", "```py", "```"):
            lines = lines[1:]
        return "\n".join(lines).strip()

    async def _execute(self, state: RunState, session: Session, emitter: Emitter | None) -> ExecutionResult:
        started = time.perf_counter()
        state.phase = Phase.EXECUTING
        step_id = f"run-{state.iterations_used}-{state.retry_count}"
        await emit(emitter, EventType.STEP_START, id=step_id, label="Running code", kind="execute")
        await emit(emitter, EventType.STATUS, content="Running code in the sandbox", phase=Phase.EXECUTING.value)

        # Remove a stale chart so a failed run cannot present the previous plot.
        plot_path = session.workspace / "plot.html"
        plot_path.unlink(missing_ok=True)

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[str] = asyncio.Queue()

        def on_stdout(chunk: str):
            # Called from the executor thread; hop back onto the loop safely.
            loop.call_soon_threadsafe(queue.put_nowait, chunk)

        async def drain():
            while True:
                chunk = await queue.get()
                if chunk == "":
                    return
                await emit(emitter, EventType.STDOUT, content=chunk)

        drainer = asyncio.ensure_future(drain())
        try:
            result = await asyncio.to_thread(
                session.executor.execute,
                state.code,
                session.df,
                on_stdout,
                session.tables,
                session.permissions.extra_roots,
            )
        finally:
            loop.call_soon_threadsafe(queue.put_nowait, "")
            _ = await drainer

        if settings.PLOT_FORMAT == "html" and plot_path.exists():
            state.artifacts.append({"kind": "plot_html", "name": "plot.html", "session_scoped": True})
            await emit(emitter, EventType.ARTIFACT, kind="plot_html", name="plot.html")
            result.image = None
        elif result.image:
            state.artifacts.append({"kind": "plot_png", "name": "plot.png"})
            await emit(emitter, EventType.ARTIFACT, kind="plot_png", name="plot.png", data=result.image)

        for warning in result.warnings:
            await emit(emitter, EventType.WARNING, content=warning)

        duration_ms = int((time.perf_counter() - started) * 1000)
        state.execution_durations_ms.append(duration_ms)
        state.tool_calls.append({"tool": "code_executor", "ok": result.ok, "duration_ms": duration_ms})
        if not result.ok:
            state.failures.append(result.output[:500])

        await emit(emitter, EventType.STEP_END, id=step_id, ok=result.ok, duration_ms=state.elapsed_ms)
        return result

    # ------------------------------------------------------------------ #
    # Verification
    # ------------------------------------------------------------------ #
    async def _verify(self, state: RunState, session: Session, emitter: Emitter | None, budget: TierBudget):
        """Re-derives the headline result by a different route.

        A wrong join grain, a filter in the wrong order or a mean over the wrong
        denominator all produce confident, plausible, wrong numbers that no
        self-review catches -- because the model reviewing is the model that made
        the mistake. An independent recomputation does catch them.

        Phase 14: skips the LLM call and the second execution entirely when this exact code
        already ran against this exact dataset earlier this session (`session.*_verification`
        cache, keyed on the code and the active dataset's content hash) -- re-deriving a result
        that is guaranteed identical is a model call that would buy nothing.
        """
        if not settings.AGENT_VERIFY or not budget.allow_verification:
            return
        if state.route is not None and not state.route.verify:
            return
        if state.blocked or state.error or not state.code or state.from_cache:
            return

        handle = session.active_handle
        table_state = "|".join(f"{t.table_key}:{t.content_hash}" for _, t in sorted(session.datasets.items()))
        reference_documents = self._reference_documents(state, session, budget, "worker")
        redacted_output = self._output_for_model(session, "worker", state.output, error=bool(state.error))
        verification_key = hashlib.blake2b(
            json.dumps(
                {
                    "code": state.code,
                    "output": redacted_output,
                    "active_table": handle.table_key if handle else "",
                    "tables": table_state,
                    "docs": reference_documents,
                },
                sort_keys=True,
            ).encode(),
            digest_size=12,
        ).hexdigest()
        cached = session.get_cached_verification(verification_key)

        if cached is None and self._out_of_time(state):
            # A second code generation *and* a second execution. It is the most
            # expensive thing left in the turn, so it is the first thing a
            # deadline gives up -- unless a cache hit already made it free.
            logger.info("Skipping verification, turn deadline reached", elapsed_ms=state.elapsed_ms)
            return

        state.phase = Phase.VERIFYING
        await emit(emitter, EventType.STEP_START, id="verify", label="Verifying the result", kind="verify")
        await emit(emitter, EventType.STATUS, content="Verifying the result", phase=Phase.VERIFYING.value)

        if cached is not None:
            status, detail = cached
        else:
            try:
                verification_prompt = create_verification_prompt(
                    state.instruction,
                    self._code_for_model(session, "worker", state.code),
                    redacted_output,
                    reference_documents=reference_documents,
                )
                raw = await llm_provider.acomplete(
                    verification_prompt,
                    role=LLMRole.WORKER,
                    model=session.models.worker,
                    temperature=session.models.temperature,
                    provider=session.models.worker_provider,
                    max_tokens=self._budget(state, session, "code", verification_prompt, LLMRole.WORKER),
                    data_mode=session.data_mode,
                    session_id=session.id,
                )
            except LLMUnavailableError as exc:
                await self._report_model_failure(state, emitter, "The result was not independently verified.", exc)
                await emit(emitter, EventType.STEP_END, id="verify", ok=False, duration_ms=state.elapsed_ms)
                return

            code = self._extract_code(raw)
            if not code:
                await emit(emitter, EventType.STEP_END, id="verify", ok=False, duration_ms=state.elapsed_ms)
                return

            # Verification is independently generated code, so it can want a library
            # the analysis itself did not. Gating it here is what stops the check
            # being a way round the gate on the thing it is checking.
            if not await self._permit_install(state, session, emitter, code):
                await emit(emitter, EventType.STEP_END, id="verify", ok=False, duration_ms=state.elapsed_ms)
                return

            result = await asyncio.to_thread(
                session.executor.execute, code, session.df, None, session.tables, session.permissions.extra_roots
            )
            output = (result.output or "").strip()

            if not result.ok:
                # A verification that cannot run says nothing about the analysis, and might
                # succeed on a retry -- never cached, unlike a definitive marker below.
                status, detail = "inconclusive", "The verification step could not be executed."
            elif MISMATCH_MARKER in output:
                status, detail = "mismatch", output
                if state.best_checkpoint:
                    logger.warning(
                        "quality_rollback",
                        from_iteration=state.iterations_used,
                        to_iteration=state.best_checkpoint.iteration,
                        reason="verification_mismatch",
                    )
                    state.code = state.best_checkpoint.code
                    state.output = state.best_checkpoint.output
                    state.warnings.append(
                        "Independent verification disagreed with the analysis. The result below is not trustworthy. "
                        f"Rolled back from iteration {state.iterations_used} to verified "
                        f"iteration {state.best_checkpoint.iteration}."
                    )
                else:
                    state.warnings.append(
                        "Independent verification disagreed with the analysis. The result below is not trustworthy."
                    )
                session.cache_verification(verification_key, (status, detail))
            elif VERIFIED_MARKER in output:
                status, detail = "verified", output
                session.cache_verification(verification_key, (status, detail))
                if state.checkpoints:
                    state.checkpoints[-1].verified = True
                    state.best_checkpoint = state.checkpoints[-1]
            else:
                status, detail = "inconclusive", output

        state.verification = detail
        state.verification_status = status
        self._record_validation_evidence(state, status, detail)
        ctx = ValidationContext(
            instruction=state.instruction,
            plan=state.plan,
            code=state.code,
            output=state.output,
            df=session.df,
            tables=session.tables,
            understanding=state.analysis.understanding,
            method=competing.detect_method(state.code),
            recomputation_status=status,
            recomputation_detail=detail,
        )
        self._run_validators(state, ctx, session)
        state.tool_calls.append({"tool": "validation_registry", "count": len(state.analysis.validations)})
        await self._run_critic(state, ctx, emitter)
        await self._compute_confidence(state, session, status, budget, emitter)
        await emit(emitter, EventType.VERIFICATION, status=status, detail=detail[:2000])
        await emit(emitter, EventType.STEP_END, id="verify", ok=status != "mismatch", duration_ms=state.elapsed_ms)

    @staticmethod
    async def _compute_confidence(
        state: RunState, session: Session, status: str, budget: TierBudget, emitter: Emitter | None
    ) -> None:
        """Phase 9: rolls this turn's already-computed evidence into an explainable confidence
        verdict -- see `analysis.confidence.compute`. Reported alongside a stop-policy check
        (`analysis.stopping.decide`), which controls whether the bounded investigation loop gets
        another evidence-gathering iteration."""
        handle = session.active_handle
        completeness = handle.profile.get("global_quality", {}).get("completeness_score") if handle else None
        row_count = len(session.df) if session.df is not None else None
        route_verdict = state.analysis.route_comparisons[-1]["verdict"] if state.analysis.route_comparisons else None
        AnalysisOrchestrator._sync_plan_hypotheses(state)
        AnalysisOrchestrator._update_hypotheses(state, status)
        unresolved = (
            len(state.analysis.open_questions)
            + sum(1 for entry in state.analysis.critic_findings if entry["severity"] == "error")
            + sum(1 for hyp in state.analysis.hypotheses.items.values() if hyp.status == "unresolved")
        )
        ctx = confidence.ConfidenceContext(
            completeness_score=completeness,
            row_count=row_count,
            verification_status=status,
            route_comparison_verdict=route_verdict,
            has_sensitivity_finding=any(entry["validator"] == "sensitivity" for entry in state.analysis.validations),
            has_wrong_test_finding=any(entry["category"] == "wrong_test" for entry in state.analysis.critic_findings),
            unresolved_count=unresolved,
            decision_inferred=state.any_decision_inferred,
        )
        result = confidence.compute(ctx)
        stop = stopping.decide(
            result,
            iterations_used=state.iterations_used,
            iterations_budget=budget.iterations,
            validated=status == "verified",
        )
        state.analysis.confidence = {**result.to_dict(), "stop": stop.to_dict()}
        state.tool_calls.append(
            {"tool": "confidence", "verdict": result.verdict, "stop": stop.should_stop, "reason": stop.reason}
        )
        await emit(
            emitter,
            EventType.CONFIDENCE,
            verdict=result.verdict,
            components=[component.to_dict() for component in result.components],
            reasons=result.reasons,
            stop_reason=stop.reason,
            stop_detail=stop.detail,
        )

    @staticmethod
    def _run_validators(state: RunState, ctx: ValidationContext, session: Session) -> None:
        """Runs the tier's affordable validators and folds their findings into the turn.

        Reached only when `_verify` itself ran, so this never fires below balanced tier -- the
        same gate that already turns off the recomputation these findings are partly built from.

        Phase 14: cached across turns by (tier, code, dataset, method, verification outcome) --
        every validator here is a pure function of `ctx`, so an exact-match cache hit skips
        re-running all eight without approximating anything (`session.*_validations` cache).
        """
        try:
            handle = session.active_handle
            key = validation_cache_key(
                tier=state.tier,
                code=state.code,
                content_hash=handle.content_hash if handle else "",
                method=ctx.method or "",
                recomputation_status=ctx.recomputation_status or "",
            )
            cached = session.get_cached_validations(key)
            if cached is None:
                cached = [finding.to_dict() for finding in run_validators(ctx, state.tier)]
                session.cache_validations(key, cached)
            state.analysis.validations = list(cached)
            for finding in cached:
                if finding["severity"] != "info" and finding["message"] not in state.warnings:
                    state.warnings.append(finding["message"])
        except Exception as exc:
            logger.error("Could not run validators", error=str(exc))

    @staticmethod
    async def _run_critic(state: RunState, ctx: ValidationContext, emitter: Emitter | None) -> None:
        """Runs the deterministic critic and surfaces what it found.

        The critic never edits a result (PLAN.md Rule 4): a finding is stored and emitted, and its
        message reaches `_answer`'s prompt so the model writing the answer can react -- weaken a
        claim, flag it, or note it is unresolved -- but nothing here rewrites `state.output` itself.
        """
        try:
            findings = critic.critique(ctx)
            state.analysis.critic_findings = [finding.to_dict() for finding in findings]
            for finding in findings:
                if finding.severity == "error":
                    question = f"{finding.category}: {finding.message}"
                    if question not in state.analysis.open_questions:
                        state.analysis.open_questions.append(question)
                    if question not in state.analysis.plan.open_uncertainties:
                        state.analysis.plan.open_uncertainties.append(question)
                await emit(
                    emitter,
                    EventType.CRITIC_FINDING,
                    category=finding.category,
                    severity=finding.severity,
                    message=finding.message,
                    suggested_reaction=finding.suggested_reaction,
                )
            critical_findings = [f for f in findings if f.severity == "error"]
            if critical_findings and state.best_checkpoint:
                logger.warning(
                    "quality_rollback",
                    from_iteration=state.iterations_used,
                    to_iteration=state.best_checkpoint.iteration,
                    reason="critic_error",
                    findings=[f.category for f in critical_findings],
                )
                state.code = state.best_checkpoint.code
                state.output = state.best_checkpoint.output
                state.warnings.append(
                    f"Rolled back from iteration {state.iterations_used} to verified "
                    f"iteration {state.best_checkpoint.iteration} due to critical analytical flaws: "
                    f"{', '.join(f.category for f in critical_findings)}."
                )

            state.tool_calls.append({"tool": "critic", "count": len(findings)})
        except Exception as exc:
            logger.error("Could not run critic", error=str(exc))

    @staticmethod
    def _record_validation_evidence(state: RunState, status: str, detail: str) -> None:
        """Links the independent recomputation to the execution it checked, if one was recorded."""
        try:
            graph = state.analysis.evidence
            execution_id = graph.last("execution")
            if execution_id is None:
                return
            validation_id = graph.add_node(
                "validation", "independent recomputation", status=status, detail=detail[:500]
            )
            graph.add_edge(validation_id, execution_id, "validates")
            state.analysis.evidence_refs.append(validation_id)
        except Exception as exc:
            logger.error("Could not record validation evidence", error=str(exc))

    # ------------------------------------------------------------------ #
    # Review
    # ------------------------------------------------------------------ #
    async def _review(self, state: RunState, session: Session, emitter: Emitter | None):
        if not settings.COUNCIL_ENABLED or state.error:
            return
        # The council reviews an investigation. A one-shot answer or a schema
        # question has no plan or verification to review, and the review would
        # add a step to the UI and possibly a model call to a two-second turn.
        if state.route is not None and state.route.workflow in (Workflow.DIRECT, Workflow.INSPECT):
            return

        state.phase = Phase.REVIEWING
        await emit(emitter, EventType.STEP_START, id="review", label="Reviewing results", kind="review")

        review_plan = self._output_for_model(session, "manager", state.plan)
        review_output = self._output_for_model(session, "manager", state.output, error=bool(state.error))
        guard = ReviewGuard(
            data_mode=session.data_mode,
            session_id=session.id,
            record=state.trace.record_call,
        )
        tasks: list[asyncio.Task] = [
            asyncio.ensure_future(
                self.council.adjudicate(
                    review_plan,
                    self._code_for_model(session, "manager", state.code),
                    review_output,
                    session.models,
                    guard,
                )
            )
        ]
        if settings.VISION_ENABLED and state.image:
            if self._redact_for(session, "vision"):
                # A chart is the data drawn: its bars and points are the values the
                # policy keeps off a cloud model, so it is not sent.
                logger.debug("Vision description skipped by the data policy")
            else:
                tasks.append(asyncio.ensure_future(self._describe_plot(state, session, emitter)))

        try:
            outcomes = await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True), timeout=settings.COUNCIL_TIMEOUT
            )
        except TimeoutError:
            for task in tasks:
                task.cancel()
            logger.info("Review timed out; continuing without it")
            outcomes = []

        review = outcomes[0] if outcomes and not isinstance(outcomes[0], Exception) else None
        if isinstance(review, dict):
            notes = [
                f"{entry['agent']}: {', '.join(entry['feedback'])}"
                for entry in review.get("reviews", [])
                if entry.get("feedback")
            ]
            if notes:
                state.warnings.extend(notes)
        state.tool_calls.append({"tool": "council_review", "ok": isinstance(review, dict)})

        if len(outcomes) > 1 and isinstance(outcomes[1], str) and outcomes[1]:
            state.artifacts.append({"kind": "plot_description", "text": outcomes[1]})

        await emit(emitter, EventType.STEP_END, id="review", ok=True, duration_ms=state.elapsed_ms)

    async def _describe_plot(self, state: RunState, session: Session, emitter: Emitter | None) -> str:
        model = session.models.vision
        provider = session.models.vision_provider
        budget = resolve_generation("review", provider=provider, model=model).config.max_output_tokens
        state.trace.record_call("review", budget, 0, model or "")  # an image has no prompt length
        try:
            return await llm_provider.describe_image(
                state.image,
                model=model,
                provider=provider,
                data_mode=session.data_mode,
                session_id=session.id,
                max_tokens=budget,
            )
        except Exception as exc:
            logger.warning("Vision description unavailable", error=str(exc))
            await self._report_model_failure(state, emitter, "The chart was not described.", exc)
            return ""

    # ------------------------------------------------------------------ #
    # Answer synthesis
    # ------------------------------------------------------------------ #
    async def _answer(self, state: RunState, session: Session, emitter: Emitter | None):
        """Streams a written answer built from the real execution output.

        Previously the raw stdout was returned and the *frontend* stripped
        tracebacks, numeric rows and code blocks out of it with regexes -- which
        also deleted legitimate results. Synthesis belongs here, with the whole
        investigation available.
        """
        state.phase = Phase.ANSWERING
        await emit(emitter, EventType.STATUS, content="Writing the answer", phase=Phase.ANSWERING.value)

        if self._terminal_status(state) == "failed" and not self._any_code_ran_ok(state):
            # Nothing was computed, so there is nothing for a model to narrate.
            # Asked to anyway, a small one reports figures and "code executed
            # successfully" for code that never ran.
            state.answer = self._failure_answer(state)
            await emit(emitter, EventType.CONTENT_DELTA, content=state.answer)
            return

        code_steps = [step for step in state.investigation.steps if step.kind is ActionKind.CODE]
        if code_steps and not code_steps[-1].ok and self._any_code_ran_ok(state):
            note = "The last analysis step failed, so this answer rests on earlier steps and may be incomplete."
            state.warnings.append(note)
            await emit(emitter, EventType.WARNING, content=note)

        if (
            state.from_cache
            and state.cached_answer
            and state.cached_output_hash
            and state.cached_output_hash == self._execution_output_hash(state.output, session.id)
        ):
            state.answer = state.cached_answer
            await emit(emitter, EventType.CONTENT_DELTA, content=state.answer)
            await self._check_grounding(state, emitter, session=session)
            return

        handle = session.active_handle
        self._sync_plan_hypotheses(state)
        confidence_state = state.analysis.confidence or {}
        if confidence_state.get("verdict") in {"cannot_answer", "insufficient_evidence"}:
            reasons = confidence_state.get("reasons") or ["The available evidence did not meet the answer threshold."]
            state.answer = "I cannot responsibly answer this from the available evidence.\n\n" + "\n".join(
                f"- {reason}" for reason in reasons
            )
            await emit(emitter, EventType.CONTENT_DELTA, content=state.answer)
            return
        if handle is not None:
            for note in assumptions_from_profile(handle.profile):
                state.investigation.note_assumption(note)
                await emit(emitter, EventType.ASSUMPTION, text=note, kind="dataset")

        # Values kept from the model are numbered, so its answer can name them
        # and they are filled in here, for the person whose data it is.
        placeholders: dict[str, str] = {}

        def safe(text: str | None, *, error: bool = False) -> str:
            return self._output_for_model(session, "manager", text, error=error, placeholders=placeholders)

        code = state.code or "# No code was needed: this was answered from the dataset's schema and profile."
        parts = {
            "code": self._code_for_model(session, "manager", code, placeholders=placeholders),
            "output": safe(state.output, error=bool(state.error)),
            "plan": safe(state.plan),
            "findings": [safe(item) for item in state.investigation.findings],
            "assumptions": [safe(item) for item in state.investigation.assumptions],
            "verification": safe(state.verification),
            "critic_findings": [
                safe(entry["message"]) for entry in state.analysis.critic_findings if entry["severity"] != "info"
            ],
            "confidence_verdict": (state.analysis.confidence or {}).get("verdict"),
            "confidence_reasons": [
                safe(str(reason)) for reason in (state.analysis.confidence or {}).get("reasons", [])
            ],
        }
        prompt = create_answer_prompt(state.instruction, **parts, placeholders=bool(placeholders))
        restorer = PlaceholderStream(placeholders)

        chunks: list[str] = []
        provider = session.models.manager_provider or getattr(settings, "API_PROVIDER", "unknown")
        model = self._manager_model(state, session) or getattr(settings, "MODEL_NAME", "unknown")
        splitter = ReasoningStream(provider=provider, model=model)

        async def emit_chunks(pieces: list[tuple[bool, str]]):
            for is_reasoning, text in pieces:
                if not text:
                    continue
                if is_reasoning:
                    # Shown in the thinking panel, never as the answer. A
                    # reasoning manager streamed its whole chain of thought into
                    # the message body, so the user watched it deliberate and
                    # then read the deliberation as the result.
                    await emit(emitter, EventType.REASONING_DELTA, content=text)
                    continue
                await emit_answer(restorer.feed(text))

        async def emit_answer(text: str):
            if text:
                chunks.append(text)
                await emit(emitter, EventType.CONTENT_DELTA, content=text)

        async def on_delta(delta: str):
            await emit_chunks(splitter.feed(delta))

        try:
            await llm_provider.stream_to(
                prompt,
                on_delta=on_delta,
                role=LLMRole.MANAGER,
                model=self._manager_model(state, session),
                temperature=session.models.temperature,
                provider=session.models.manager_provider,
                max_tokens=self._budget(state, session, "answer", prompt, LLMRole.MANAGER),
                data_mode=session.data_mode,
                session_id=session.id,
            )
            await emit_chunks(splitter.flush())
            await emit_answer(restorer.flush())
            state.answer = "".join(chunks).strip()
        except LLMUnavailableError as exc:
            # Falling back to raw output is strictly better than failing the turn.
            state.answer_degraded = True
            already = "".join(chunks).strip()
            if already:
                suffix = f"\n\n---\n\n{state.output}" if state.output and state.output != already else ""
                state.answer = f"{already}{suffix}"
                if suffix:
                    await emit(emitter, EventType.CONTENT_DELTA, content=suffix)
            else:
                state.answer = state.output or "The analysis completed, but the summary model was unavailable."
                await emit(emitter, EventType.CONTENT_DELTA, content=state.answer)
            await self._report_model_failure(
                state, emitter, "The answer could not be written, so raw analysis output is shown.", exc
            )

        if not state.answer:
            state.answer_degraded = True
            state.answer = state.output or "The analysis completed but produced no output."
            note = (
                f"The model {self._manager_name(state, session)} returned an empty answer, so raw analysis output "
                f"is shown. Try again, or {CHOOSE_ANOTHER}."
            )
            state.warnings.append(note)
            await emit(emitter, EventType.WARNING, content=note)
            await emit(emitter, EventType.CONTENT_DELTA, content=state.answer)

        if restorer.unknown:
            state.answer_degraded = True
            note = (
                f"The answer referred to {len(restorer.unknown)} value(s) the code never printed; "
                "they are shown as n/a."
            )
            state.warnings.append(note)
            await emit(emitter, EventType.WARNING, content=note)

        await self._check_grounding(state, emitter, session=session)

    @staticmethod
    def _execution_output_hash(output: str, session_id: str) -> str:
        """Hash execution output while treating only this session's workspace root as variable."""
        workspace = runtime_backend.workspace_for(session_id).as_posix().rstrip("/")
        stable_output = output.replace(workspace, "<session-workspace>") if workspace else output
        return hashlib.blake2b(stable_output.encode("utf-8"), digest_size=32).hexdigest()

    @staticmethod
    def _update_hypotheses(state: RunState, verification_status: str) -> None:
        """Transitions plan hypotheses using real verification and critic outcomes."""
        hyps = state.analysis.hypotheses
        if not hyps.items:
            return
        evidence_id = state.analysis.evidence.last("validation") or state.analysis.evidence.last("execution")
        critic_errors = [entry for entry in state.analysis.critic_findings if entry.get("severity") == "error"]
        for hyp in hyps.items.values():
            if evidence_id:
                if verification_status == "verified" and not critic_errors:
                    hyps.record_evidence(hyp.id, evidence_id, supports=True)
                elif verification_status == "mismatch" or critic_errors:
                    hyps.record_evidence(hyp.id, evidence_id, supports=False)
            if verification_status == "verified" and not critic_errors:
                hyps.set_status(hyp.id, "supported")
            elif verification_status == "mismatch" or critic_errors:
                hyps.set_status(hyp.id, "unresolved")
            elif hyp.status == "untested":
                hyps.set_status(hyp.id, "inconclusive")

    @staticmethod
    def _sync_plan_hypotheses(state: RunState) -> None:
        """Materialise explicitly labelled plan hypotheses into analytical state."""
        for statement in state.analysis.plan.hypotheses:
            if not any(item.statement == statement for item in state.analysis.hypotheses.items.values()):
                state.analysis.hypotheses.add("primary", statement)

    async def _check_grounding(self, state: RunState, emitter: Emitter | None, session: Session | None = None):
        """Flags figures in the answer that were never actually computed.

        This reports; it does not edit. Rewriting model output after the fact is
        the mistake this codebase already made once, when the frontend stripped
        numeric rows out of responses and removed real results with them.
        """
        if not settings.AGENT_GROUNDING_CHECK or state.blocked:
            return

        state.grounding = check_grounding(
            state.answer,
            state.investigation.executed_output or state.output,
            state.instruction,
        )
        self._record_claim_evidence(state)
        warning = state.grounding.warning()
        if warning:
            state.warnings.append(warning)
            state.grounding_warnings.append(warning)
            await emit(emitter, EventType.WARNING, content=warning)
            logger.info(
                "Answer contained ungrounded figures",
                checked=state.grounding.checked,
                ungrounded=len(state.grounding.ungrounded),
            )

        if session is not None and session.tables:
            table_check = check_table_grounding(state.answer, list(session.tables.values()))
            if table_check.get("tables_found", 0) > 0 and not table_check.get("grounded", True):
                table_warn = (
                    "One or more cells in the answer's Markdown table could not be matched to loaded DataFrames "
                    f"(ratio={table_check.get('grounding_ratio', 0.0):.2f})."
                )
                if table_warn not in state.warnings:
                    state.warnings.append(table_warn)
                    await emit(emitter, EventType.WARNING, content=table_warn)
                if table_warn not in state.grounding_warnings:
                    state.grounding_warnings.append(table_warn)

    @staticmethod
    def _record_claim_evidence(state: RunState) -> None:
        """Turns each grounded figure into a claim node traceable to the execution behind it.

        Reuses `check_grounding`'s own extraction (`grounded_values`) rather than parsing the
        answer a second time -- there is exactly one place that decides what a number means.
        """
        try:
            graph = state.analysis.evidence
            result_id = graph.last("result") or graph.last("execution")
            if result_id is None or not state.grounding.grounded_values:
                return
            for value in state.grounding.grounded_values:
                claim_id = graph.add_node("claim", value)
                graph.add_edge(result_id, claim_id, "supports")
                state.analysis.evidence_refs.append(claim_id)
        except Exception as exc:
            logger.error("Could not record claim evidence", error=str(exc))

    # ------------------------------------------------------------------ #
    async def _note_promotion(self, state: RunState, columns: list[str], emitter: Emitter | None):
        """Counts this turn toward a skill, and offers one if it has recurred enough.

        Two kinds are counted, and separately -- see
        :mod:`src.core.skills.promotion`. A turn that self-healed is both: it is a
        successful analysis *and* a trap that was recovered from, and merging the
        counters would lose whichever claim the user would actually want written
        down.

        **A turn answered from the semantic cache is counted too**, which is the
        opposite of the obvious rule and is the only way this works. The cache
        short-circuits the same question against the same schema, so the second
        and third times somebody asks something are exactly the times nothing is
        re-derived -- skipping them left the recurring counter permanently at
        one. A cache hit is not weak evidence of recurrence; it is the system
        recognising the question as one it has already answered, which is the
        strongest evidence there is.

        What a cached turn must not do is overwrite the stored draft: ``plan`` is
        the "reused a verified solution" placeholder rather than an analysis, so
        it is passed empty and ``bump_skill_candidate`` keeps the real one.
        """
        plan = "" if state.from_cache else state.plan

        candidates = []
        try:
            recurring = await asyncio.to_thread(promotion.record_success, state.instruction, columns, plan, state.code)
            if recurring:
                candidates.append(recurring)

            if state.retries_total > 0 and state.failed_code:
                recovery = await asyncio.to_thread(
                    promotion.record_recovery, state.instruction, columns, state.plan, state.code
                )
                if recovery:
                    candidates.append(recovery)
        except Exception as exc:
            # Bookkeeping never costs a turn that already produced an answer.
            logger.error("Could not record a skill candidate", error=str(exc))
            return

        for candidate in candidates:
            await emit(emitter, EventType.SKILL_CANDIDATE, **candidate.to_dict())

    @staticmethod
    def _last_code_ran_ok(state: RunState) -> bool:
        """Whether the code the turn ended with was executed and succeeded.

        `state.code` is what was last *written*. A declined install leaves code that
        never ran, with no error and no block (the turn carries on), so "has code
        and no error" is not the same as "worked". Only what ran is worth replaying.
        """
        code_steps = [step for step in state.investigation.steps if step.kind == ActionKind.CODE]
        return bool(code_steps) and code_steps[-1].ok

    @staticmethod
    def _any_code_ran_ok(state: RunState) -> bool:
        return any(step.ok for step in state.investigation.steps if step.kind is ActionKind.CODE)

    @staticmethod
    def _failure_answer(state: RunState) -> str:
        """What a turn that computed nothing says, without asking a model."""
        lines = [line.strip() for line in (state.error or state.output or "").splitlines() if line.strip()]
        reason = lines[-1][:300] if lines else "No code was produced."
        return (
            "I could not complete this analysis, so there are no results to report.\n\n"
            f"Last error: `{reason.replace('`', chr(39))}`\n\n"
            "Try asking again, narrow the question, or switch to a more capable model."
        )

    @staticmethod
    def _terminal_status(state: RunState) -> str:
        """Whether this turn established a successful execution result."""
        if state.blocked:
            return "failed"
        code_steps = [step for step in state.investigation.steps if step.kind is ActionKind.CODE]
        successful_code = any(step.ok for step in code_steps)
        if (state.error or code_steps) and not successful_code:
            return "failed"
        return "completed"

    async def _finalize(self, state: RunState, session: Session, emitter: Emitter | None):
        """Persists what was learned and emits the terminal event."""
        columns = [str(c) for c in session.df.columns] if session.df is not None else []

        # A repeat skips verification, so code it rejected is not remembered.
        if (
            state.code
            and not state.error
            and not state.blocked
            and state.verification_status != "mismatch"
            and self._last_code_ran_ok(state)
        ):
            scope = state.cache_scope or self._cache_scope(session, state.route, state)
            # A path in the answer belongs to this session only.
            workspace = runtime_backend.workspace_for(session.id).as_posix()
            answer_is_cacheable = bool(
                state.answer
                and not state.answer_degraded
                and not state.grounding_warnings
                and workspace not in state.answer
            )
            semantic_cache.add(
                state.instruction,
                columns,
                state.code,
                scope=scope,
                answer=state.answer if answer_is_cacheable else None,
                output_hash=self._execution_output_hash(state.output, session.id) if answer_is_cacheable else None,
            )

            if state.retries_total > 0 and state.failed_code:
                try:
                    from src.core.database import db_mgr
                    from src.core.embeddings import embedding_service

                    embedding, encoder_id = await asyncio.to_thread(
                        embedding_service.encode_labelled, state.instruction.strip().lower()
                    )
                    # The write can wait on another writer's lock, so it is off the loop too.
                    await asyncio.to_thread(
                        db_mgr.save_trajectory,
                        instruction=state.instruction,
                        columns=columns,
                        failed_code=state.failed_code,
                        error_message=state.failed_error,
                        corrected_code=state.code,
                        embedding=embedding,
                        encoder_id=encoder_id,
                    )
                    logger.info("Recorded a failure-recovery trajectory")
                except Exception as exc:
                    logger.error("Could not record trajectory", error=str(exc))

            await self._note_promotion(state, columns, emitter)

        # Outside the success branch on purpose: a skill informed the plan whether
        # or not the code that followed it worked, and a browser that only counted
        # the wins would misreport a skill that is reached for and keeps failing --
        # which is exactly the one worth finding.
        if state.skills_used:
            try:
                from src.core.database import db_mgr

                await asyncio.to_thread(db_mgr.record_skill_usage, state.skills_used, state.instruction)
            except Exception as exc:
                logger.error("Could not record skill usage", error=str(exc))

        script = self._write_script(state, session)
        if script:
            state.artifacts.append({"kind": "script", "name": script})
            await emit(emitter, EventType.ARTIFACT, kind="script", name=script)

        for note in state.investigation.assumptions:
            await emit(emitter, EventType.ASSUMPTION, text=note, kind="summary")

        quality = Evaluator.score_execution(state.output, instruction=state.instruction)
        confidence_verdict = (state.analysis.confidence or {}).get("verdict")
        if (
            state.code
            and not state.blocked
            and state.grounding.ok
            and confidence_verdict not in {"cannot_answer", "insufficient_evidence"}
        ):
            # Working memory feeds later plans. Unverified, blocked, or failed
            # turns must not poison future planning context.
            # Filtered when stored, while the data it quotes is still loaded.
            await asyncio.to_thread(
                working_memory.add_interaction,
                instruction=state.instruction,
                plan=self._output_for_model(session, "manager", state.plan),
                code=self._code_for_model(session, "manager", state.code),
                result=self._output_for_model(session, "manager", state.answer or state.output),
                meta={"quality_score": quality.get("score", 100), "cached": state.from_cache},
                session_id=session.id,
                policy_scope=self._memory_policy_scope(session),
            )
        # The question and the ordered, real executed steps -- not just the last
        # code string -- so a turn can be re-exported after a later turn has run
        # in the same session and overwritten the workspace's `analysis.py`.
        # Mirrors the `blocks` filter `export.build_script` applies.
        exported_steps = [
            {
                "goal": step.goal,
                "code": step.code,
                "observation": step.observation,
                "ok": step.ok,
                "duration_ms": step.duration_ms,
                "retries": step.retries,
            }
            for step in state.investigation.steps
            if step.kind is ActionKind.CODE and step.ok and step.code
        ]
        state.message_id = session.append_message(
            "assistant",
            state.answer,
            {
                "code": state.code,
                "instruction": state.instruction,
                "steps": exported_steps,
                "workflow": state.route.workflow.value if state.route else "",
                "dataset_generations": [h.generation_id for h in session.datasets.values()],
            },
        )

        try:
            from src.core.database import db_mgr

            state.usage = usage_ledger.totals_since(state.usage_snapshot, [session.id, *state.subagent_ids])
            analysis_snapshot = state.analysis.to_dict()
            db_mgr.save_analysis_state(session.id, state.message_id, analysis_snapshot)
            db_mgr.save_plan_revisions(
                session.id, state.message_id, [revision.to_dict() for revision in state.analysis.plan.revisions]
            )
            db_mgr.save_evidence_graph(session.id, state.message_id, state.analysis.evidence.to_dict())
            if state.message_id is not None:
                telemetry = {
                    "actions": state.action_log,
                    "tool_calls": state.tool_calls,
                    "approval_gates": state.approval_gates,
                    "failures": state.failures,
                    "retries": state.retries_total,
                    "execution_durations_ms": state.execution_durations_ms,
                    "verification": state.verification,
                    "critic_findings": len(state.analysis.critic_findings),
                    "evidence_nodes": len(state.analysis.evidence.nodes),
                    "evidence_edges": len(state.analysis.evidence.edges),
                    "usage": state.usage,
                }
                run = capture(
                    session_id=session.id,
                    message_id=state.message_id,
                    instruction=state.instruction,
                    answer=state.answer,
                    dataset_manifest=dataset_manifest_from_session(session),
                    steps=[
                        ExecutedStep(
                            goal=str(step.get("goal", "")),
                            code=str(step.get("code", "")),
                            ok=bool(step.get("ok", True)),
                            observation=str(step.get("observation", "")),
                            duration_ms=int(float(str(step.get("duration_ms", 0)))),
                            retries=int(float(str(step.get("retries", 0)))),
                        )
                        for step in exported_steps
                    ],
                    analysis=analysis_snapshot,
                    warnings=state.warnings,
                    dataset_files=dataset_files_from_session(session),
                    telemetry=telemetry,
                    active_table_key=session.active_handle.table_key if session.active_handle else "",
                    artifacts=state.artifacts,
                )
                db_mgr.save_analysis_run(session.id, state.message_id, run.to_dict())
        except Exception as exc:
            logger.error("Could not persist analysis state", error=str(exc))

        state.phase = Phase.DONE
        downloads = self._collect_downloads(state, session)
        # Subagent LLM calls book under their own composite ids (see
        # `SubagentSession`), so the turn's own id alone would under-report
        # what a turn with subagents actually cost.
        state.usage = usage_ledger.totals_since(state.usage_snapshot, [session.id, *state.subagent_ids])
        # Only where a meter means something. Under local-only nothing was spent
        # and the honest surface is silence, not a row of zeroes.
        if state.usage.get("any_cloud"):
            await emit(emitter, EventType.USAGE, **state.usage)
        await emit(
            emitter,
            EventType.FINAL,
            response=state.answer,
            code=state.code,
            artifacts=state.artifacts,
            warnings=state.warnings,
            downloads=downloads,
            elapsed_ms=state.elapsed_ms,
            findings=state.investigation.findings,
            assumptions=state.investigation.assumptions,
            iterations=state.iterations_used,
            tier=state.tier,
            grounding=state.grounding.to_dict(),
            verification=state.verification,
            usage=state.usage,
            skills_used=state.skills_used,
            message_id=state.message_id,
            analysis=state.analysis.to_dict(),
            route=state.route.to_dict() if state.route else {},
            status=self._terminal_status(state),
        )

    @staticmethod
    def _write_script(state: RunState, session: Session) -> str:
        """Writes the analysis out as a runnable standalone script.

        An answer is a one-off; a script is an asset that can be re-run next
        month against fresh data, which is what turns ad-hoc analysis into
        something reusable rather than a question someone has to ask again.
        Delegates to `export.build_script` -- the same builder the on-demand
        `GET /api/export/{message_id}` route uses -- so a multi-table or
        connector-sourced session gets a correct loader here too, not just
        through the explicit export.
        """
        if not settings.AGENT_EMIT_SCRIPT or state.blocked or not state.code:
            return ""

        blocks = [
            {"goal": step.goal, "code": step.code}
            for step in state.investigation.steps
            if step.kind is ActionKind.CODE and step.ok and step.code
        ]
        content = export.build_script(state.instruction, blocks, session, bundle=False)
        if not content:
            return ""

        name = "analysis.py"
        try:
            (session.workspace / name).write_text(content, encoding="utf-8")
        except OSError as exc:
            logger.warning("Could not write the analysis script", error=str(exc))
            return ""
        return name

    #: Extensions generated code can plausibly produce as a downloadable
    #: artifact, given the toolkit offered in `prompts.py` (pandas/pyarrow for
    #: tabular I/O, openpyxl/xlsxwriter for Excel, matplotlib/plotly for
    #: plots). An allowlist rather than a denylist of reserved names: an
    #: unforeseen temp file (`.pid`, `.sock`, `debug.log`) is excluded by
    #: default instead of needing to be named to keep it out.
    _DOWNLOAD_EXTENSIONS = frozenset(
        {
            ".csv",
            ".tsv",
            ".xlsx",
            ".xls",
            ".parquet",
            ".feather",
            ".json",
            ".html",
            ".txt",
            ".png",
            ".jpg",
            ".jpeg",
            ".svg",
            ".pdf",
        }
    )

    @staticmethod
    def _collect_downloads(state: RunState, session: Session) -> list[str]:
        """Files the run actually produced in the session workspace."""
        reserved = {"dataset.csv", "dataset.feather", "plot.html"}
        try:
            return sorted(
                path.name
                for path in session.workspace.iterdir()
                if path.is_file()
                and path.name not in reserved
                and path.suffix.lower() in AnalysisOrchestrator._DOWNLOAD_EXTENSIONS
            )
        except OSError:
            return []

    @staticmethod
    def _result(state: RunState, status: str) -> RunResult:
        return RunResult(
            answer=state.answer,
            code=state.code,
            thought=state.thought,
            plan=state.plan,
            image=state.image,
            status=status,
            artifacts=state.artifacts,
            warnings=state.warnings,
            pending_approval=state.pending_approval,
            elapsed_ms=state.elapsed_ms,
            findings=state.investigation.findings,
            assumptions=state.investigation.assumptions,
            iterations=state.iterations_used,
            tier=state.tier,
            mode=state.mode,
            task_tier=state.task_tier.value,
            verification=state.verification,
            grounding=state.grounding.to_dict(),
            usage=state.usage,
            skills_used=state.skills_used,
            message_id=state.message_id,
            analysis=state.analysis.to_dict(),
            route=state.route.to_dict() if state.route else {},
        )


orchestrator = AnalysisOrchestrator()
