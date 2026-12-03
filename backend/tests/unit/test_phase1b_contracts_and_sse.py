"""Verification tests for Phase P1-B: sequence-backed SSE replay, gate decisions, session export, and Go/TS DTO sync."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from src.api.api import app
from src.core.agent.dag import DAGNode, ExecutionDAG
from src.core.infra.session_bus import session_bus
from src.core.session import session_manager
from src.core.workflows import workflow_engine


def test_workflow_gate_decision_endpoint_approve_and_deny() -> None:
    client = TestClient(app)
    sess_resp = client.post("/api/session")
    assert sess_resp.status_code == 200
    sid = sess_resp.headers["X-Session-Id"]
    headers = {"X-Session-Id": sid}

    try:
        wf_resp = client.post(
            "/api/workflows",
            headers=headers,
            json={
                "name": "Gate Endpoint Test",
                "goal": "Check explicit gate decision",
                "background": False,
                "steps": [
                    {"id": "gate_1", "name": "Gate", "action": "gate", "payload": {"subject": "explicit_gate"}},
                    {"id": "done_1", "name": "Finish", "action": "synthesize", "depends_on": ["gate_1"]},
                ],
            },
        )
        assert wf_resp.status_code == 202
        wf = wf_resp.json()
        assert wf["status"] == "paused"

        # Approve and resume synchronously via POST /nodes/{node_id}/decide
        decided = client.post(
            f"/api/workflows/{wf['id']}/nodes/gate_1/decide",
            headers=headers,
            json={"approved": True, "resume": True, "background": False},
        )
        assert decided.status_code == 200
        assert decided.json()["status"] == "completed"

        # Second workflow testing explicit denial
        wf2 = client.post(
            "/api/workflows",
            headers=headers,
            json={
                "name": "Deny Gate Test",
                "goal": "Check deny path",
                "background": False,
                "steps": [{"id": "gate_2", "name": "Gate", "action": "gate", "payload": {"subject": "deny_gate"}}],
            },
        ).json()
        assert wf2["status"] == "paused"
        denied = client.post(
            f"/api/workflows/{wf2['id']}/nodes/gate_2/decide",
            headers=headers,
            json={"approved": False, "resume": False, "background": False},
        )
        assert denied.status_code == 200
        assert denied.json()["status"] == "failed"
    finally:
        client.delete("/api/session", headers=headers)


def test_workflow_sse_sequence_replay_and_session_export() -> None:
    client = TestClient(app)
    sess = session_manager.create()
    headers = {"X-Session-Id": sess.id}
    try:
        dag = ExecutionDAG()
        dag.add_node(DAGNode(id="g1", name="Wait", action="gate", payload={"subject": "replay_gate"}))
        run = workflow_engine.create_run(sess, name="SSE Replay", goal="Test replay", dag=dag)

        base_seq = session_bus.latest_seq(sess.id)
        seq1 = session_bus.publish(sess.id, {"type": "workflow_node_started", "run_id": run.id, "node_id": "g1"})
        seq2 = session_bus.publish(sess.id, {"type": "workflow_completed", "run_id": run.id, "status": "completed"})
        assert seq2 > seq1 > base_seq

        lines: list[str] = []
        with client.stream(
            "GET",
            f"/api/workflows/{run.id}/events?after_seq={base_seq}",
            headers={**headers, "Last-Event-ID": str(base_seq)},
        ) as resp:
            assert resp.status_code == 200
            for raw in resp.iter_lines():
                if raw:
                    lines.append(raw)

        joined = "\n".join(lines)
        assert "workflow_snapshot" in joined
        assert f'"seq": {seq1}' in joined
        assert f'"seq": {seq2}' in joined

        sess.append_message("user", "Export this session")
        exported = client.get(f"/api/sessions/{sess.id}/export", headers=headers)
        assert exported.status_code == 200
        bundle = exported.json()
        assert bundle["session"]["session_id"] == sess.id
        assert any(m["content"] == "Export this session" for m in bundle["messages"])
        assert any(w["id"] == run.id for w in bundle["workflows"])
        assert isinstance(json.dumps(bundle), str)
    finally:
        session_manager.drop(sess.id)


def test_gate_denial_emits_terminal_workflow_completed_event() -> None:
    client = TestClient(app)
    sess = session_manager.create()
    headers = {"X-Session-Id": sess.id}
    try:
        wf = client.post(
            "/api/workflows",
            headers=headers,
            json={
                "name": "Gate Deny Terminal Event Test",
                "goal": "Verify terminal SSE event on deny",
                "background": False,
                "steps": [{"id": "g_deny", "name": "Gate", "action": "gate", "payload": {"subject": "deny_sse"}}],
            },
        ).json()
        assert wf["status"] == "paused"

        base_seq = session_bus.latest_seq(sess.id)
        denied = client.post(
            f"/api/workflows/{wf['id']}/nodes/g_deny/decide",
            headers=headers,
            json={"approved": False, "resume": False, "background": False},
        )
        assert denied.status_code == 200
        assert denied.json()["status"] == "failed"

        missed = session_bus.history_since(sess.id, after_seq=base_seq)
        event_types = [evt.get("type") for evt in missed]
        assert "workflow_gate_decided" in event_types
        completed = [evt for evt in missed if evt.get("type") == "workflow_completed"]
        assert completed and completed[-1]["status"] == "failed"
    finally:
        session_manager.drop(sess.id)
