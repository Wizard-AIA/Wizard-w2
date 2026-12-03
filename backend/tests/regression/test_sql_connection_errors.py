"""A fresh Postgres install could not open a connection, and SQL on it answered 500."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api.api import app
from src.core.connectors.spec import ConnectorError, DriverMissing


ROOT = Path(__file__).parents[3]


def test_the_postgres_extra_installs_everything_a_connection_needs() -> None:
    lines = (ROOT / "requirements-postgres.txt").read_text().lower().splitlines()
    packages = {line.split(">")[0].split("=")[0].split("[")[0] for line in lines if line and not line.startswith("#")}

    assert {"sqlalchemy", "psycopg"} <= packages


@pytest.mark.parametrize(
    ("error", "status", "needle"),
    [
        (DriverMissing("relational", "sqlalchemy", "SQLAlchemy"), 501, "SQLAlchemy"),
        (ConnectorError("The query failed.", detail="no such table: x"), 400, "no such table"),
    ],
)
def test_connection_failures_say_what_is_wrong(monkeypatch, error, status, needle) -> None:
    def fail(**_kwargs):
        raise error

    monkeypatch.setattr("src.api.routes.workflows.run_read_only_sql", fail)

    response = TestClient(app).post("/api/workflows/sql", json={"query": "select 1", "connection_id": "c"})

    assert response.status_code == status
    assert needle in response.json()["detail"]
