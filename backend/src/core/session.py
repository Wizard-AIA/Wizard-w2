"""Per-session state.

The API previously kept ``state = {"df": None, "catalog": None}`` at module
scope and pointed every request at one shared sandbox container. Two browsers
hitting the same server overwrote each other's dataset, and because the sandbox
namespace persisted between executions, one user's variables were readable by
the next. That is the blocker for "usable by anyone".

Each session owns:

* its datasets (multiple files, one active)
* its semantic catalog and schema registrations
* its conversation history
* its sandbox container and workspace directory

Sessions are reaped on a TTL, and the oldest is evicted when the active cap is
reached so a public deployment cannot be made to spawn unbounded containers.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd

from src.config import settings
from src.core.agent.consent import consent_broker
from src.core.data_mode import DataPolicy, normalize as normalize_data_mode
from src.core.database import db_mgr
from src.core.execution import CodeExecutor, isolation_for
from src.core.infra.session_bus import session_bus
from src.core.ingest.documents import ContextDocument, DocumentHit, search_documents as rank_document_chunks
from src.core.ingest.loader import safe_write_feather
from src.core.llm.usage import usage_ledger
from src.core.permissions import PermissionState
from src.core.security.untrusted_context import ContextKind, UntrustedContext, render_untrusted_context
from src.core.tools import runtime as runtime_backend
from src.utils.logging import logger


class _BoundedCache:
    """A tiny per-session memoisation cache with FIFO eviction once ``limit`` is exceeded.

    Session-scoped rather than global or module-level, so one session's cached results never leak
    into another's and nothing needs an explicit invalidation hook -- the cache dies with the
    session. Bounded because a long-lived session can cycle through more distinct dataset states
    than are worth remembering forever.
    """

    def __init__(self, limit: int = 16):
        self._limit = limit
        self._data: dict[str, Any] = {}
        self._order: list[str] = []

    def get(self, key: str) -> Any | None:
        return self._data.get(key)

    def set(self, key: str, value: Any) -> None:
        if key not in self._data and len(self._order) >= self._limit:
            oldest = self._order.pop(0)
            self._data.pop(oldest, None)
        if key not in self._data:
            self._order.append(key)
        self._data[key] = value


@dataclass
class DatasetHandle:
    """One loaded table belonging to a session."""

    name: str
    df: pd.DataFrame
    catalog: dict[str, Any] = field(default_factory=dict)
    profile: dict[str, Any] = field(default_factory=dict)
    source_format: str = "csv"
    loaded_at: float = field(default_factory=time.time)
    #: The connection this table came from, or `""` for an uploaded file. Carried
    #: so one data-policy decision can cover every table from a source, including
    #: tables imported later — see `DataPolicy.schema_only_for`.
    origin: str = ""

    @property
    def table_key(self) -> str:
        """The name this table is exposed under in the sandbox's ``tables`` dict.

        Derived from the filename with the extension and any path-unsafe
        character removed, so ``Q3 sales (final).csv`` becomes ``q3_sales_final``
        — addressable from generated code and safe as a filename.
        """
        stem = Path(self.name).stem.strip().lower()
        cleaned = re.sub(r"[^a-z0-9]+", "_", stem).strip("_")
        return cleaned or "table"

    @property
    def content_hash(self) -> str:
        """A fingerprint of this table's current schema and values."""
        digest = hashlib.blake2b(digest_size=16)
        digest.update(repr(tuple((str(column), str(dtype)) for column, dtype in self.df.dtypes.items())).encode())
        digest.update(repr(tuple(map(str, self.df.columns))).encode())
        digest.update(pd.util.hash_pandas_object(self.df, index=True).values.tobytes())
        return digest.hexdigest()

    def summary(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "table_key": self.table_key,
            "rows": int(len(self.df)),
            "columns": list(map(str, self.df.columns)),
            "column_count": int(len(self.df.columns)),
            "source_format": self.source_format,
            "profile": self.profile,
            "loaded_at": self.loaded_at,
            "origin": self.origin,
        }


@dataclass
class ModelPreferences:
    """User-selected models. ``None`` means "use the configured default".

    The provider is tracked *per role*, not once for the session, so a user can
    plan on an Ollama reasoning model and generate code on an LM Studio one.
    Sessions that never touch the provider fields behave exactly as before,
    running everything on ``settings.API_PROVIDER``.
    """

    manager: str | None = None
    worker: str | None = None
    vision: str | None = None
    temperature: float | None = None
    manager_provider: str | None = None
    worker_provider: str | None = None
    vision_provider: str | None = None

    def model_for(self, role: str) -> str | None:
        return getattr(self, role, None)

    def provider_for(self, role: str) -> str | None:
        return getattr(self, f"{role}_provider", None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "manager": self.manager,
            "worker": self.worker,
            "vision": self.vision,
            "temperature": self.temperature,
            "manager_provider": self.manager_provider,
            "worker_provider": self.worker_provider,
            "vision_provider": self.vision_provider,
        }


@dataclass
class TaskState:
    """What the session is doing *right now*. Transient by design.

    Four kinds of state used to share one bag of attributes and one lifetime:
    conversation context (history, datasets), task state (this), UI state, and
    user preference (mode, permissions). A finished task must not define the next
    message, so this is the only place a task leaves anything behind, and it is
    small on purpose. It is never a source of *intent*: routing reads the message,
    and reads this only to know what a reply may refer to.
    """

    #: idle | running | awaiting_plan
    status: str = "idle"
    workflow: str = ""
    turn: int = 0
    #: A plan the user has been shown and has not decided on yet.
    pending_plan: str | None = None
    #: The request that plan answers, so "execute the plan" runs *that* request
    #: and not the words "execute the plan".
    pending_instruction: str = ""
    #: Code of the last completed turn. Used only to revise a chart the user is
    #: still looking at, and dropped whenever the data underneath it changes.
    last_code: str | None = None


class Session:
    def __init__(self, session_id: str):
        self.id = session_id
        self.created_at = time.time()
        self.last_seen = time.time()
        self.datasets: dict[str, DatasetHandle] = {}
        self.documents: dict[str, ContextDocument] = {}
        self.active_dataset: str | None = None
        self.models = ModelPreferences()
        # Session-wide, seeded from the configured default. What the user has
        # agreed may leave this machine, and how much of the data a cloud-bound
        # prompt may carry — see `core/data_mode.py`.
        self.data_mode: str = settings.data_mode
        self.data_policy = DataPolicy(schema_only=settings.DATA_SCHEMA_ONLY)
        # How much this session asks before acting — see `core/permissions.py`.
        # A separate axis from the mode above: that one decides what is possible,
        # this one decides what is asked about among what already is.
        self.permissions = PermissionState(profile=settings.AGENT_PERMISSION_PROFILE)
        self.executor = CodeExecutor(session_id)
        self.task = TaskState()
        self._lock = threading.Lock()
        # Composite ids of subagents spawned from a `parallel` action (Milestone
        # 7). A subagent is a scoped child, not a new top-level session -- it
        # never appears in `SessionManager._sessions` -- so nothing else walks
        # this to reap or evict it, and `dispose()` is the only thing that must.
        self._subagent_ids: set[str] = set()
        # Phase 14: cross-turn caches for the analytical control plane's own expensive, pure
        # computations (`understanding.understand`, `validation.registry.run_validators`) --
        # keyed by dataset content hash and whatever else is a pure input, so a repeated turn
        # against unchanged data skips recomputing rather than approximating a skip.
        self._understanding_cache = _BoundedCache()
        self._validation_cache = _BoundedCache()
        self._verification_cache = _BoundedCache()

    # ------------------------------------------------------------------ #
    # Task state. See `TaskState`.
    # ------------------------------------------------------------------ #
    def begin_turn(self, workflow: str = "") -> int:
        """Marks a turn as running. Returns its number."""
        self.task.turn += 1
        self.task.status = "running"
        self.task.workflow = workflow
        return self.task.turn

    def end_turn(self, *, code: str | None = None, awaiting_plan: str | None = None, instruction: str = "") -> None:
        """Ends the running turn. Everything transient about it is dropped.

        ``code`` is kept only when the turn produced some; a conversational or
        failed turn must not erase the chart the user is still looking at, and
        must not keep the code of an earlier, unrelated one alive either, so a
        turn with no code leaves the previous value as it was.
        """
        if code:
            self.task.last_code = code
        self.task.pending_plan = awaiting_plan
        self.task.pending_instruction = instruction if awaiting_plan else ""
        self.task.status = "awaiting_plan" if awaiting_plan else "idle"
        self.task.workflow = ""

    def reset_task(self) -> None:
        """Drops what a task leaves behind. Called when its premise changes.

        A dataset was added, switched or removed: the plan that was waiting and
        the chart code were about data that no longer stands. A cancelled turn
        does not call this; the chart from the turn before it is still on screen. Conversation history is deliberately untouched.
        """
        self.task.pending_plan = None
        self.task.pending_instruction = ""
        self.task.last_code = None
        if self.task.status == "awaiting_plan":
            self.task.status = "idle"

    def turn_context(self, last_turn: dict[str, Any] | None = None) -> dict[str, Any]:
        """The session facts routing may read. Plain values, no session object.

        ``last_turn`` is passed in when the caller already fetched it, so one
        turn costs one history read.
        """
        handle = self.active_handle
        columns: tuple[str, ...] = ()
        if handle is not None:
            # Bounded: routing matches every name against the message, and a
            # wide frame should not make the router the slowest part of a turn.
            columns = tuple(str(column) for column in list(handle.df.columns)[:2000])
        return {
            "has_dataset": handle is not None,
            "columns": columns,
            "table_names": tuple(h.table_key for h in self.datasets.values()),
            "has_prior_turn": last_turn is not None or bool(db_mgr.get_last_assistant_turn(self.id)),
            "pending_plan": bool(self.task.pending_plan),
        }

    def last_task_digest(self, budget: int = 1800) -> dict[str, Any] | None:
        """A compact record of the last turn that actually did analytic work.

        Read back from the persisted message rather than kept in memory, so it
        survives a restart and is the same thing the export route sees.
        Conversational turns are skipped: "why did you choose that chart" after a
        "thanks" still means the chart.
        """
        row = db_mgr.get_last_assistant_turn(self.id, tasks_only=True)
        if row is None:
            return None
        meta = row.get("meta") or {}
        steps = [str(step.get("goal", "")).strip() for step in meta.get("steps", []) if isinstance(step, dict)]
        return {
            "instruction": self._compact_text(str(meta.get("instruction", "")), 300),
            "answer": self._compact_text(str(row.get("content", "")), budget // 2),
            "code": self._compact_text(str(meta.get("code", "")), budget // 2),
            "steps": [goal for goal in steps if goal][:8],
            "workflow": str(meta.get("workflow", "")),
        }

    # ------------------------------------------------------------------ #
    def touch(self):
        self.last_seen = time.time()

    def get_cached_understanding(self, key: str) -> dict[str, Any] | None:
        return self._understanding_cache.get(key)

    def cache_understanding(self, key: str, value: dict[str, Any]) -> None:
        self._understanding_cache.set(key, value)

    def get_cached_validations(self, key: str) -> list[dict[str, Any]] | None:
        return self._validation_cache.get(key)

    def cache_validations(self, key: str, value: list[dict[str, Any]]) -> None:
        self._validation_cache.set(key, value)

    def get_cached_verification(self, key: str) -> tuple[str, str] | None:
        return self._verification_cache.get(key)

    def cache_verification(self, key: str, value: tuple[str, str]) -> None:
        self._verification_cache.set(key, value)

    @property
    def workspace(self) -> Path:
        return runtime_backend.workspace_for(self.id)

    @property
    def df(self) -> pd.DataFrame | None:
        handle = self.active_handle
        return handle.df if handle else None

    @property
    def catalog(self) -> dict[str, Any] | None:
        handle = self.active_handle
        return handle.catalog if handle else None

    @property
    def active_handle(self) -> DatasetHandle | None:
        if self.active_dataset is None:
            return None
        return self.datasets.get(self.active_dataset)

    @property
    def has_data(self) -> bool:
        return self.active_handle is not None

    @property
    def tables(self) -> dict[str, pd.DataFrame]:
        """Every loaded table, keyed as generated code will address it.

        Mirrors what the sandbox daemon builds from the bind mount, so the
        Docker-less fallback presents the same namespace as the container.
        """
        return {handle.table_key: handle.df for handle in self.datasets.values()}

    # ------------------------------------------------------------------ #
    def add_dataset(
        self,
        name: str,
        df: pd.DataFrame,
        catalog: dict[str, Any] | None = None,
        profile: dict[str, Any] | None = None,
        source_format: str = "csv",
        make_active: bool = True,
    ) -> DatasetHandle:
        """Registers a dataset and materialises it into the session workspace."""
        handle = DatasetHandle(
            name=name,
            df=df,
            catalog=catalog or {},
            profile=profile or {},
            source_format=source_format,
        )
        with self._lock:
            self.datasets[name] = handle
            if make_active or self.active_dataset is None:
                self.active_dataset = name
        self.touch()
        if make_active:
            self.reset_task()
        self._materialize(handle, is_active=self.active_dataset == name)
        return handle

    def set_active(self, name: str) -> bool:
        handle = self.datasets.get(name)
        if handle is None:
            return False
        with self._lock:
            self.active_dataset = name
        self.reset_task()
        self._materialize(handle, is_active=True)
        self.executor.reload_dataset()
        return True

    def remove_dataset(self, name: str) -> bool:
        with self._lock:
            handle = self.datasets.pop(name, None)
            if handle is None:
                return False
            if self.active_dataset == name:
                self.active_dataset = next(iter(self.datasets), None)
            # Dropped with the dataset, so re-uploading a file of the same name
            # does not silently inherit a policy the user set for a different one.
            self.data_policy.forget(name)
        self.reset_task()
        db_mgr.delete_schema(name, session_id=self.id)
        for suffix in ("", ".feather"):
            (self.workspace / f"{name}{suffix}").unlink(missing_ok=True)
        (self.workspace / "tables" / f"{handle.table_key}.feather").unlink(missing_ok=True)
        # The daemon holds the removed frame in its `tables` dict until told
        # otherwise; without this it stays queryable after the user deleted it.
        self.executor.reload_dataset()
        return True

    def _materialize(self, handle: DatasetHandle, is_active: bool):
        """Writes the frame where the sandbox can read it.

        Every dataset is written as ``tables/<name>.feather``, which the daemon
        preloads into the ``tables`` dict, and the active one is additionally
        written as ``dataset.feather`` to become ``df``. Cross-table questions
        need every table in the namespace at once: previously only the active
        frame was loaded and the others were merely *mentioned* in the prompt as
        filenames the model might choose to read, which it usually did not, and
        got wrong when it did.
        """
        workspace = self.workspace
        workspace.mkdir(parents=True, exist_ok=True)
        tables_dir = workspace / "tables"
        tables_dir.mkdir(parents=True, exist_ok=True)
        try:
            handle.df.to_csv(workspace / handle.name, index=False)
            safe_write_feather(handle.df, tables_dir / f"{handle.table_key}.feather")
            if is_active:
                dtypes_preserved = safe_write_feather(handle.df, workspace / "dataset.feather")
                handle.df.to_csv(workspace / "dataset.csv", index=False)
                if not dtypes_preserved:
                    logger.info(
                        "Some object columns were stringified for Feather transport",
                        dataset=handle.name,
                    )
        except Exception as exc:
            logger.error("Failed to materialize dataset into workspace", dataset=handle.name, error=str(exc))

    # ------------------------------------------------------------------ #
    # Subagents (Milestone 7)
    # ------------------------------------------------------------------ #
    def spawn_subagent_id(self, branch: str) -> str:
        """Mints a composite id for one isolated child of this session.

        The daemon protocol is single-in-flight per process (one `accept()`
        loop, one shared `exec_globals`, a process-global stdout swap), so real
        concurrency needs its own runtime per branch, not multiplexed calls
        against this session's own daemon. `runtime.resolve_workspace_dir`
        nests the child's workspace under this session's own directory.

        Only mints and registers the id -- the table snapshot is a real disk
        copy and belongs on a worker thread, not on whichever coroutine
        happens to call this. See `prepare_subagent_workspace`.
        """
        delim = runtime_backend.CHILD_DELIMITER
        child_id = branch if branch.startswith(f"{self.id}{delim}") else f"{self.id}{delim}{branch}"
        self._subagent_ids.add(child_id)
        return child_id

    def subagent(self, branch: str) -> SubagentSession:
        """Returns an isolated child session proxy scoped under this parent."""
        return SubagentSession(self, self.spawn_subagent_id(branch))

    async def prepare_subagent_workspace(self, child_id: str) -> None:
        """Snapshots this session's tables into a subagent's workspace.

        Run via `asyncio.to_thread` so several branches' snapshots -- each a
        handful of `shutil.copy2` calls -- proceed concurrently instead of
        blocking the event loop one at a time. A no-op under `inprocess`,
        which shares the parent's namespace directly and never reads a
        subagent workspace off disk.
        """
        if runtime_backend.active_backend() == "inprocess":
            return
        await asyncio.to_thread(self._snapshot_tables_for, child_id)

    def _snapshot_tables_for(self, child_id: str) -> None:
        """Copies this session's materialized tables into a subagent's workspace.

        A copy, not a live share: the daemon that will read these only reads
        them once at startup, but this session can still `set_active`/upload/
        remove a dataset while the subagent's daemon is starting or running,
        and `remove_dataset` unlinks files outside any lock. A snapshot means a
        concurrent mutation on the parent can never tear a file out from under
        a subagent mid-read.
        """
        child_dir = runtime_backend.workspace_for(child_id)
        child_tables = child_dir / "tables"
        child_tables.mkdir(parents=True, exist_ok=True)
        parent_dir = self.workspace
        try:
            for feather in (parent_dir / "tables").glob("*.feather"):
                shutil.copy2(feather, child_tables / feather.name)
            for name in ("dataset.feather", "dataset.csv"):
                source = parent_dir / name
                if source.exists():
                    shutil.copy2(source, child_dir / name)
        except OSError as exc:
            logger.warning("Could not snapshot tables for subagent", subagent=child_id, error=str(exc))

    def release_subagent_runtime(self, child_id: str) -> None:
        """Frees a finished branch's process/container as soon as it is done.

        Unlike the parent's own runtime, a subagent is never reused across
        iterations -- it exists for one bounded mini-loop -- so nothing is
        gained from keeping it warm past that. Deliberately does **not**
        forget the usage ledger or drop `child_id` from `_subagent_ids`: the
        turn's own `_finalize` still has to read this branch's cost through
        `usage_ledger.totals_many` after every branch has folded back, and
        forgetting it here would zero that out from under it. Full teardown
        is `dispose_subagent`, called once the turn -- not just the branch --
        is over.
        """
        runtime_backend.release_runtime(child_id)
        runtime_backend.forget_capabilities(child_id)

    def dispose_subagent(self, child_id: str) -> None:
        """Forgets a subagent completely: runtime, capabilities and cost.

        Called from `Session.dispose()` for any branch still registered when
        the session itself goes away -- by then nothing will read its usage
        ledger rows again.
        """
        self._subagent_ids.discard(child_id)
        self.release_subagent_runtime(child_id)
        usage_ledger.forget(child_id)
        # The workspace holds a full snapshot of every table; nothing reads
        # it once the runtime that read it is gone.
        shutil.rmtree(runtime_backend.workspace_for(child_id), ignore_errors=True)

    # ------------------------------------------------------------------ #
    # Reference documents
    # ------------------------------------------------------------------ #
    @property
    def has_documents(self) -> bool:
        return bool(self.documents)

    def add_document(self, document: ContextDocument) -> ContextDocument:
        with self._lock:
            self.documents[document.name] = document
        self.touch()
        return document

    def remove_document(self, name: str) -> bool:
        with self._lock:
            return self.documents.pop(name, None) is not None

    def search_documents(self, query: str, limit: int | None = None) -> list[DocumentHit]:
        """Passages from the attached references that bear on ``query``."""
        if not self.documents:
            return []
        return rank_document_chunks(self.documents, query, limit)

    # ------------------------------------------------------------------ #
    # Deterministic inspection
    # ------------------------------------------------------------------ #
    def inspect(self, goal: str = "", max_columns: int = 60, redact: bool = False) -> str:
        """Describes the data without generating or running any code.

        ``redact`` is for a description that is about to be sent to a model the
        data policy does not trust with values. It keeps the shape (names, types,
        null and distinct counts) and drops every actual value: the example
        column, the distributions (which state a minimum and a median) and the
        first rows.

        Schema, null structure and value distributions are facts about a frame.
        Making the agent write and execute Python to discover them costs a code
        round-trip plus an execution for something pandas can answer directly --
        and it is the single most common thing an investigation needs first.
        """
        frame = self.df
        if frame is None:
            return "No dataset is loaded."

        from src.core.rag.retriever import context_retriever, mentions_column

        columns, truncated = context_retriever.select_columns(goal or "", frame, max_columns)
        lowered = (goal or "").lower()
        lines: list[str] = [
            f"Active table `{self.active_dataset}`: {len(frame):,} rows x {len(frame.columns)} columns."
        ]

        if len(self.datasets) > 1:
            others = ", ".join(f"`{name}` ({len(h.df):,} rows)" for name, h in self.datasets.items())
            lines.append(f"All loaded tables (available as `tables[...]`): {others}")

        if truncated:
            lines.append(f"Describing {len(columns)} of {len(frame.columns)} columns, chosen for relevance.")

        if redact:
            lines.append("\n| column | dtype | nulls | distinct |")
            lines.append("| --- | --- | --- | --- |")
        else:
            lines.append("\n| column | dtype | nulls | distinct | example |")
            lines.append("| --- | --- | --- | --- | --- |")
        for column in columns:
            series = frame[column]
            null_pct = (series.isna().mean() * 100) if len(frame) else 0.0
            try:
                distinct = int(series.nunique(dropna=True))
            except (TypeError, ValueError):
                distinct = -1
            distinct_text = "n/a" if distinct < 0 else f"{distinct:,}"
            if redact:
                lines.append(f"| {column} | {series.dtype} | {null_pct:.1f}% | {distinct_text} |")
                continue
            try:
                example = str(series.dropna().iloc[0])[:40]
            except (IndexError, KeyError):
                example = ""
            lines.append(f"| {column} | {series.dtype} | {null_pct:.1f}% | {distinct_text} | {example} |")

        if redact:
            return "\n".join(lines)

        # The goal steers what detail is worth spending characters on.
        named = [c for c in columns if mentions_column(goal or "", c)]
        if named:
            lines.append("\nDistributions for the columns named in the request:")
            for column in named[:5]:
                lines.append(self._describe_column(frame, column))
        elif "null" in lowered or "missing" in lowered or "quality" in lowered:
            worst = frame[columns].isna().mean().sort_values(ascending=False).head(10)
            lines.append("\nMissingness, worst first:")
            lines.extend(f"- `{name}`: {rate:.1%} missing" for name, rate in worst.items() if rate > 0)
        else:
            lines.append("\nFirst rows:")
            try:
                lines.append(frame[columns].head(5).to_markdown(index=False))
            except Exception:
                lines.append(frame[columns].head(5).to_string())

        return "\n".join(lines)

    @staticmethod
    def _describe_column(frame: pd.DataFrame, column: str) -> str:
        series = frame[column]
        if pd.api.types.is_numeric_dtype(series):
            stats = series.describe()
            return (
                f"- `{column}`: min {stats.get('min'):,.4g}, median {series.median():,.4g}, "
                f"mean {stats.get('mean'):,.4g}, max {stats.get('max'):,.4g}, std {stats.get('std'):,.4g}"
            )
        try:
            counts = series.value_counts(dropna=True).head(8)
        except (TypeError, ValueError):
            return f"- `{column}`: values could not be counted."
        rendered = ", ".join(f"{value!r} ({count:,})" for value, count in counts.items())
        return f"- `{column}`: {series.nunique(dropna=True):,} distinct — {rendered}"

    # ------------------------------------------------------------------ #
    def append_message(self, role: str, content: str, meta: dict[str, Any] | None = None) -> int:
        return db_mgr.append_chat_message(self.id, role, content, meta)

    def history(self, limit: int | None = None) -> list[dict[str, Any]]:
        return db_mgr.get_chat_messages(self.id, limit=limit or settings.SESSION_HISTORY_TURNS * 2)

    @staticmethod
    def _compact_text(text: str, budget: int = 450) -> str:
        if len(text) <= budget:
            return text
        truncated = text[:budget]
        for boundary in ("\n\n", "\n", ". ", ", ", " "):
            idx = truncated.rfind(boundary)
            if idx > budget * 0.5:
                return text[:idx].strip() + " [...]"
        return truncated + " [...]"

    def history_prompt(self, limit: int | None = None, *, redact_sensitive: bool = False) -> str:
        """Render recent history as explicitly untrusted prompt data."""
        messages = self.history(limit)
        if not messages:
            return ""
        lines = []
        for message in messages:
            speaker = "User" if message["role"] == "user" else "Assistant"
            text = (message["content"] or "").strip()
            if text:
                text = self._compact_text(text)
                rendered, _ = render_untrusted_context(
                    UntrustedContext(ContextKind.HISTORY, speaker.lower(), f"{speaker}: {text}"),
                    redact_sensitive=redact_sensitive,
                )
                lines.append(rendered.strip())
        if not lines:
            return ""
        return "\n<conversation_history>\n" + "\n".join(lines) + "\n</conversation_history>\n"

    # ------------------------------------------------------------------ #
    def describe(self) -> dict[str, Any]:
        backend = runtime_backend.active_backend()
        confinement = self._sandbox_confinement(backend)
        return {
            "session_id": self.id,
            "created_at": self.created_at,
            "last_seen": self.last_seen,
            "has_data": self.has_data,
            "active_dataset": self.active_dataset,
            "datasets": [handle.summary() for handle in self.datasets.values()],
            "documents": [document.summary() for document in self.documents.values()],
            "models": self.models.to_dict(),
            "data_mode": self.data_mode,
            "data_policy": self.data_policy.to_dict(),
            "permissions": self.permissions.to_dict(),
            "usage": usage_ledger.totals(self.id),
            "sandboxed": confinement["sandboxed"],
            "execution_backend": backend,
            # What the running child actually reports was enforced, not what
            # was configured -- see `security/sandbox/child.py`. `best-effort`
            # on an old kernel or a Windows box without pywin32 can silently
            # apply nothing, and `sandboxed` above would otherwise still read
            # `True` from the backend name alone.
            "sandbox_detail": confinement["detail"],
        }

    def _sandbox_confinement(self, backend: str) -> dict[str, Any]:
        """Truthfully answers whether *this* session's runtime is confined.

        `isolation_for(backend)` only says what a backend is capable of; it
        cannot know whether Landlock, SBPL or a Low-IL token actually applied
        to the process that is running. Only that process knows, and it
        reports it through `capabilities` -- see `security/sandbox/child.py`.
        A container or a runtime that has not started yet has no report to
        ask for, so it falls back to the backend's static claim.
        """
        static_isolation = isolation_for(backend)
        if backend != "host" or not settings.HOST_SANDBOX or settings.HOST_SANDBOX == "off":
            return {"sandboxed": static_isolation in ("container", "os-sandbox"), "detail": "unreported"}

        runtime = runtime_backend.get_runtime(self.id, create=False)
        if runtime is None:
            return {"sandboxed": static_isolation in ("container", "os-sandbox"), "detail": "not started"}

        report = runtime.sandbox_report()
        if not report:
            return {"sandboxed": static_isolation in ("container", "os-sandbox"), "detail": "unreported"}

        refused = sorted(name for name, entry in report.items() if not (entry or {}).get("enforced"))
        applied = sorted(name for name, entry in report.items() if (entry or {}).get("enforced"))
        return {
            "sandboxed": not refused,
            "detail": "fully enforced"
            if not refused
            else f"partial: +{','.join(applied) or 'none'} -{','.join(refused)}",
        }

    def set_data_mode(self, mode: str) -> str:
        """Switches the mode and returns what it actually became."""
        self.data_mode = normalize_data_mode(mode)
        return self.data_mode

    def dispose(self):
        """Releases the container and forgets persisted rows for this session."""
        session_bus.publish(self.id, {"type": "session_disposed", "session_id": self.id})
        # A pending consent question (`ConsentBroker._pending`) is keyed by
        # session id, not held on the `Session` -- a TTL reap or a capacity
        # eviction of a session with an approval still outstanding (the
        # client disconnected without ever answering it, so no `resolve` or
        # `abandon` call was ever made) would otherwise leave that future
        # parked forever, since nothing else revisits a disposed session.
        # `dispose()` is the one chokepoint every eviction path already
        # funnels through (`drop`, `reap_expired`, `_enforce_capacity`), so
        # it is where abandoning it belongs.
        consent_broker.abandon(self.id)
        from src.core.agent.swarm import subagent_manager

        subagent_manager.forget_session(self.id)
        # Any subagent still alive at session end (a turn cancelled mid-fan-out,
        # a crash) would otherwise leak its process/container until this
        # process exits, since a subagent never appears in `SessionManager`.
        for child_id in list(self._subagent_ids):
            self.dispose_subagent(child_id)
        runtime_backend.release_runtime(self.id)
        runtime_backend.forget_capabilities(self.id)
        usage_ledger.forget(self.id)
        db_mgr.delete_session_data(self.id)
        from src.api.deps import release_turn_lock

        release_turn_lock(self.id)
        with self._lock:
            self.datasets.clear()
            self.documents.clear()
            self.active_dataset = None


class SubagentSession:
    """A thin structural proxy wrapping a parent ``Session`` for isolated branch execution.

    Overrides ``.id``, ``.executor``, ``.task``, and ``.workspace`` so each child
    branch tracks its own usage bucket, interpreter process, and workspace directory,
    while forwarding datasets, permissions, models, and data-mode policy to its parent.
    """

    def __init__(self, parent: Session, child_id: str):
        self._parent = parent
        self.id = child_id
        self.executor = CodeExecutor(child_id)
        self.task = TaskState()

    @property
    def workspace(self) -> Path:
        return runtime_backend.workspace_for(self.id)

    def __getattr__(self, name: str) -> Any:
        # `.permissions` forwards here too so sibling branches share grants.
        return getattr(self._parent, name)


class SessionManager:
    """Owns the session lifecycle: creation, lookup, TTL reaping and eviction."""

    def __init__(self):
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()

    def create(self) -> Session:
        session = Session(uuid.uuid4().hex)
        with self._lock:
            self._sessions[session.id] = session
        logger.info("Session created", session=session.id, active=len(self._sessions))
        self._enforce_capacity()
        session_bus.publish(session.id, {"type": "session_created", "session_id": session.id})
        return session

    def get(self, session_id: str | None) -> Session | None:
        if not session_id:
            return None
        session = self._sessions.get(session_id)
        if session is not None:
            session.touch()
        return session

    def get_or_create(self, session_id: str | None = None) -> Session:
        """Resolves an id to a live session, creating one when it is absent or expired."""
        session = self.get(session_id)
        if session is not None:
            return session
        return self.create()

    def drop(self, session_id: str) -> bool:
        with self._lock:
            session = self._sessions.pop(session_id, None)
        if session is None:
            return False
        session.dispose()
        logger.info("Session dropped", session=session_id)
        return True

    def reap_expired(self) -> int:
        """Disposes sessions idle beyond the TTL. Returns how many were reaped."""
        cutoff = time.time() - settings.SESSION_TTL_SECONDS
        with self._lock:
            expired = [sid for sid, session in self._sessions.items() if session.last_seen < cutoff]
            sessions = [self._sessions.pop(sid) for sid in expired]
        for session in sessions:
            session.dispose()
        if sessions:
            logger.info("Reaped idle sessions", count=len(sessions))
        return len(sessions)

    def _enforce_capacity(self):
        """Evicts the least-recently-seen session past the configured cap."""
        with self._lock:
            overflow = len(self._sessions) - settings.SESSION_MAX_ACTIVE
            if overflow <= 0:
                return
            ordered = sorted(self._sessions.values(), key=lambda s: s.last_seen)
            victims = [self._sessions.pop(s.id) for s in ordered[:overflow]]
        for session in victims:
            logger.warning("Evicting session to stay within capacity", session=session.id)
            session.dispose()

    def shutdown(self):
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            runtime_backend.release_runtime(session.id)

    @property
    def active_count(self) -> int:
        return len(self._sessions)

    def stats(self) -> dict[str, Any]:
        return {
            "active_sessions": self.active_count,
            "max_sessions": settings.SESSION_MAX_ACTIVE,
            "ttl_seconds": settings.SESSION_TTL_SECONDS,
            "execution_backend": runtime_backend.active_backend(),
            "active_runtimes": runtime_backend.active_runtime_count(),
        }


session_manager = SessionManager()
