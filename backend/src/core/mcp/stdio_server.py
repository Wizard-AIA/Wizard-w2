"""Narrow local stdio MCP server for bounded Wizard profile, evidence, and workflow status reads.

Exposes only explicit pre-authorized session, dataset, and run IDs over stdio
JSON-RPC 2.0, treating every external MCP client as an untrusted disclosure
destination by default. Outbound MCP connections, HTTP MCP listeners, raw SQL,
and uncontained file reads are intentionally excluded.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import threading
from dataclasses import dataclass, field
from typing import Any, BinaryIO, Literal

import structlog


def _configure_stderr_logging() -> None:
    """Routes all stdlib/structlog output to stderr so stdout stays pure JSON-RPC."""
    logging.basicConfig(format="%(message)s", stream=sys.stderr, level=logging.INFO, force=True)
    for handler in logging.getLogger().handlers:
        if isinstance(handler, logging.StreamHandler):
            handler.setStream(sys.stderr)
    prod = os.environ.get("ENV", "").strip().lower() == "prod"
    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            structlog.stdlib.add_logger_name,
            structlog.stdlib.add_log_level,
            structlog.stdlib.PositionalArgumentsFormatter(),
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer() if prod or not sys.stderr.isatty() else structlog.dev.ConsoleRenderer(),
        ],
        context_class=dict,
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )


_PROTOCOL_STDOUT: BinaryIO | None = None

if __name__ == "__main__":
    # Reserve real stdout for JSON-RPC and route everything else (including import-time logs) to stderr.
    _PROTOCOL_STDOUT = os.fdopen(os.dup(sys.stdout.fileno()), "wb")
    sys.stdout = sys.stderr
    _configure_stderr_logging()

from src.core.database import db_mgr  # noqa: E402
from src.core.session import Session, session_manager  # noqa: E402
from src.core.workflows import build_autonomous_dag, workflow_engine  # noqa: E402
from src.version import APP_VERSION  # noqa: E402


PROTOCOL_VERSION = "2024-11-05"
MAX_TEXT_CHARS = 4000
MAX_EVIDENCE_NODES = 40
MAX_COLUMNS = 100


@dataclass
class McpDisclosurePolicy:
    """Fail-closed authorization & disclosure policy for an inbound stdio MCP session."""

    allowed_sessions: frozenset[str] = field(default_factory=frozenset)
    allowed_datasets: frozenset[str] = field(default_factory=frozenset)
    allowed_runs: frozenset[str] = field(default_factory=frozenset)
    allow_submit: bool = False
    destination_trust: Literal["schema_only", "full"] = "schema_only"

    def is_session_authorized(self, session_id: str) -> bool:
        return bool(session_id) and session_id in self.allowed_sessions

    def is_dataset_authorized(self, dataset_id: str, generation_id: str = "") -> bool:
        if not self.allowed_datasets:
            return False
        if "*" in self.allowed_datasets:
            return True
        return dataset_id in self.allowed_datasets or (bool(generation_id) and generation_id in self.allowed_datasets)

    def is_run_authorized(self, run_id: str) -> bool:
        if not self.allowed_runs:
            return False
        if "*" in self.allowed_runs:
            return True
        return str(run_id) in self.allowed_runs

    def should_redact(
        self,
        session: Session,
        *,
        dataset_name: str | None = None,
        origin: str = "",
    ) -> bool:
        """Treats external callers as disclosure destinations governed by policy + data_mode."""
        if self.destination_trust != "full":
            return True
        if session.data_mode == "local-only":
            return True
        if dataset_name is not None:
            return session.data_policy.schema_only_for(dataset_name, origin)
        return (
            any(session.data_policy.schema_only_for(h.name, h.origin) for h in session.datasets.values())
            or session.data_policy.schema_only
        )


def _cap(text: Any, limit: int = 300) -> str:
    raw = str(text or "")
    if len(raw) <= limit:
        return raw
    return raw[: limit - 3] + "..."


class WizardStdioMcpServer:
    """Pure JSON-RPC 2.0 stdio server implementing the narrow MCP subset."""

    def __init__(self, policy: McpDisclosurePolicy) -> None:
        self.policy = policy
        self._submitted_runs: set[str] = set()
        self._loop_lock = threading.Lock()
        self._bg_loop: asyncio.AbstractEventLoop | None = None
        self._bg_thread: threading.Thread | None = None

    def _ensure_background_loop(self) -> asyncio.AbstractEventLoop:
        with self._loop_lock:
            if self._bg_loop is not None and self._bg_loop.is_running():
                return self._bg_loop
            ready = threading.Event()
            holder: dict[str, asyncio.AbstractEventLoop] = {}

            def _runner() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                holder["loop"] = loop
                loop.call_soon(ready.set)
                try:
                    loop.run_forever()
                finally:
                    pending = asyncio.all_tasks(loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                    loop.close()

            thread = threading.Thread(target=_runner, name="wizard-mcp-loop", daemon=True)
            thread.start()
            ready.wait(timeout=5.0)
            self._bg_loop = holder["loop"]
            self._bg_thread = thread
            return self._bg_loop

    def close(self) -> None:
        """Stops the background workflow loop if one was started."""
        with self._loop_lock:
            loop = self._bg_loop
            thread = self._bg_thread
            self._bg_loop = None
            self._bg_thread = None
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def _schedule_workflow(self, run_id: str, session: Session) -> None:
        try:
            running = asyncio.get_running_loop()
            if running.is_running():
                workflow_engine.start_background(run_id, session)
                return
        except RuntimeError:
            # Expected when called from a thread/context without an active event loop.
            # Fall back to the dedicated background loop.
            logging.getLogger(__name__).debug(
                "No running event loop in current context; using background workflow loop."
            )
        bg_loop = self._ensure_background_loop()
        bg_loop.call_soon_threadsafe(workflow_engine.start_background, run_id, session)

    # ------------------------------------------------------------------ #
    # Tool / Resource Metadata
    # ------------------------------------------------------------------ #
    def list_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = [
            {
                "name": "wizard_read_profile",
                "description": "Read bounded schema and profile metadata for a pre-authorized session dataset.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string"},
                        "dataset_id": {"type": "string", "description": "Dataset filename or generation_id"},
                    },
                    "required": ["session_id", "dataset_id"],
                },
            },
            {
                "name": "wizard_read_evidence",
                "description": "Read bounded evidence graph, validations, and hypotheses for a pre-authorized run.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string"},
                        "run_id": {"type": "string", "description": "Analysis message_id or workflow run id"},
                        "max_nodes": {"type": "integer", "default": 40, "minimum": 1, "maximum": 100},
                    },
                    "required": ["session_id", "run_id"],
                },
            },
            {
                "name": "wizard_workflow_status",
                "description": "Read current status and node states for a pre-authorized workflow run.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string"},
                        "run_id": {"type": "string"},
                    },
                    "required": ["session_id", "run_id"],
                },
            },
        ]
        if self.policy.allow_submit:
            tools.append(
                {
                    "name": "wizard_submit_workflow",
                    "description": "Submit a durable analytical workflow on a pre-authorized session.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "session_id": {"type": "string"},
                            "goal": {"type": "string"},
                            "name": {"type": "string"},
                            "require_approval": {"type": "boolean", "default": False},
                        },
                        "required": ["session_id", "goal"],
                    },
                }
            )
        return tools

    def list_resources(self) -> list[dict[str, Any]]:
        resources: list[dict[str, Any]] = []
        for sid in sorted(self.policy.allowed_sessions):
            session = session_manager.get(sid)
            if session is None:
                continue
            for name, handle in session.datasets.items():
                if self.policy.is_dataset_authorized(name, handle.generation_id):
                    resources.append(
                        {
                            "uri": f"wizard://datasets/{sid}/{name}/profile",
                            "name": f"{name} profile ({handle.generation_id})",
                            "mimeType": "application/json",
                        }
                    )
            for run_id in sorted(self.policy.allowed_runs | self._submitted_runs):
                if run_id == "*":
                    continue
                resources.append(
                    {
                        "uri": f"wizard://runs/{sid}/{run_id}/evidence",
                        "name": f"Run {run_id} evidence",
                        "mimeType": "application/json",
                    }
                )
        return resources

    # ------------------------------------------------------------------ #
    # Authorized Domain Operations
    # ------------------------------------------------------------------ #
    def _require_session(self, session_id: str) -> Session:
        if not self.policy.is_session_authorized(session_id):
            raise PermissionError(f"Session '{session_id}' is not authorized for MCP access.")
        session = session_manager.get(session_id)
        if session is None:
            raise LookupError(f"Session '{session_id}' not found.")
        return session

    def read_profile(self, session_id: str, dataset_id: str) -> dict[str, Any]:
        session = self._require_session(session_id)
        handle = session.datasets.get(dataset_id)
        if handle is None:
            handle = next((h for h in session.datasets.values() if h.generation_id == dataset_id), None)
        if handle is None:
            raise LookupError(f"Dataset '{dataset_id}' not found in session '{session_id}'.")
        if not self.policy.is_dataset_authorized(handle.name, handle.generation_id):
            raise PermissionError(f"Dataset '{handle.name}' is not pre-authorized for MCP disclosure.")

        redact = self.policy.should_redact(session, dataset_name=handle.name, origin=handle.origin)
        cols_meta = (handle.catalog or {}).get("columns") or {}
        columns: list[dict[str, Any]] = []
        frame = handle.df
        total_rows = int(len(frame))
        for col in list(frame.columns)[:MAX_COLUMNS]:
            col_name = str(col)
            series = frame[col]
            null_pct = round(float(series.isna().mean() * 100), 2) if total_rows else 0.0
            entry: dict[str, Any] = {
                "name": col_name,
                "dtype": str(series.dtype),
                "null_rate_pct": null_pct,
                "semantic_type": str((cols_meta.get(col_name) or {}).get("semantic_type") or "unknown"),
            }
            if not redact:
                try:
                    sample = series.dropna().iloc[0]
                    entry["example"] = _cap(sample, 80)
                except (IndexError, KeyError):
                    entry["example"] = None
            columns.append(entry)

        return {
            "session_id": session.id,
            "name": handle.name,
            "table_key": handle.table_key,
            "generation": handle.generation,
            "generation_id": handle.generation_id,
            "content_hash": handle.content_hash,
            "source_format": handle.source_format,
            "rows": total_rows,
            "column_count": int(len(frame.columns)),
            "truncated_columns": len(frame.columns) > MAX_COLUMNS,
            "redacted": redact,
            "data_mode": session.data_mode,
            "columns": columns,
        }

    def read_evidence(self, session_id: str, run_id: str, max_nodes: int = MAX_EVIDENCE_NODES) -> dict[str, Any]:
        session = self._require_session(session_id)
        run_key = str(run_id)
        if run_key not in self._submitted_runs and not self.policy.is_run_authorized(run_key):
            raise PermissionError(f"Run '{run_key}' is not pre-authorized for MCP disclosure.")

        bounded_nodes = max(1, min(int(max_nodes or MAX_EVIDENCE_NODES), 100))
        redact = self.policy.should_redact(session)

        if run_key.isdigit():
            msg_id = int(run_key)
            run_data = db_mgr.get_analysis_run(msg_id)
            if run_data is None or run_data.get("session_id") != session.id:
                raise LookupError(f"Analysis run '{run_key}' not found in session '{session_id}'.")
            graph = db_mgr.get_evidence_graph(msg_id)
            nodes = graph.get("nodes") or []
            if not nodes:
                nodes = list(((run_data.get("analysis") or {}).get("evidence") or {}).get("nodes", {}).values())
            edges = graph.get("edges") or list(
                ((run_data.get("analysis") or {}).get("evidence") or {}).get("edges") or []
            )
            trimmed_nodes = []
            for node in nodes[:bounded_nodes]:
                kind = str(node.get("kind") or "evidence")
                item: dict[str, Any] = {
                    "id": f"run:{msg_id}:{node.get('id', '')}",
                    "kind": node.get("kind"),
                    "label": f"[{kind} redacted]" if redact else _cap(node.get("label"), 160),
                }
                if not redact and node.get("data"):
                    item["data"] = {str(k): _cap(v, 160) for k, v in list((node.get("data") or {}).items())[:6]}
                trimmed_nodes.append(item)

            analysis = run_data.get("analysis") or {}
            raw_hypotheses = analysis.get("hypotheses")
            hyp_list = (
                raw_hypotheses
                if isinstance(raw_hypotheses, list)
                else list((raw_hypotheses or {}).get("items") or [])
                if isinstance(raw_hypotheses, dict)
                else []
            )
            raw_validations = analysis.get("validations") or []
            raw_confidence = analysis.get("confidence") or {}
            raw_manifest = run_data.get("dataset_manifest") or []

            if redact:
                validations_out = [
                    {"name": _cap(v.get("name"), 80), "passed": v.get("passed")}
                    for v in raw_validations
                    if isinstance(v, dict)
                ]
                hypotheses_out = [
                    {
                        "id": h.get("id"),
                        "kind": h.get("kind"),
                        "status": h.get("status"),
                        "evidence_for": [f"run:{msg_id}:{eid}" for eid in (h.get("evidence_for") or [])],
                        "evidence_against": [f"run:{msg_id}:{eid}" for eid in (h.get("evidence_against") or [])],
                    }
                    for h in hyp_list
                    if isinstance(h, dict)
                ]
                confidence_out = (
                    {k: v for k, v in raw_confidence.items() if k in {"score", "level", "overall"}}
                    if isinstance(raw_confidence, dict)
                    else {}
                )
                manifest_out = [
                    {k: m.get(k) for k in ("name", "generation", "generation_id", "rows", "columns") if k in m}
                    for m in raw_manifest
                    if isinstance(m, dict)
                ]
                instruction_out = "[redacted]" if run_data.get("instruction") else ""
            else:
                validations_out = raw_validations
                hypotheses_out = hyp_list
                confidence_out = raw_confidence
                manifest_out = raw_manifest
                instruction_out = _cap(run_data.get("instruction"), 240)

            return {
                "session_id": session.id,
                "run_id": run_key,
                "kind": "analysis_run",
                "redacted": redact,
                "instruction": instruction_out,
                "dataset_manifest": manifest_out,
                "validations": validations_out,
                "hypotheses": hypotheses_out,
                "confidence": confidence_out,
                "node_count": len(nodes),
                "truncated": len(nodes) > bounded_nodes,
                "nodes": trimmed_nodes,
                "edges": edges[: bounded_nodes * 2],
            }

        wf = workflow_engine.get_run(run_key)
        if wf is None or wf.session_id != session.id:
            raise LookupError(f"Workflow run '{run_key}' not found in session '{session_id}'.")
        wf_dict = wf.to_dict()
        raw_nodes = list((wf_dict.get("dag") or {}).get("nodes", {}).values())
        nodes_out = [
            {
                "id": f"run:{wf.id}:{n.get('id')}",
                "name": _cap(n.get("name"), 120),
                "action": n.get("action"),
                "status": n.get("status"),
                "error": ("[error redacted]" if redact else _cap(n.get("error"), 200)) if n.get("error") else None,
            }
            for n in raw_nodes[:bounded_nodes]
        ]
        return {
            "session_id": session.id,
            "run_id": wf.id,
            "kind": "workflow_run",
            "redacted": redact,
            "goal": "[redacted]" if redact and wf.goal else _cap(wf.goal, 240),
            "status": wf.status.value,
            "data_mode": wf.data_mode,
            "node_count": len(raw_nodes),
            "truncated": len(raw_nodes) > bounded_nodes,
            "nodes": nodes_out,
            "edges": ((wf_dict.get("dag") or {}).get("edges") or [])[: bounded_nodes * 2],
        }

    def workflow_status(self, session_id: str, run_id: str) -> dict[str, Any]:
        session = self._require_session(session_id)
        if run_id not in self._submitted_runs and not self.policy.is_run_authorized(run_id):
            raise PermissionError(f"Run '{run_id}' is not pre-authorized for MCP access.")
        wf = workflow_engine.get_run(run_id)
        if wf is None or wf.session_id != session.id:
            raise LookupError(f"Workflow run '{run_id}' not found in session '{session_id}'.")
        redact = self.policy.should_redact(session)
        return {
            "run_id": wf.id,
            "session_id": wf.session_id,
            "name": wf.name,
            "redacted": redact,
            "goal": "[redacted]" if redact and wf.goal else _cap(wf.goal, 240),
            "status": wf.status.value,
            "data_mode": wf.data_mode,
            "error": ("[error redacted]" if redact else _cap(wf.error, 240)) if wf.error else None,
            "nodes": {
                nid: {"name": node.name, "action": node.action, "status": node.status.value}
                for nid, node in wf.dag.nodes.items()
            },
        }

    def submit_workflow(
        self,
        session_id: str,
        goal: str,
        *,
        name: str = "MCP Workflow",
        require_approval: bool = False,
    ) -> dict[str, Any]:
        if not self.policy.allow_submit:
            raise PermissionError("Workflow submission is disabled on this MCP server (--allow-analyze required).")
        session = self._require_session(session_id)
        active = session.active_handle
        if active is not None and not self.policy.is_dataset_authorized(active.name, active.generation_id):
            raise PermissionError(f"Active dataset '{active.name}' is not pre-authorized for MCP submission.")

        dag = build_autonomous_dag(goal, require_approval=require_approval)
        run = workflow_engine.create_run(session, name=name or "MCP Workflow", goal=goal, dag=dag)
        self._submitted_runs.add(run.id)
        self._schedule_workflow(run.id, session)
        return {
            "run_id": run.id,
            "session_id": session.id,
            "status": run.status.value,
            "data_mode": run.data_mode,
        }

    def read_resource(self, uri: str) -> dict[str, Any]:
        if not uri.startswith("wizard://"):
            raise ValueError(f"Unsupported resource URI: {uri}")
        parts = uri.removeprefix("wizard://").split("/")
        if len(parts) == 4 and parts[0] == "datasets" and parts[3] == "profile":
            return self.read_profile(parts[1], parts[2])
        if len(parts) == 4 and parts[0] == "runs" and parts[3] == "evidence":
            return self.read_evidence(parts[1], parts[2])
        raise ValueError(f"Unrecognized Wizard resource URI: {uri}")

    # ------------------------------------------------------------------ #
    # JSON-RPC 2.0 Dispatch
    # ------------------------------------------------------------------ #
    def handle_request(self, message: dict[str, Any]) -> dict[str, Any] | None:
        req_id = message.get("id")
        method = str(message.get("method") or "")
        params = message.get("params") or {}

        # Notifications carry no id and expect no JSON-RPC reply.
        if req_id is None:
            return None

        try:
            if method == "initialize":
                result: Any = {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"listChanged": False},
                    },
                    "serverInfo": {"name": "wizard-analytics", "version": APP_VERSION},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": self.list_tools()}
            elif method == "tools/call":
                name = str(params.get("name") or "")
                args = params.get("arguments") or {}
                try:
                    payload = self._dispatch_tool(name, args)
                    text = json.dumps(payload, indent=2, default=str)
                    if len(text) > MAX_TEXT_CHARS:
                        text = json.dumps(
                            {
                                "truncated": True,
                                "summary": _cap(text, MAX_TEXT_CHARS - 120),
                            },
                            indent=2,
                        )
                    result = {"content": [{"type": "text", "text": text}], "isError": False}
                except (PermissionError, LookupError, ValueError) as exc:
                    result = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
            elif method == "resources/list":
                result = {"resources": self.list_resources()}
            elif method == "resources/read":
                uri = str(params.get("uri") or "")
                payload = self.read_resource(uri)
                text = json.dumps(payload, indent=2, default=str)
                if len(text) > MAX_TEXT_CHARS:
                    text = json.dumps({"truncated": True, "summary": _cap(text, MAX_TEXT_CHARS - 120)}, indent=2)
                result = {
                    "contents": [
                        {
                            "uri": uri,
                            "mimeType": "application/json",
                            "text": text,
                        }
                    ]
                }
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }

            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except PermissionError as exc:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32003, "message": str(exc)}}
        except (LookupError, ValueError) as exc:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": str(exc)}}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": str(exc)}}

    def _dispatch_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        session_id = str(args.get("session_id") or "")
        if name == "wizard_read_profile":
            return self.read_profile(session_id, str(args.get("dataset_id") or ""))
        if name == "wizard_read_evidence":
            return self.read_evidence(
                session_id,
                str(args.get("run_id") or ""),
                max_nodes=int(args.get("max_nodes") or MAX_EVIDENCE_NODES),
            )
        if name == "wizard_workflow_status":
            return self.workflow_status(session_id, str(args.get("run_id") or ""))
        if name == "wizard_submit_workflow":
            return self.submit_workflow(
                session_id,
                str(args.get("goal") or ""),
                name=str(args.get("name") or "MCP Workflow"),
                require_approval=bool(args.get("require_approval", False)),
            )
        raise ValueError(f"Unknown MCP tool: {name}")

    # ------------------------------------------------------------------ #
    # Stdio Loop (Supports newline-delimited & Content-Length framing)
    # ------------------------------------------------------------------ #
    def serve_streams(self, stdin: BinaryIO, stdout: BinaryIO) -> None:
        try:
            while True:
                raw_line = stdin.readline()
                if not raw_line:
                    break
                stripped = raw_line.strip()
                if not stripped:
                    continue

                if stripped.lower().startswith(b"content-length:"):
                    length = int(stripped.split(b":", 1)[1].strip())
                    # Consume remaining header lines until blank line.
                    while True:
                        hdr = stdin.readline()
                        if not hdr or hdr in (b"\r\n", b"\n"):
                            break
                    body = stdin.read(length)
                    if not body:
                        break
                    framed = True
                else:
                    body = stripped
                    framed = False

                try:
                    msg = json.loads(body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
                    self._write_response(stdout, err, framed=framed)
                    continue

                reply = self.handle_request(msg)
                if reply is not None:
                    self._write_response(stdout, reply, framed=framed)
        finally:
            self.close()

    @staticmethod
    def _write_response(stdout: BinaryIO, payload: dict[str, Any], *, framed: bool) -> None:
        encoded = json.dumps(payload).encode("utf-8")
        if framed:
            header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
            stdout.write(header + encoded)
        else:
            stdout.write(encoded + b"\n")
        stdout.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wizard-mcp", description="Wizard local stdio MCP server")
    parser.add_argument("--session", action="append", default=[], help="Pre-authorized session ID (repeatable)")
    parser.add_argument(
        "--allow-dataset", action="append", default=[], help="Pre-authorized dataset name or generation_id"
    )
    parser.add_argument("--allow-run", action="append", default=[], help="Pre-authorized run or message ID")
    parser.add_argument("--allow-analyze", action="store_true", help="Permit wizard_submit_workflow tool")
    parser.add_argument(
        "--disclosure",
        choices=("schema_only", "full"),
        default="schema_only",
        help="Disclosure trust level for the external MCP client",
    )
    _configure_stderr_logging()
    args = parser.parse_args(argv)
    policy = McpDisclosurePolicy(
        allowed_sessions=frozenset(s for s in args.session if s),
        allowed_datasets=frozenset(d for d in args.allow_dataset if d),
        allowed_runs=frozenset(r for r in args.allow_run if r),
        allow_submit=bool(args.allow_analyze),
        destination_trust=args.disclosure,
    )
    server = WizardStdioMcpServer(policy)
    if _PROTOCOL_STDOUT is not None:
        server.serve_streams(sys.stdin.buffer, _PROTOCOL_STDOUT)
        _PROTOCOL_STDOUT.flush()
    else:
        proto_stdout: BinaryIO = os.fdopen(os.dup(sys.stdout.fileno()), "wb")
        old_stdout = sys.stdout
        sys.stdout = sys.stderr
        try:
            server.serve_streams(sys.stdin.buffer, proto_stdout)
        finally:
            sys.stdout = old_stdout
            proto_stdout.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
