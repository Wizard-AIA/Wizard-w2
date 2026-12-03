"""SQL preview rows belong in the authenticated UI response, not model results."""

from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
from fastapi.testclient import TestClient

from src.api.api import app
from src.config import settings
from src.core.agent.dag import DAGNode
from src.core.session import session_manager
from src.core.tools.sql_tool import run_read_only_sql
from src.core.workflows.engine import WorkflowEngine


def test_workflow_sql_route_returns_preview_rows_under_schema_only(monkeypatch) -> None:
    """The API caller needs preview values even when model-bound data is redacted."""
    monkeypatch.setattr("src.core.tools.sql_tool.session_requires_redaction", lambda *_args: True)
    with TestClient(app) as client:
        response = client.post("/api/session")
        headers = {"X-Session-Id": response.json()["session_id"]}
        session = session_manager.get(headers["X-Session-Id"])
        assert session is not None
        try:
            session.add_dataset("sales.csv", pd.DataFrame({"region": ["North"], "revenue": [125]}))

            result = client.post(
                "/api/workflows/sql",
                headers=headers,
                json={"query": "SELECT region, revenue FROM df"},
            )

            assert result.status_code == 200, result.text
            assert result.json()["rows"] == [{"region": "North", "revenue": 125}]
        finally:
            session_manager.drop(session.id)


def test_sql_helper_keeps_model_facing_results_redacted_by_default(monkeypatch) -> None:
    """Non-UI callers retain the old safe default unless they opt into previews."""
    monkeypatch.setattr("src.core.tools.sql_tool.session_requires_redaction", lambda *_args: True)
    session = session_manager.create()
    try:
        session.add_dataset("sales.csv", pd.DataFrame({"region": ["North"], "revenue": [125]}))

        result = run_read_only_sql(session=session, query="SELECT region, revenue FROM df")

        assert result.row_count == 1
        assert result.rows == []
    finally:
        session_manager.drop(session.id)


def test_a_cloud_default_provider_counts_when_no_role_is_assigned(monkeypatch) -> None:
    """The rows went to a cloud default because an unset role was read as local."""
    monkeypatch.setattr(settings, "API_PROVIDER", "openai")
    session = session_manager.create()
    try:
        session.data_mode = "hybrid"
        session.data_policy.schema_only = True
        session.models.manager_provider = None
        session.add_dataset("sales.csv", pd.DataFrame({"region": ["North"], "revenue": [125]}))

        result = run_read_only_sql(session=session, query="SELECT region, revenue FROM df")

        assert result.rows == []
    finally:
        session_manager.drop(session.id)


async def test_workflow_sql_node_keeps_model_facing_rows_redacted(monkeypatch) -> None:
    """The workflow's model-bound result keeps the helper's redacted default."""
    monkeypatch.setattr("src.core.tools.sql_tool.session_requires_redaction", lambda *_args: True)
    session = session_manager.create()
    try:
        session.add_dataset("sales.csv", pd.DataFrame({"region": ["North"], "revenue": [125]}))
        node = DAGNode(id="sql", name="SQL", action="sql", payload={"query": "SELECT * FROM df"})

        result = await WorkflowEngine._handle_sql(SimpleNamespace(id="run-1"), node, session)  # type: ignore[arg-type]

        assert result["row_count"] == 1
        assert result["rows"] == []
    finally:
        session_manager.drop(session.id)
