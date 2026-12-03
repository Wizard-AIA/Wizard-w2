"""Regression coverage for session durability, admission, and memory recency fixes."""

from __future__ import annotations

import time
from collections.abc import Iterator

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from src.api.api import app
from src.config import settings
from src.core.database import db_mgr
from src.core.infra.turn_locks import turn_lock
from src.core.session import session_manager


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client


def test_dataset_policy_route_persists_override_and_clear(client: TestClient, session) -> None:
    session.add_dataset("payroll.csv", pd.DataFrame({"salary": [1]}))
    headers = {"X-Session-Id": session.id}

    changed = client.put("/api/data-mode/dataset/payroll.csv", json={"schema_only": True}, headers=headers)
    assert changed.status_code == 200
    assert db_mgr.get_session_record(session.id)["data_policy"]["per_dataset"] == {"payroll.csv": True}

    session_manager._sessions.pop(session.id)
    restored = session_manager.get(session.id)
    assert restored is not None and restored.data_policy.schema_only_for("payroll.csv")

    cleared = client.delete("/api/data-mode/dataset/payroll.csv", headers=headers)
    assert cleared.status_code == 200
    assert "payroll.csv" not in db_mgr.get_session_record(session.id)["data_policy"]["per_dataset"]


def test_permissions_profile_and_custom_rulings_survive_rehydration(client: TestClient, session) -> None:
    session.permissions.grant("library_install", "package-a")
    changed = client.post(
        "/api/permissions",
        json={"profile": "custom", "categories": {"network": "deny"}},
        headers={"X-Session-Id": session.id},
    )
    assert changed.status_code == 200
    session_manager._sessions.pop(session.id)

    restored = session_manager.get(session.id)
    assert restored is not None
    assert restored.permissions.profile == "custom"
    assert restored.permissions.custom["network"] == "deny"
    assert restored.permissions.grants == set(), "consent grants remain session scoped"


@pytest.mark.asyncio
async def test_capacity_eviction_skips_sessions_with_an_active_turn_lock(session, monkeypatch) -> None:
    monkeypatch.setattr(settings, "SESSION_MAX_ACTIVE", 1)
    lock = turn_lock(session.id)
    await lock.acquire()
    newcomer = None
    try:
        newcomer = session_manager.create()
        assert session_manager._sessions.get(session.id) is session
        assert session_manager.active_count == 2, "capacity may temporarily exceed the cap while all victims are busy"
    finally:
        lock.release()
        if newcomer is not None:
            session_manager.drop(newcomer.id)


def test_provider_discovery_does_not_expose_new_provider_with_old_model(
    client: TestClient, session, monkeypatch
) -> None:
    from src.api.routes import meta

    session.models.manager = "old-ollama-tag"
    session.models.manager_provider = "ollama"

    def suggest(provider: str) -> dict[str, str]:
        assert provider == "lmstudio"
        assert (session.models.manager_provider, session.models.manager) == ("ollama", "old-ollama-tag")
        return {"manager": "new-lmstudio-model"}

    monkeypatch.setattr(meta.model_registry, "suggest", suggest)
    response = client.post(
        "/api/models",
        json={"manager_provider": "lmstudio"},
        headers={"X-Session-Id": session.id},
    )
    assert response.status_code == 200
    assert response.json()["models"]["manager_provider"] == "lmstudio"
    assert response.json()["models"]["manager"] == "new-lmstudio-model"


def test_config_rejects_unknown_provider_before_mutating_settings(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(settings, "API_PROVIDER", "ollama")
    response = client.patch("/api/config", json={"api_provider": "ollmaa"})
    assert response.status_code == 422
    assert settings.API_PROVIDER == "ollama"


def test_limited_memory_retrieval_uses_the_newest_entries() -> None:
    session_id = f"audit-recent-{time.time_ns()}"
    base = time.time()
    for index in range(205):
        db_mgr.save_memory(
            timestamp=base + index,
            instruction=f"instruction-{index}",
            plan="",
            code="",
            result="",
            session_id=session_id,
        )

    memories = db_mgr.get_memories(session_id=session_id, limit=200)
    assert len(memories) == 200
    assert memories[0]["instruction"] == "instruction-5"
    assert memories[-1]["instruction"] == "instruction-204"


def test_data_mode_persists_sessions_and_reports_blocked_roles(client: TestClient, session, monkeypatch) -> None:
    # The route sets these server-wide: restored here so no later test inherits them.
    monkeypatch.setenv("DATA_MODE", settings.DATA_MODE)
    monkeypatch.setenv("DATA_SCHEMA_ONLY", str(settings.DATA_SCHEMA_ONLY).lower())
    monkeypatch.setattr(settings, "DATA_MODE", settings.DATA_MODE)
    monkeypatch.setattr(settings, "DATA_SCHEMA_ONLY", settings.DATA_SCHEMA_ONLY)
    session.data_mode = "hybrid"
    session.models.manager_provider = "gemini"
    session.models.manager = "gemini-2.5-flash"

    response = client.post(
        "/api/data-mode",
        json={"mode": "local-only", "schema_only": True},
        headers={"X-Session-Id": session.id},
    )
    assert response.status_code == 200
    assert any("Reasoning is set to gemini" in note for note in response.json()["blocked_roles"])
    record = db_mgr.get_session_record(session.id)
    assert record["data_mode"] == "local-only"
    assert record["data_policy"]["schema_only"] is True
    assert record["models"]["manager_provider"] == "gemini"

    # Still reported after a reload: it is the state, not an event.
    later = client.get("/api/data-mode", headers={"X-Session-Id": session.id}).json()
    assert later["blocked_roles"] == response.json()["blocked_roles"]
