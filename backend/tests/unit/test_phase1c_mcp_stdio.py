"""Verification tests for Phase P1-C: bounded local stdio MCP server & fail-closed disclosure policy."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pandas as pd

from src.config import settings
from src.core.agent.dag import DAGNode, ExecutionDAG
from src.core.analysis.state import AnalyticalState
from src.core.database import db_mgr
from src.core.mcp.stdio_server import McpDisclosurePolicy, WizardStdioMcpServer
from src.core.session import session_manager
from src.core.workflows import workflow_engine


def _rpc(method: str, params: dict | None = None, req_id: int | str | None = 1) -> dict:
    msg: dict = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        msg["params"] = params
    if req_id is not None:
        msg["id"] = req_id
    return msg


def _encode_lsp(payload: dict) -> bytes:
    raw = json.dumps(payload).encode("utf-8")
    return f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw


def test_mcp_initialize_tool_list_and_fail_closed_authorization(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)

    sess_a = session_manager.create()
    sess_b = session_manager.create()
    try:
        df = pd.DataFrame({"region": ["North", "South"], "revenue": [100, 250]})
        handle_a = sess_a.add_dataset("sales.csv", df)
        sess_a.add_dataset("secret.csv", pd.DataFrame({"ssn": ["000-11"]}))
        sess_a.set_data_mode("hybrid")

        # Create workflow run in sess_b to verify cross-session isolation.
        dag_b = ExecutionDAG()
        dag_b.add_node(DAGNode(id="s1", name="Step 1", action="synthesize"))
        wf_b = workflow_engine.create_run(
            sess_b,
            name="Other Session WF",
            goal="Analyze B",
            dag=dag_b,
        )

        # Default policy: read-only, schema_only, only sess_a and sales.csv authorized.
        server = WizardStdioMcpServer(
            McpDisclosurePolicy(
                allowed_sessions=frozenset({sess_a.id}),
                allowed_datasets=frozenset({"sales.csv"}),
                allowed_runs=frozenset({wf_b.id}),
            )
        )

        init_reply = server.handle_request(_rpc("initialize", req_id=1))
        assert init_reply is not None
        assert init_reply["result"]["protocolVersion"] == "2024-11-05"

        # Notification (no id) must not emit a response.
        assert server.handle_request(_rpc("notifications/initialized", req_id=None)) is None

        tools_reply = server.handle_request(_rpc("tools/list", req_id=2))
        tool_names = [t["name"] for t in tools_reply["result"]["tools"]]
        assert tool_names == ["wizard_read_profile", "wizard_read_evidence", "wizard_workflow_status"]
        assert "wizard_submit_workflow" not in tool_names

        # Pre-authorized profile read under default schema_only disclosure omits sample values.
        prof_reply = server.handle_request(
            _rpc(
                "tools/call",
                {
                    "name": "wizard_read_profile",
                    "arguments": {"session_id": sess_a.id, "dataset_id": handle_a.generation_id},
                },
                req_id=3,
            )
        )
        assert prof_reply["result"]["isError"] is False
        profile = json.loads(prof_reply["result"]["content"][0]["text"])
        assert profile["name"] == "sales.csv"
        assert profile["redacted"] is True
        assert all("example" not in col for col in profile["columns"])

        # Un-authorized dataset in the same session is denied.
        denied_ds = server.handle_request(
            _rpc(
                "tools/call",
                {"name": "wizard_read_profile", "arguments": {"session_id": sess_a.id, "dataset_id": "secret.csv"}},
                req_id=4,
            )
        )
        assert denied_ds["result"]["isError"] is True
        assert "not pre-authorized" in denied_ds["result"]["content"][0]["text"]

        # Un-authorized session is denied.
        denied_sess = server.handle_request(
            _rpc(
                "tools/call",
                {"name": "wizard_read_profile", "arguments": {"session_id": sess_b.id, "dataset_id": "sales.csv"}},
                req_id=5,
            )
        )
        assert denied_sess["result"]["isError"] is True
        assert "not authorized" in denied_sess["result"]["content"][0]["text"]

        # Cross-session workflow lookup fails even if run ID is in allowlist.
        cross_wf = server.handle_request(
            _rpc(
                "tools/call",
                {"name": "wizard_workflow_status", "arguments": {"session_id": sess_a.id, "run_id": wf_b.id}},
                req_id=6,
            )
        )
        assert cross_wf["result"]["isError"] is True
        assert "not found in session" in cross_wf["result"]["content"][0]["text"]
    finally:
        session_manager.drop(sess_a.id)
        session_manager.drop(sess_b.id)


def test_mcp_disclosure_policy_respects_local_only_and_full_trust(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)

    sess = session_manager.create()
    try:
        sess.add_dataset("orders.csv", pd.DataFrame({"sku": ["A-100"], "qty": [5]}))
        sess.set_data_mode("hybrid")

        full_server = WizardStdioMcpServer(
            McpDisclosurePolicy(
                allowed_sessions=frozenset({sess.id}),
                allowed_datasets=frozenset({"orders.csv"}),
                destination_trust="full",
            )
        )
        unredacted = full_server.read_profile(sess.id, "orders.csv")
        assert unredacted["redacted"] is False
        assert unredacted["columns"][0]["example"] == "A-100"

        # Switching session to local-only forces redaction even with destination_trust="full".
        sess.set_data_mode("local-only")
        forced_redacted = full_server.read_profile(sess.id, "orders.csv")
        assert forced_redacted["redacted"] is True
        assert "example" not in forced_redacted["columns"][0]
    finally:
        session_manager.drop(sess.id)


def test_mcp_evidence_analysis_workflow_submit_and_resources(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)

    sess = session_manager.create()
    server: WizardStdioMcpServer | None = None
    try:
        sess.add_dataset("metrics.csv", pd.DataFrame({"day": ["Mon", "Tue"], "clicks": [10, 20]}))
        sess.set_data_mode("hybrid")

        state = AnalyticalState()
        claim_node = state.evidence.add_node("claim", "Clicks reached secret-metric-847293 total")
        chart_node = state.evidence.add_node("chart", "Daily clicks chart")
        state.evidence.add_edge(claim_node, chart_node, "supports")
        hyp_id = state.hypotheses.add("primary", "Traffic grew to secret-metric-847293")
        state.hypotheses.set_status(hyp_id, "supported")
        state.hypotheses.record_evidence(hyp_id, claim_node, supports=True)
        state.validations.append({"name": "non_negative", "passed": True, "detail": "min=10"})
        state.confidence = {"score": 0.9, "reason": "All 847293 clicks verified"}

        msg_id = db_mgr.append_chat_message(sess.id, "assistant", "Completed check")
        db_mgr.save_evidence_graph(sess.id, msg_id, state.evidence.to_dict())
        db_mgr.save_analysis_run(
            sess.id,
            msg_id,
            {
                "session_id": sess.id,
                "message_id": msg_id,
                "instruction": "Compare daily clicks for secret-campaign",
                "dataset_manifest": [{"name": "metrics.csv", "generation": 1}],
                "analysis": state.to_dict(),
            },
        )

        # Default schema_only disclosure strips value-bearing claim labels, hypothesis statements, and instructions.
        redacted_server = WizardStdioMcpServer(
            McpDisclosurePolicy(
                allowed_sessions=frozenset({sess.id}),
                allowed_datasets=frozenset({"metrics.csv"}),
                allowed_runs=frozenset({str(msg_id)}),
                destination_trust="schema_only",
            )
        )
        redacted_ev_res = redacted_server.handle_request(
            _rpc(
                "tools/call",
                {"name": "wizard_read_evidence", "arguments": {"session_id": sess.id, "run_id": str(msg_id)}},
                req_id=9,
            )
        )
        assert redacted_ev_res["result"]["isError"] is False, redacted_ev_res
        redacted_ev = json.loads(redacted_ev_res["result"]["content"][0]["text"])
        assert redacted_ev["redacted"] is True
        redacted_wire = json.dumps(redacted_ev)
        assert "secret-metric-847293" not in redacted_wire
        assert "secret-campaign" not in redacted_wire
        assert redacted_ev["nodes"][0]["label"] == "[claim redacted]"
        assert "statement" not in redacted_ev["hypotheses"][0]
        assert redacted_ev["hypotheses"][0]["id"] == hyp_id
        assert redacted_ev["hypotheses"][0]["status"] == "supported"

        server = WizardStdioMcpServer(
            McpDisclosurePolicy(
                allowed_sessions=frozenset({sess.id}),
                allowed_datasets=frozenset({"metrics.csv"}),
                allowed_runs=frozenset({str(msg_id)}),
                allow_submit=True,
                destination_trust="full",
            )
        )

        tools = [t["name"] for t in server.list_tools()]
        assert "wizard_submit_workflow" in tools

        # Read bounded analysis evidence graph with run-qualified IDs and list hypotheses.
        ev_res = server.handle_request(
            _rpc(
                "tools/call",
                {
                    "name": "wizard_read_evidence",
                    "arguments": {"session_id": sess.id, "run_id": str(msg_id), "max_nodes": 1},
                },
                req_id=10,
            )
        )
        assert ev_res["result"]["isError"] is False, ev_res
        evidence = json.loads(ev_res["result"]["content"][0]["text"])
        assert evidence["kind"] == "analysis_run"
        assert evidence["node_count"] == 2
        assert evidence["truncated"] is True
        assert evidence["nodes"][0]["id"] == f"run:{msg_id}:{claim_node}"
        assert evidence["nodes"][0]["label"] == "Clicks reached secret-metric-847293 total"
        assert evidence["hypotheses"][0]["statement"] == "Traffic grew to secret-metric-847293"

        # Submit opt-in workflow synchronously (without caller event loop) and confirm execution advances off pending.
        submit_res = server.handle_request(
            _rpc(
                "tools/call",
                {
                    "name": "wizard_submit_workflow",
                    "arguments": {"session_id": sess.id, "goal": "Audit daily clicks", "require_approval": True},
                },
                req_id=11,
            )
        )
        assert submit_res["result"]["isError"] is False
        submitted = json.loads(submit_res["result"]["content"][0]["text"])
        wf_id = submitted["run_id"]

        deadline = time.monotonic() + 2.0
        wf_status: dict = {}
        while time.monotonic() < deadline:
            status_res = server.handle_request(
                _rpc(
                    "tools/call",
                    {"name": "wizard_workflow_status", "arguments": {"session_id": sess.id, "run_id": wf_id}},
                    req_id=12,
                )
            )
            assert status_res["result"]["isError"] is False
            wf_status = json.loads(status_res["result"]["content"][0]["text"])
            if wf_status["status"] != "pending":
                break
            time.sleep(0.02)
        assert wf_status["run_id"] == wf_id
        assert wf_status["goal"] == "Audit daily clicks"
        assert wf_status["status"] != "pending"

        wf_ev = server.read_evidence(sess.id, wf_id)
        assert wf_ev["kind"] == "workflow_run"
        assert wf_ev["nodes"][0]["id"].startswith(f"run:{wf_id}:")

        # Resources list and read expose authorized datasets & runs.
        res_list = server.handle_request(_rpc("resources/list", req_id=13))["result"]["resources"]
        uris = {r["uri"] for r in res_list}
        assert f"wizard://datasets/{sess.id}/metrics.csv/profile" in uris
        assert f"wizard://runs/{sess.id}/{msg_id}/evidence" in uris
        assert f"wizard://runs/{sess.id}/{wf_id}/evidence" in uris

        res_read = server.handle_request(
            _rpc("resources/read", {"uri": f"wizard://datasets/{sess.id}/metrics.csv/profile"}, req_id=14)
        )
        assert json.loads(res_read["result"]["contents"][0]["text"])["name"] == "metrics.csv"
    finally:
        if server is not None:
            server.close()
        session_manager.drop(sess.id)


def test_mcp_serve_streams_ndjson_and_content_length_framing() -> None:
    server = WizardStdioMcpServer(McpDisclosurePolicy())

    # 1) Newline-delimited JSON-RPC + malformed JSON error handling.
    ndjson_in = io.BytesIO((json.dumps(_rpc("ping", req_id="p1")) + "\n{bad-json\n").encode("utf-8"))
    ndjson_out = io.BytesIO()
    server.serve_streams(ndjson_in, ndjson_out)
    lines = [json.loads(line) for line in ndjson_out.getvalue().decode("utf-8").splitlines() if line.strip()]
    assert lines[0] == {"jsonrpc": "2.0", "id": "p1", "result": {}}
    assert lines[1]["error"]["code"] == -32700

    # 2) Content-Length LSP/MCP framed JSON-RPC.
    lsp_in = io.BytesIO(_encode_lsp(_rpc("initialize", req_id=99)))
    lsp_out = io.BytesIO()
    server.serve_streams(lsp_in, lsp_out)
    raw = lsp_out.getvalue()
    assert raw.startswith(b"Content-Length: ")
    _, body = raw.split(b"\r\n\r\n", 1)
    reply = json.loads(body.decode("utf-8"))
    assert reply["id"] == 99
    assert reply["result"]["serverInfo"]["name"] == "wizard-analytics"


def test_mcp_subprocess_keeps_stdout_exclusively_jsonrpc(tmp_path: Path) -> None:
    backend_root = Path(__file__).resolve().parents[2]
    req_bytes = (
        json.dumps(_rpc("initialize", req_id=1)) + "\n" + json.dumps(_rpc("tools/list", req_id=2)) + "\n"
    ).encode("utf-8")
    env = os.environ.copy()
    env["DATA_DIR"] = str(tmp_path)
    env["LOG_DIR"] = str(tmp_path / "logs")
    env["WORKSPACE_DIR"] = str(tmp_path / "workspace")
    env["PYTHONPATH"] = str(backend_root)
    proc = subprocess.run(
        [sys.executable, "-m", "src.core.mcp.stdio_server"],
        input=req_bytes,
        capture_output=True,
        cwd=str(backend_root),
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    stdout_lines = [line for line in proc.stdout.decode("utf-8").splitlines() if line.strip()]
    assert len(stdout_lines) == 2
    parsed = [json.loads(line) for line in stdout_lines]
    assert parsed[0]["id"] == 1
    assert parsed[0]["result"]["serverInfo"]["name"] == "wizard-analytics"
    assert [t["name"] for t in parsed[1]["result"]["tools"]] == [
        "wizard_read_profile",
        "wizard_read_evidence",
        "wizard_workflow_status",
    ]
