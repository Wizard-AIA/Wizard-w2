"""Dataset upload cleanup policy at the HTTP boundary."""

from __future__ import annotations

from collections.abc import Iterator

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from src.api.api import app
from src.core.agent.flow import science_agent
from src.core.session import session_manager


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client
    session_manager.shutdown()


def test_upload_defaults_to_deterministic_cleanup_without_llm(client: TestClient, monkeypatch) -> None:
    calls: list[str] = []

    def fake_clean_dataset(df: pd.DataFrame, session, filename: str):
        calls.append(filename)
        return df, {}, "LLM cleanup ran"

    monkeypatch.setattr(science_agent, "clean_dataset", fake_clean_dataset)
    response = client.post(
        "/api/datasets",
        files={"file": ("sales.csv", b"amount\n$1,250.00\n", "text/csv")},
    )

    assert response.status_code == 200, response.text
    assert calls == []
    assert response.json()["cleaning_result"] == "Deterministic cleanup applied; LLM semantic cleaning was skipped."


def test_upload_runs_llm_cleanup_only_when_requested(client: TestClient, monkeypatch) -> None:
    calls: list[str] = []

    def fake_clean_dataset(df: pd.DataFrame, session, filename: str):
        calls.append(filename)
        return df, {}, "LLM cleanup ran"

    monkeypatch.setattr(science_agent, "clean_dataset", fake_clean_dataset)
    response = client.post(
        "/api/datasets?clean=true",
        files={"file": ("sales.csv", b"amount\n$1,250.00\n", "text/csv")},
    )

    assert response.status_code == 200, response.text
    assert calls == ["sales.csv"]
    assert response.json()["cleaning_result"] == "LLM cleanup ran"


def test_upload_survives_a_far_future_sentinel_date(client: TestClient) -> None:
    response = client.post(
        "/api/datasets",
        files={"file": ("contracts.csv", b"id,end_date\n1,9999-12-31\n2,2026-01-01\n3,\n", "text/csv")},
    )

    assert response.status_code == 200, response.text
