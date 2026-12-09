"""Tests for hosted Cloud Mode isolation, capability auth, BYOK keys, and demo quotas."""

from __future__ import annotations

import io
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.api.api import app
from src.api.deps import hosted_demo_ip_limiter, rate_limiter
from src.config import Settings, settings
from src.core.agent.orchestrator import RunResult, orchestrator
from src.core.llm import LLMRole, llm_provider
from src.core.llm.request_keys import session_key_scope
from src.core.session import session_manager


@pytest.fixture
def hosted_env(monkeypatch: pytest.MonkeyPatch):
    rate_limiter.reset()
    hosted_demo_ip_limiter.reset()
    monkeypatch.setattr(settings, "HOSTED_MODE", True)
    monkeypatch.setattr(settings, "API_PROVIDER", "gemini")
    monkeypatch.setattr(settings, "HOSTED_DEMO_MAX_TURNS", 2)
    monkeypatch.setattr(settings, "HOSTED_DEMO_IP_DAILY_TURNS", 10)
    monkeypatch.setattr(settings, "HOSTED_DEMO_PROVIDER", "gemini")
    monkeypatch.setattr(settings, "HOSTED_DEMO_MODEL", "gemini-2.5-flash")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "server-demo-gemini-key")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "server-openai-secret-never-exposed")
    monkeypatch.setattr(settings, "DATA_MODE", "cloud-only")
    monkeypatch.setattr(settings, "DATA_SCHEMA_ONLY", True)
    monkeypatch.setattr(settings, "CORS_ALLOW_ORIGINS", "https://app.wizard.example")
    yield
    rate_limiter.reset()
    hosted_demo_ip_limiter.reset()


def test_hosted_settings_apply_conservative_boundaries() -> None:
    cfg = Settings(WIZARD_NO_ENV_FILE="1", HOSTED_MODE=True, API_PROVIDER="ollama", DATA_MODE="local-only")
    assert cfg.data_mode == "cloud-only"
    assert cfg.API_PROVIDER == "gemini"
    assert cfg.EXECUTION_BACKEND == "docker"
    assert cfg.HOST_SANDBOX == "require"
    assert cfg.SANDBOX_NETWORK_DISABLED is True
    assert cfg.SANDBOX_MEM_LIMIT == "512m"
    assert cfg.MAX_UPLOAD_BYTES == 25 * 1024 * 1024
    assert cfg.SESSION_TTL_SECONDS == 1800
    assert cfg.SESSION_MAX_ACTIVE == 16

    paas_cfg = Settings(
        WIZARD_NO_ENV_FILE="1",
        HOSTED_MODE=True,
        EXECUTION_BACKEND="host",
        HOST_SANDBOX="best-effort",
    )
    assert paas_cfg.EXECUTION_BACKEND == "host"
    assert paas_cfg.HOST_SANDBOX == "best-effort"
    assert paas_cfg.HOST_SANDBOX_NETWORK == "deny"

    unsafe_cfg = Settings(WIZARD_NO_ENV_FILE="1", HOSTED_MODE=True, EXECUTION_BACKEND="inprocess")
    assert unsafe_cfg.EXECUTION_BACKEND == "docker"


def test_hosted_capability_token_blocks_forged_and_cross_session_access(hosted_env) -> None:
    with TestClient(app) as client:
        created = client.post("/api/session")
        assert created.status_code == 200
        sid = created.headers["X-Session-Id"]
        tok = created.headers["X-Session-Token"]
        assert sid and tok
        body = created.json()
        assert body["hosted_mode"] is True
        assert body["has_custom_data"] is False
        assert body["demo_turns_remaining"] == 2
        assert len(body["datasets"]) == 3
        assert len(body["documents"]) == 1

        # Missing or wrong token is rejected.
        assert client.get("/api/session", headers={"X-Session-Id": sid}).status_code == 401
        assert client.get("/api/session", headers={"X-Session-Id": sid, "X-Session-Token": "wrong"}).status_code == 401
        # Valid token succeeds.
        assert client.get("/api/session", headers={"X-Session-Id": sid, "X-Session-Token": tok}).status_code == 200

        # Admin and local-only routes are locked down.
        headers = {"X-Session-Id": sid, "X-Session-Token": tok}
        assert client.get("/api/sessions", headers=headers).status_code == 403
        assert client.get(f"/api/sessions/{sid}/export", headers=headers).status_code == 403
        assert client.patch("/api/config", json={"host_sandbox": "off"}, headers=headers).status_code == 403
        assert (
            client.put("/api/providers/openai/credentials", json={"api_key": "sk-x"}, headers=headers).status_code
            == 403
        )
        assert client.get("/api/models/downloads", headers=headers).status_code == 403
        assert client.get("/api/connections", headers=headers).status_code == 403
        assert client.get("/api/dlq", headers=headers).status_code == 403
        assert client.post("/api/data-mode", json={"mode": "local-only"}, headers=headers).status_code == 409

        # Visitor can toggle schema_only on their own session without mutating global config.
        toggled = client.post("/api/data-mode", json={"schema_only": False}, headers=headers)
        assert toggled.status_code == 200
        assert toggled.json()["schema_only"] is False
        assert settings.DATA_SCHEMA_ONLY is True

        client.delete("/api/session", headers=headers)


def test_hosted_demo_quota_and_byok_isolation(hosted_env, monkeypatch: pytest.MonkeyPatch) -> None:
    seen_keys: list[str] = []

    async def fake_run(*, session, instruction, **_kwargs):
        prov = settings.resolve_provider(session.models.manager_provider)
        seen_keys.append(settings.provider_api_key(prov))
        return RunResult(
            answer=f"ok:{instruction}", code="print(1)", thought="", plan="", image=None, status="completed"
        )

    monkeypatch.setattr(orchestrator, "run", fake_run)

    with TestClient(app) as client:
        created = client.post("/api/session")
        sid = created.headers["X-Session-Id"]
        tok = created.headers["X-Session-Token"]
        headers = {"X-Session-Id": sid, "X-Session-Token": tok}

        # Demo turns 1 and 2 succeed using the server demo Gemini key.
        assert client.post("/api/chat", json={"message": "q1", "mode": "fast"}, headers=headers).status_code == 200
        assert client.post("/api/chat", json={"message": "q2", "mode": "fast"}, headers=headers).status_code == 200
        assert seen_keys == ["server-demo-gemini-key", "server-demo-gemini-key"]

        # Turn 3 exceeds the free demo quota and requires BYOK.
        over = client.post("/api/chat", json={"message": "q3", "mode": "fast"}, headers=headers)
        assert over.status_code == 402
        assert over.json()["detail"]["code"] == "byok_required"

        # Another session cannot use the server OpenAI secret key directly.
        s2_resp = client.post("/api/session")
        s2 = session_manager.get(s2_resp.headers["X-Session-Id"])
        assert s2 is not None
        with session_key_scope(s2, allow_demo_fallback=False):
            assert settings.provider_api_key("openai") == ""
            assert settings.provider_api_key("gemini") == ""

        # Adding a BYOK key on session 1 unlocks unlimited runs with that visitor's key only.
        saved = client.put(
            "/api/session/llm-keys",
            json={"provider": "openai", "api_key": "visitor-openai-key"},
            headers=headers,
        )
        assert saved.status_code == 200
        assert saved.json()["byok_providers"] == ["openai"]
        model_switched = client.post(
            "/api/models",
            json={
                "manager_provider": "openai",
                "manager": "gpt-4o-mini",
                "worker_provider": "openai",
                "worker": "gpt-4o-mini",
            },
            headers=headers,
        )
        assert model_switched.status_code == 200

        r3 = client.post("/api/chat", json={"message": "q3", "mode": "fast"}, headers=headers)
        assert r3.status_code == 200
        assert seen_keys[-1] == "visitor-openai-key"
        assert settings.OPENAI_API_KEY == "server-openai-secret-never-exposed"

        # Custom CSV upload on a fresh session flips has_custom_data and requires BYOK immediately.
        s3 = client.post("/api/session")
        h3 = {"X-Session-Id": s3.headers["X-Session-Id"], "X-Session-Token": s3.headers["X-Session-Token"]}
        up = client.post(
            "/api/datasets",
            files={"file": ("custom.csv", io.BytesIO(b"a,b\n1,2\n"), "text/csv")},
            headers=h3,
        )
        assert up.status_code == 200
        blocked = client.post("/api/chat", json={"message": "sum a", "mode": "fast"}, headers=h3)
        assert blocked.status_code == 402
        assert blocked.json()["detail"]["code"] == "byok_required"

        client.delete("/api/session", headers=headers)
        client.delete("/api/session", headers={"X-Session-Id": s2.id, "X-Session-Token": s2.capability_token})
        client.delete("/api/session", headers=h3)


def test_hosted_websocket_requires_valid_capability_token_and_enforces_quota(
    hosted_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_run(*, session, instruction, emitter=None, **_kwargs):
        from src.core.agent.events import EventType, emit

        del session
        await emit(emitter, EventType.FINAL, response=f"ws:{instruction}", code="", status="completed")
        return RunResult(answer=f"ws:{instruction}", code="", thought="", plan="", image=None, status="completed")

    monkeypatch.setattr(orchestrator, "run", fake_run)

    with TestClient(app) as client:
        created = client.post("/api/session")
        sid = created.headers["X-Session-Id"]
        tok = created.headers["X-Session-Token"]

        # Wrong token is rejected over WebSocket.
        with client.websocket_connect(f"/ws/chat?session={sid}&token=bad-token") as ws:
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["code"] == "unauthorized"

        # Matching capability token connects and runs within free demo quota, then blocks with byok_required.
        with client.websocket_connect(f"/ws/chat?session={sid}&token={tok}") as ws:
            hello = ws.receive_json()
            assert hello["type"] == "session"
            assert hello["session_id"] == sid

            ws.send_json({"type": "message", "content": "hi 1", "mode": "fast"})
            assert ws.receive_json()["type"] == "final"

            ws.send_json({"type": "message", "content": "hi 2", "mode": "fast"})
            assert ws.receive_json()["type"] == "final"

            ws.send_json({"type": "message", "content": "hi 3", "mode": "fast"})
            blocked = ws.receive_json()
            assert blocked["type"] == "error"
            assert blocked["code"] == "byok_required"

        client.delete("/api/session", headers={"X-Session-Id": sid, "X-Session-Token": tok})


def test_byok_model_specs_never_share_cached_clients() -> None:
    spec_a = llm_provider.resolve(LLMRole.MANAGER, model="gpt-4o-mini", provider="openai", data_mode="cloud-only")
    spec_a_with_key = SimpleNamespace(
        **{**spec_a.__dict__, "api_key": "key-alpha"},
    )
    from dataclasses import replace

    real_a = replace(spec_a, api_key="key-alpha")
    real_b = replace(spec_a, api_key="key-beta")
    del spec_a_with_key
    assert real_a.cache_key() != real_b.cache_key()
