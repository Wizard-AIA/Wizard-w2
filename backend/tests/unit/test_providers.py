"""Provider resolution, LM Studio discovery and per-role backend routing.

The invariant these protect: *which* backend a call goes to is a property of the
request, not of the process. Every helper here is exercised without touching a
network -- the HTTP layer is stubbed at ``_get_json``.
"""

from __future__ import annotations

from typing import Any

import pytest

from src.config import PROVIDERS, settings
from src.core.agent.orchestrator import AnalysisOrchestrator
from src.core.llm import LLMRole, llm_provider
from src.core.llm.provider import LLMProvider, LLMUnavailableError, clean_llm_error_message, is_small_model
from src.core.llm.registry import ModelRegistry, classify
from src.core.session import session_manager


# --------------------------------------------------------------------------- #
# Settings-level resolution
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("name", PROVIDERS)
def test_every_declared_provider_resolves_to_itself(name: str) -> None:
    assert settings.resolve_provider(name) == name


@pytest.mark.parametrize("value", ["", None, "   ", "not-a-provider", "OLLAMA_TYPO"])
def test_unknown_provider_falls_back_to_the_configured_default(value: str | None) -> None:
    assert settings.resolve_provider(value) == settings.API_PROVIDER


def test_provider_lookup_is_case_insensitive() -> None:
    assert settings.resolve_provider("LMStudio") == "lmstudio"


@pytest.mark.parametrize(
    "configured",
    ["http://localhost:1234", "http://localhost:1234/", "http://localhost:1234/v1", "http://localhost:1234/v1/"],
)
def test_lmstudio_url_is_normalised_to_a_bare_root(monkeypatch: pytest.MonkeyPatch, configured: str) -> None:
    """LM Studio's own UI shows the `/v1` form, so people paste that."""
    monkeypatch.setattr(settings, "LMSTUDIO_BASE_URL", settings.__class__._normalize_lmstudio_url(configured))
    assert settings.provider_root_url("lmstudio") == "http://localhost:1234"


def test_lmstudio_inference_url_carries_the_v1_segment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "LMSTUDIO_BASE_URL", "http://localhost:1234")
    assert settings.provider_openai_base_url("lmstudio") == "http://localhost:1234/v1"


def test_gateway_url_is_used_verbatim(monkeypatch: pytest.MonkeyPatch) -> None:
    """A hand-configured gateway already includes its version segment."""
    monkeypatch.setattr(settings, "GATEWAY_API_URL", "https://gateway.example/v1")
    assert settings.provider_openai_base_url("custom_gateway") == "https://gateway.example/v1"


def test_api_keys_are_kept_per_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "LMSTUDIO_API_KEY", "lms-key")
    monkeypatch.setattr(settings, "GATEWAY_API_KEY", "gw-key")
    assert settings.provider_api_key("lmstudio") == "lms-key"
    assert settings.provider_api_key("custom_gateway") == "gw-key"


def test_local_providers_are_configured_without_a_gateway_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "GATEWAY_API_URL", "")
    assert settings.provider_is_configured("ollama") is True
    assert settings.provider_is_configured("lmstudio") is True
    assert settings.provider_is_configured("custom_gateway") is False


# --------------------------------------------------------------------------- #
# ModelSpec
# --------------------------------------------------------------------------- #
def test_resolve_targets_the_requested_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "LMSTUDIO_BASE_URL", "http://localhost:1234")
    spec = llm_provider.resolve(LLMRole.WORKER, model="qwen-coder", provider="lmstudio")
    assert spec.provider == "lmstudio"
    assert spec.base_url == "http://localhost:1234/v1"


def test_resolve_without_a_provider_uses_the_default() -> None:
    spec = llm_provider.resolve(LLMRole.MANAGER)
    assert spec.provider == settings.API_PROVIDER


def test_a_new_session_routes_roles_to_their_configured_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "API_PROVIDER", "ollama")
    monkeypatch.setattr(settings, "WORKER_PROVIDER", "gemini")
    monkeypatch.setattr(settings, "DATA_MODE", "hybrid")
    monkeypatch.setattr(settings, "DATA_SCHEMA_ONLY", True)
    session = session_manager.create()
    try:
        assert session.models.worker_provider == "gemini"
        assert session.models.manager_provider is None
        # The redaction decision must follow the worker to the cloud, not the
        # local default.
        assert AnalysisOrchestrator._redact_for(session, "worker") is True
        assert AnalysisOrchestrator._redact_for(session, "manager") is False
    finally:
        session_manager.drop(session.id)


def test_a_role_provider_the_data_mode_forbids_is_not_seeded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "WORKER_PROVIDER", "gemini")
    monkeypatch.setattr(settings, "DATA_MODE", "local-only")
    session = session_manager.create()
    try:
        assert session.models.worker_provider is None
    finally:
        session_manager.drop(session.id)


@pytest.mark.parametrize("model", ["qwen3:4b", "llama3.2:3b-instruct-q4_K_M", "smollm:0.5b"])
def test_small_models_are_recognised(model: str) -> None:
    assert is_small_model(model)


@pytest.mark.parametrize("model", ["qwen3:8b", "gemma3:12b", "llama3.1:70b", "gemini-2.5-flash"])
def test_larger_models_are_not_small(model: str) -> None:
    assert not is_small_model(model)


def test_a_503_elsewhere_in_a_message_is_not_an_outage() -> None:
    message = clean_llm_error_message("context window exceeded: 503 tokens over", provider="gemini")
    assert "temporarily unavailable" not in message


def test_compact_model_caps_even_an_explicit_output_limit() -> None:
    spec = llm_provider.resolve(LLMRole.WORKER, model="qwen3:4b", provider="ollama", max_tokens=4096)
    assert spec.max_tokens == 1024


def test_large_model_keeps_its_requested_output_limit() -> None:
    spec = llm_provider.resolve(LLMRole.WORKER, model="qwen3:8b", provider="ollama", max_tokens=4096)
    assert spec.max_tokens == 4096


def test_ollama_spec_points_at_the_bare_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """ChatOllama builds its own paths; handing it a `/v1` base would break it."""
    monkeypatch.setattr(settings, "OLLAMA_BASE_URL", "http://localhost:11434")
    spec = llm_provider.resolve(LLMRole.MANAGER, provider="ollama")
    assert spec.base_url == "http://localhost:11434"


def test_same_model_name_on_two_providers_has_distinct_cache_keys() -> None:
    """Otherwise the first backend used would answer for the second one too."""
    first = llm_provider.resolve(LLMRole.WORKER, model="qwen2.5-coder", provider="ollama")
    second = llm_provider.resolve(LLMRole.WORKER, model="qwen2.5-coder", provider="lmstudio")
    assert first.cache_key() != second.cache_key()


def test_unavailable_message_names_the_endpoint() -> None:
    """'No client available' with no host is not actionable for a local daemon."""
    spec = llm_provider.resolve(LLMRole.WORKER, model="mystery", provider="lmstudio")
    message = llm_provider._unavailable_message(spec)
    assert "lmstudio" in message and spec.base_url in message and "mystery" in message


@pytest.mark.parametrize("status", [503, 504])
def test_service_gateway_errors_are_actionable_without_raw_empty_body(status: int) -> None:
    message = clean_llm_error_message(f"Error code: {status} - []", provider="gemini", model="qwen3:4b")
    assert "temporarily unavailable" in message
    assert "qwen3:4b" in message
    assert "[]" not in message


@pytest.mark.parametrize(
    ("provider", "model", "advice"),
    [
        ("gemini", "gemini-3.5-flash", "pick 'gemini-2.5-flash'"),
        ("gemini", "gemini-2.5-flash", "pick another model"),
        ("openai", "gpt-x", "pick another model"),
    ],
)
def test_an_overloaded_model_says_what_else_to_pick(provider: str, model: str, advice: str) -> None:
    """Google kept answering 503 for the auto-picked model while 2.5-flash worked."""
    assert advice in clean_llm_error_message("Error code: 503 - []", provider=provider, model=model)


def test_zero_gemini_quota_is_not_presented_as_a_transient_rate_limit() -> None:
    message = clean_llm_error_message(
        "Error code: 429 - {'error': {'message': 'limit: 0 for free_tier'}}", provider="gemini"
    )
    assert "0 free-tier quota" in message
    assert "switch to 'gemini-2.5-flash'" in message


def test_a_per_minute_free_tier_limit_is_not_reported_as_no_quota() -> None:
    message = clean_llm_error_message(
        "429 Quota exceeded for metric: generate_content_free_tier_requests, limit: 10, "
        "model: gemini-2.5-flash. Please retry in 57.1s",
        provider="gemini",
    )
    assert "0 free-tier quota" not in message
    assert "retry in 57.1s" in message


def test_zero_quota_advice_never_names_the_model_that_has_none() -> None:
    message = clean_llm_error_message("429 limit: 0, model: gemini-2.5-flash", provider="gemini")
    assert "switch to 'gemini-2.5-flash'" not in message


# --------------------------------------------------------------------------- #
# Cloud providers, resolved through the same path as the local ones
# --------------------------------------------------------------------------- #
def test_a_cloud_provider_resolves_like_any_other(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ANTHROPIC_BASE_URL", "https://api.anthropic.com/v1")
    spec = llm_provider.resolve(LLMRole.MANAGER, model="claude-sonnet-4-5", provider="anthropic", data_mode="hybrid")
    assert spec.provider == "anthropic"
    assert spec.base_url == "https://api.anthropic.com/v1"
    assert spec.api_style == "anthropic"


def test_the_wire_dialect_comes_from_the_descriptor() -> None:
    """Nothing below `resolve` may branch on a provider name."""
    styles = {
        name: llm_provider.resolve(LLMRole.MANAGER, model="m", provider=name, data_mode="hybrid").api_style
        for name in PROVIDERS
    }
    assert styles == {
        "ollama": "ollama",
        "lmstudio": "openai",
        "anthropic": "anthropic",
        "openai": "openai",
        "gemini": "openai",
        "custom_gateway": "openai",
    }


def test_a_cloud_role_gets_no_keep_alive() -> None:
    """Keep-alive is an instruction to a local daemon. A hosted endpoint has no
    residency to manage, and sending one would be meaningless."""
    spec = llm_provider.resolve(LLMRole.MANAGER, model="claude-sonnet-4-5", provider="anthropic", data_mode="hybrid")
    assert spec.keep_alive == ""


def test_the_same_model_on_two_cloud_providers_has_distinct_cache_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "GATEWAY_API_URL", "https://gateway.example/v1")
    first = llm_provider.resolve(LLMRole.MANAGER, model="gpt-4o", provider="openai", data_mode="hybrid")
    second = llm_provider.resolve(LLMRole.MANAGER, model="gpt-4o", provider="custom_gateway", data_mode="hybrid")
    assert first.cache_key() != second.cache_key()


def test_a_missing_key_is_reported_as_a_missing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Not as an unreachable endpoint: the two have completely different fixes."""
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "")
    spec = llm_provider.resolve(LLMRole.MANAGER, model="claude-sonnet-4-5", provider="anthropic", data_mode="hybrid")
    message = llm_provider._unavailable_message(spec)
    assert "API key" in message
    assert "ANTHROPIC_API_KEY" in message


def test_the_anthropic_client_is_actually_constructible(monkeypatch: pytest.MonkeyPatch) -> None:
    """Built for real, not mocked.

    Every other test in this file stubs the client out, so a wrong keyword here
    -- the output bound is `max_tokens_to_sample`, and `stop` must be passed --
    would only surface at runtime, on a machine with a real key, which is not
    this one. No network call is made: constructing the client does not talk to
    anything.
    """
    pytest.importorskip("langchain_anthropic", reason="not installed here; it is in requirements.txt")

    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-not-a-real-key")
    spec = llm_provider.resolve(
        LLMRole.MANAGER, model="claude-sonnet-4-5", provider="anthropic", max_tokens=1024, data_mode="hybrid"
    )
    client = llm_provider._build_client(spec)

    assert client is not None
    assert type(client).__name__ == "ChatAnthropic"
    assert getattr(client, "model", None) == "claude-sonnet-4-5"
    assert getattr(client, "max_tokens", None) == 1024


def test_a_missing_anthropic_package_says_what_to_install(monkeypatch: pytest.MonkeyPatch) -> None:
    """Degrade with an instruction, never with a bare "no client available"."""
    import builtins

    real_import = builtins.__import__

    def refuse(name, *args, **kwargs):
        if name == "langchain_anthropic":
            raise ImportError("No module named 'langchain_anthropic'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-not-a-real-key")
    monkeypatch.setattr(builtins, "__import__", refuse)

    spec = llm_provider.resolve(LLMRole.MANAGER, model="claude-sonnet-4-5", provider="anthropic", data_mode="hybrid")
    with pytest.raises(LLMUnavailableError, match="langchain-anthropic"):
        llm_provider._build_client(spec)


def test_anthropic_discovery_sends_its_own_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Anthropic is not OpenAI-shaped: `x-api-key` and a required version header."""
    seen: dict[str, Any] = {}

    def fake_get(self, provider, url, headers=None, *, quiet=False):
        seen["url"] = url
        seen["headers"] = headers or {}
        return {"data": [{"id": "claude-sonnet-4-5", "display_name": "Claude Sonnet 4.5"}]}

    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setattr(ModelRegistry, "_get_json", fake_get)

    models = ModelRegistry().list_models(provider="anthropic")
    assert [m.name for m in models] == ["claude-sonnet-4-5"]
    assert seen["headers"]["x-api-key"] == "sk-ant-test"
    assert "anthropic-version" in seen["headers"]


def test_anthropic_without_a_key_says_so_instead_of_asking(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unauthenticated request returns 401, which would be recorded as an
    unreachable host — pointing the user at the wrong problem."""
    called = False

    def fake_get(self, provider, url, headers=None, *, quiet=False):
        nonlocal called
        called = True
        return None

    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "")
    monkeypatch.setattr(ModelRegistry, "_get_json", fake_get)

    registry = ModelRegistry()
    assert registry.list_models(provider="anthropic") == []
    assert called is False
    assert "key" in (registry.error_for("anthropic") or "")


def test_available_providers_describes_the_whole_table() -> None:
    entries = ModelRegistry().available_providers("hybrid")
    assert [entry["id"] for entry in entries] == list(PROVIDERS)
    assert all(entry["kind"] in ("local", "cloud") for entry in entries)
    assert all(entry["label"] for entry in entries)


def test_available_providers_marks_what_the_mode_forbids() -> None:
    entries = {entry["id"]: entry for entry in ModelRegistry().available_providers("local-only")}
    assert entries["ollama"]["allowed"] is True
    assert entries["anthropic"]["allowed"] is False


def test_available_providers_never_carries_a_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-secret-value")
    entries = ModelRegistry().available_providers("hybrid")
    assert "sk-ant-secret-value" not in str(entries)
    assert next(entry for entry in entries if entry["id"] == "anthropic")["has_key"] is True


# --------------------------------------------------------------------------- #
# Discovery
# --------------------------------------------------------------------------- #
LMSTUDIO_NATIVE_PAYLOAD: dict[str, Any] = {
    "data": [
        {
            "id": "qwen2.5-coder-7b-instruct",
            "type": "llm",
            "arch": "qwen2",
            "quantization": "Q4_K_M",
            "state": "loaded",
            "max_context_length": 32768,
        },
        {
            "id": "llava-v1.5-7b",
            "type": "vlm",
            "arch": "llama",
            "quantization": "Q4_0",
            "state": "not-loaded",
            "max_context_length": 4096,
        },
        {
            "id": "text-embedding-nomic-embed-text-v1.5",
            "type": "embeddings",
            "arch": "nomic-bert",
            "state": "not-loaded",
        },
    ]
}


def _registry_returning(payloads: dict[str, Any]) -> ModelRegistry:
    """A registry whose HTTP layer answers from a URL->payload map."""
    registry = ModelRegistry()
    calls: list[str] = []

    def fake_get(provider: str, url: str, headers: dict[str, str] | None = None, *, quiet: bool = False):
        calls.append(url)
        payload = payloads.get(url)
        if payload is None:
            registry._errors[provider] = f"Could not reach {provider} at {url}: refused"
        return payload

    registry._get_json = fake_get  # type: ignore[assignment]
    registry.calls = calls  # type: ignore[attr-defined]
    return registry


def test_lmstudio_native_metadata_beats_name_guessing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "LMSTUDIO_BASE_URL", "http://lms:1234")
    registry = _registry_returning({"http://lms:1234/api/v0/models": LMSTUDIO_NATIVE_PAYLOAD})

    models = {m.name: m for m in registry.list_models(provider="lmstudio")}

    coder = models["qwen2.5-coder-7b-instruct"]
    assert "code" in coder.capabilities  # name-derived hint merged in
    assert "chat" in coder.capabilities
    assert coder.quantization == "Q4_K_M"
    assert coder.context_length == 32768
    assert coder.loaded is True
    assert coder.provider == "lmstudio"

    # `type: vlm` is authoritative, not the substring match on the name.
    assert "vision" in models["llava-v1.5-7b"].capabilities
    assert models["llava-v1.5-7b"].loaded is False

    # An embedding model must never be offered as a chat model.
    assert models["text-embedding-nomic-embed-text-v1.5"].capabilities == ["embedding"]


def test_lmstudio_falls_back_to_the_openai_route(monkeypatch: pytest.MonkeyPatch) -> None:
    """Anything else serving that port speaks `/v1` but not `/api/v0`."""
    monkeypatch.setattr(settings, "LMSTUDIO_BASE_URL", "http://lms:1234")
    registry = _registry_returning({"http://lms:1234/v1/models": {"data": [{"id": "some-model"}]}})

    models = registry.list_models(provider="lmstudio")

    assert [m.name for m in models] == ["some-model"]
    assert registry.calls == ["http://lms:1234/api/v0/models", "http://lms:1234/v1/models"]  # type: ignore[attr-defined]


def test_both_lmstudio_routes_failing_reports_the_native_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "LMSTUDIO_BASE_URL", "http://lms:1234")
    registry = _registry_returning({})

    assert registry.list_models(provider="lmstudio") == []
    error = registry.error_for("lmstudio")
    assert error is not None and "api/v0/models" in error


def test_provider_lists_do_not_evict_each_other(monkeypatch: pytest.MonkeyPatch) -> None:
    """A session may run its manager and worker on different backends."""
    monkeypatch.setattr(settings, "LMSTUDIO_BASE_URL", "http://lms:1234")
    monkeypatch.setattr(settings, "OLLAMA_BASE_URL", "http://ollama:11434")
    registry = _registry_returning(
        {
            "http://lms:1234/api/v0/models": LMSTUDIO_NATIVE_PAYLOAD,
            "http://ollama:11434/api/tags": {"models": [{"name": "deepseek-r1:1.5b", "size": 1_100_000_000}]},
        }
    )

    registry.list_models(provider="lmstudio")
    registry.list_models(provider="ollama")

    assert [m.name for m in registry.list_models(provider="ollama")] == ["deepseek-r1:1.5b"]
    assert len(registry.list_models(provider="lmstudio")) == 3


def test_errors_are_tracked_per_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "OLLAMA_BASE_URL", "http://ollama:11434")
    registry = _registry_returning(
        {"http://ollama:11434/api/tags": {"models": [{"name": "deepseek-r1:1.5b"}]}},
    )

    registry.list_models(provider="ollama")
    registry.list_models(provider="lmstudio")

    assert registry.error_for("ollama") is None
    assert registry.error_for("lmstudio") is not None


def test_available_providers_makes_no_network_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    """It renders on every page load; an offline host must not add a timeout."""
    registry = _registry_returning({})

    listed = registry.available_providers()

    assert registry.calls == []  # type: ignore[attr-defined]
    assert {entry["id"] for entry in listed} == set(PROVIDERS)
    assert sum(1 for entry in listed if entry["is_default"]) == 1


def test_suggestion_ignores_a_default_that_belongs_to_another_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """`deepseek-r1:1.5b` is an Ollama tag; sending it to LM Studio is a 404."""
    monkeypatch.setattr(settings, "LMSTUDIO_BASE_URL", "http://lms:1234")
    monkeypatch.setattr(settings, "MODEL_NAME", "deepseek-r1:1.5b")
    registry = _registry_returning({"http://lms:1234/api/v0/models": LMSTUDIO_NATIVE_PAYLOAD})

    suggested = registry.suggest(provider="lmstudio")

    assert suggested["manager"] != "deepseek-r1:1.5b"
    assert suggested["manager"] in {m.name for m in registry.list_models(provider="lmstudio")}
    assert suggested["worker"] == "qwen2.5-coder-7b-instruct"
    assert suggested["vision"] == "llava-v1.5-7b"


def test_ollama_discovery_still_reports_its_own_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "OLLAMA_BASE_URL", "http://ollama:11434")
    registry = _registry_returning(
        {
            "http://ollama:11434/api/tags": {
                "models": [
                    {
                        "name": "qwen2.5-coder:1.5b",
                        "size": 986_000_000,
                        "details": {"family": "qwen2", "parameter_size": "1.5B", "quantization_level": "Q4_K_M"},
                    }
                ]
            }
        }
    )

    (model,) = registry.list_models(provider="ollama")

    assert model.parameter_size == "1.5B"
    assert model.provider == "ollama"
    # Ollama does not report load state, so it must stay unknown rather than False.
    assert model.loaded is None


def test_classify_still_guesses_when_metadata_is_absent() -> None:
    assert "code" in classify("qwen2.5-coder-7b")
    assert classify("nomic-embed-text") == ["embedding"]


def test_a_failed_lookup_is_cached_briefly(monkeypatch: pytest.MonkeyPatch) -> None:
    """A refused TCP connect costs seconds on Windows, and one page load asks
    for both the list and a suggestion. Re-probing an offline provider each
    time made a switched-off backend visibly slow.
    """
    monkeypatch.setattr(settings, "LMSTUDIO_BASE_URL", "http://lms:1234")
    registry = _registry_returning({})

    assert registry.list_models(provider="lmstudio") == []
    probes_after_first = len(registry.calls)  # type: ignore[attr-defined]
    assert registry.list_models(provider="lmstudio") == []

    assert len(registry.calls) == probes_after_first  # type: ignore[attr-defined]


def test_refresh_bypasses_the_failure_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """ "I just started LM Studio, refresh" has to work without waiting out a TTL."""
    monkeypatch.setattr(settings, "LMSTUDIO_BASE_URL", "http://lms:1234")
    payloads: dict[str, Any] = {}
    registry = _registry_returning(payloads)

    assert registry.list_models(provider="lmstudio") == []

    payloads["http://lms:1234/api/v0/models"] = LMSTUDIO_NATIVE_PAYLOAD
    assert registry.list_models(provider="lmstudio") == []  # still cached
    assert len(registry.list_models(force=True, provider="lmstudio")) == 3


# --------------------------------------------------------------------------- #
# Ollama client construction
# --------------------------------------------------------------------------- #
def test_the_ollama_client_keeps_models_resident_and_bounds_its_requests(monkeypatch) -> None:
    """Two properties the Ollama path lacked while the OpenAI path had both.

    `keep_alive`: the manager and worker alternate every iteration of the loop,
    so an eviction between them costs a full reload from disk each time. Ollama's
    own default is five minutes, which one slow turn can exceed while it is still
    running.

    A request timeout: `ChatOllama` has no `timeout` field, so `client_kwargs` is
    the only way to bound a call. Without it a wedged daemon hangs the turn
    forever -- which is the other half of "it also did not complete".
    """
    captured: dict = {}

    class _FakeChatOllama:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    import langchain_ollama

    monkeypatch.setattr(langchain_ollama, "ChatOllama", _FakeChatOllama)

    provider = LLMProvider()
    spec = provider.resolve(LLMRole.MANAGER, model="qwen2.5:3b", provider="ollama")
    assert provider._build_client(spec) is not None

    assert captured["keep_alive"] == settings.LLM_KEEP_ALIVE
    assert captured["client_kwargs"] == {"timeout": settings.LLM_REQUEST_TIMEOUT}
    assert captured["num_ctx"] == settings.LLM_NUM_CTX
    assert captured["num_thread"] == settings.LLM_NUM_THREAD


def test_a_per_call_output_budget_reaches_the_client(monkeypatch) -> None:
    """`num_predict` is the whole point of the per-purpose budgets."""
    captured: dict = {}

    class _FakeChatOllama:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    import langchain_ollama

    monkeypatch.setattr(langchain_ollama, "ChatOllama", _FakeChatOllama)

    provider = LLMProvider()
    spec = provider.resolve(LLMRole.MANAGER, model="qwen2.5:3b", provider="ollama", max_tokens=512)
    provider._build_client(spec)
    assert captured["num_predict"] == 512
    assert captured["reasoning"] is False


#: The tail of the template `ollama show qwen3:4b` prints, and of qwen3:1.7b's.
_QWEN_4B = '{{- if and (ne .Role "assistant") $last }}<|im_start|>assistant\n<think>\n{{ end }}'
_QWEN_17B = (
    "<|im_start|>assistant\n{{ if and $.IsThinkSet (not $.Think) -}}\n<think>\n\n</think>\n\n{{ end -}}\n{{ end }}"
)


@pytest.mark.parametrize(("template", "reasoning", "budget"), [(_QWEN_4B, True, 2560), (_QWEN_17B, False, 512)])
def test_a_model_that_cannot_stop_thinking_keeps_it_out_of_the_answer(
    monkeypatch, template: str, reasoning: bool, budget: int
) -> None:
    """qwen3:4b ignored think=false and printed its chain of thought as the answer."""
    import io
    import json
    import urllib.request

    from src.core.llm.registry import model_registry

    captured: dict = {}

    class _FakeChatOllama:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    import langchain_ollama

    monkeypatch.setattr(langchain_ollama, "ChatOllama", _FakeChatOllama)
    monkeypatch.setattr(model_registry, "_forced_think", {})
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *_a, **_k: io.BytesIO(json.dumps({"template": template}).encode())
    )

    provider = LLMProvider()
    spec = provider.resolve(LLMRole.MANAGER, model="qwen3:4b", provider="ollama", max_tokens=512)
    provider._build_client(spec)

    assert captured["reasoning"] is reasoning
    assert captured["num_predict"] == budget


def test_openai_compatible_clients_retry_once(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    class _FakeChatOpenAI:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    import langchain_openai

    monkeypatch.setattr(langchain_openai, "ChatOpenAI", _FakeChatOpenAI)
    provider = LLMProvider()
    spec = provider.resolve(LLMRole.MANAGER, model="gemini-2.5-flash", provider="gemini", data_mode="hybrid")

    provider._build_client(spec)

    assert captured["max_retries"] == 1


def test_two_output_budgets_do_not_share_a_client() -> None:
    """The budget is part of the cache key, or the first one set would stick."""
    provider = LLMProvider()
    small = provider.resolve(LLMRole.MANAGER, model="m", provider="ollama", max_tokens=512)
    large = provider.resolve(LLMRole.MANAGER, model="m", provider="ollama", max_tokens=1536)
    assert small.cache_key() != large.cache_key()


# --------------------------------------------------------------------------- #
# What an unreachable provider tells the user
# --------------------------------------------------------------------------- #
def test_a_refused_connection_says_what_to_do_not_what_happened() -> None:
    """The OS message names the mechanism and nothing actionable.

    "[WinError 10061] No connection could be made because the target machine
    actively refused it" is true and useless. A refused connection to a local
    provider has exactly one meaning -- it is not running -- and the app knows
    which provider it asked.
    """
    import errno

    from src.core.llm.registry import unreachable_message

    refused = OSError()
    refused.errno = errno.ECONNREFUSED
    refused.winerror = 10061  # Windows does not raise ConnectionRefusedError here

    message = unreachable_message("lmstudio", "http://127.0.0.1:1234/api/v0/models", refused)

    assert "10061" not in message
    assert "Developer" in message, "it should say where the server switch actually is"
    assert "Serve on Local Network" in message, "the usual cause of an empty picker from Docker"


def test_a_refused_connection_is_recognised_on_posix_too() -> None:
    """Linux and macOS raise the errno subclass rather than a bare OSError."""
    from src.core.llm.registry import unreachable_message

    message = unreachable_message("ollama", "http://127.0.0.1:11434/api/tags", ConnectionRefusedError(61, "refused"))
    assert "ollama serve" in message


def test_a_timeout_is_not_reported_as_nothing_listening() -> None:
    """A slow provider and an absent one need different advice."""
    from src.core.llm.registry import unreachable_message

    message = unreachable_message("lmstudio", "http://host:1234/api", TimeoutError("timed out"))
    assert "Nothing is listening" not in message
    assert "starting up" in message


def test_an_unrecognised_failure_keeps_the_original_reason() -> None:
    """Guessing at a cause we have not identified would be worse than quoting it."""
    from src.core.llm.registry import unreachable_message

    message = unreachable_message("lmstudio", "http://host/api", "certificate verify failed")
    assert "certificate verify failed" in message


def test_global_model_pins_only_apply_to_their_configured_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """An Ollama pin in `.env` must not be sent verbatim to Gemini or OpenAI."""
    monkeypatch.setattr(settings, "API_PROVIDER", "ollama")
    monkeypatch.setattr(settings, "MODEL_NAME", "qwen3:8b")
    monkeypatch.setattr(settings, "FAST_MODEL_NAME", "qwen3:1.7b")
    monkeypatch.setattr(settings, "WORKER_PROVIDER", "gemini")
    monkeypatch.setattr(settings, "WORKER_MODEL_NAME", "gemini-2.5-flash")

    def fake_list_models(self, provider: str | None = None, *, refresh: bool = False):
        del refresh
        from src.core.llm.registry import ModelInfo

        resolved = settings.resolve_provider(provider)
        if resolved == "gemini":
            return [ModelInfo(name="gemini-2.5-flash"), ModelInfo(name="gemini-3-flash-preview")]
        return [ModelInfo(name="qwen3:8b"), ModelInfo(name="qwen3:1.7b")]

    monkeypatch.setattr(ModelRegistry, "list_models", fake_list_models)
    provider = LLMProvider()

    assert provider.default_model_for(LLMRole.MANAGER, "ollama") == "qwen3:8b"
    assert provider.default_model_for(LLMRole.MANAGER, "gemini") == "gemini-2.5-flash"
    assert provider.default_model_for(LLMRole.WORKER, "gemini") == "gemini-2.5-flash"
    assert provider.default_model_for(LLMRole.WORKER, "ollama") != "gemini-2.5-flash"


async def test_unpinned_overload_cools_down_and_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unpinned 503/504 puts the model on cooldown and retries the next suggested model."""
    from types import SimpleNamespace

    from src.core.llm.registry import ModelInfo
    from src.core.llm.router import TaskTier

    monkeypatch.setattr(settings, "API_PROVIDER", "gemini")
    monkeypatch.setattr(settings, "MODEL_NAME", "")
    monkeypatch.setattr(settings, "DATA_MODE", "cloud-ok")

    def fake_list_models(self, provider: str | None = None, *, refresh: bool = False):
        del provider, refresh
        return [ModelInfo(name="gemini-3-flash-preview"), ModelInfo(name="gemini-2.5-flash")]

    monkeypatch.setattr(ModelRegistry, "list_models", fake_list_models)
    monkeypatch.setattr(
        ModelRegistry,
        "suggest",
        lambda self, provider=None, *, exclude=frozenset(): {
            "manager": next((m for m in ("gemini-3-flash-preview", "gemini-2.5-flash") if m not in exclude), None),
            "worker": next((m for m in ("gemini-3-flash-preview", "gemini-2.5-flash") if m not in exclude), None),
            "vision": "gemini-2.5-flash",
        },
    )

    calls: list[str] = []

    class _FakeClient:
        def __init__(self, model: str):
            self.model = model

        async def ainvoke(self, prompt: str):
            del prompt
            calls.append(self.model)
            if self.model == "gemini-3-flash-preview":
                raise RuntimeError("Error code: 503 - {'error': {'status': 'UNAVAILABLE'}}")
            return SimpleNamespace(content="fallback ok", usage_metadata=None, response_metadata=None)

    provider = LLMProvider()
    monkeypatch.setattr(provider, "get_client", lambda spec: _FakeClient(spec.model))

    answer = await provider.acomplete("hi", role=LLMRole.MANAGER, provider="gemini", data_mode="cloud-ok")
    assert answer == "fallback ok"
    assert calls == ["gemini-3-flash-preview", "gemini-2.5-flash"]

    # Subsequent model_for_task avoids the cooled-down model.
    assert provider.model_for_task(LLMRole.MANAGER, TaskTier.LIGHTWEIGHT, provider="gemini") == "gemini-2.5-flash"

    # Explicit pins must not swap behind the user's back.
    with pytest.raises(LLMUnavailableError, match="gemini-2.5-flash"):
        await provider.acomplete(
            "hi", role=LLMRole.MANAGER, model="gemini-3-flash-preview", provider="gemini", data_mode="cloud-ok"
        )


async def test_failed_fallback_model_is_also_cooled_down(monkeypatch: pytest.MonkeyPatch) -> None:
    """If the fallback itself returns 503/504, both failing models enter cooldown."""
    from src.core.llm.registry import ModelInfo

    monkeypatch.setattr(settings, "API_PROVIDER", "gemini")
    monkeypatch.setattr(settings, "MODEL_NAME", "")
    monkeypatch.setattr(settings, "DATA_MODE", "cloud-ok")

    def fake_list_models(self, provider: str | None = None, *, refresh: bool = False):
        del provider, refresh
        return [
            ModelInfo(name="gemini-3-flash-preview"),
            ModelInfo(name="gemini-2.5-flash"),
            ModelInfo(name="gemini-3.1-flash-lite-preview"),
        ]

    monkeypatch.setattr(ModelRegistry, "list_models", fake_list_models)
    monkeypatch.setattr(
        ModelRegistry,
        "suggest",
        lambda self, provider=None, *, exclude=frozenset(): {
            "manager": next(
                (
                    m
                    for m in ("gemini-3-flash-preview", "gemini-2.5-flash", "gemini-3.1-flash-lite-preview")
                    if m not in exclude
                ),
                None,
            ),
            "worker": "gemini-2.5-flash",
            "vision": "gemini-2.5-flash",
        },
    )

    class _Always503:
        async def ainvoke(self, prompt: str):
            del prompt
            raise RuntimeError("Error code: 503 - UNAVAILABLE")

    provider = LLMProvider()
    monkeypatch.setattr(provider, "get_client", lambda spec: _Always503())

    with pytest.raises(LLMUnavailableError):
        await provider.acomplete("hi", role=LLMRole.MANAGER, provider="gemini", data_mode="cloud-ok")

    assert provider.default_model_for(LLMRole.MANAGER, "gemini") == "gemini-3.1-flash-lite-preview"


async def test_a_busy_local_server_does_not_load_a_second_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ollama answers 503 when its queue is full; switching models only costs memory."""
    monkeypatch.setattr(settings, "MODEL_NAME", "")
    calls: list[str] = []

    class _Busy:
        def __init__(self, model: str) -> None:
            self.model = model

        async def ainvoke(self, prompt: str):
            calls.append(self.model)
            raise RuntimeError("Error code: 503 - server busy")

    provider = LLMProvider()
    monkeypatch.setattr(provider, "default_model_for", lambda role, provider=None: "qwen3:4b")
    monkeypatch.setattr(provider, "get_client", lambda spec: _Busy(spec.model))

    with pytest.raises(LLMUnavailableError):
        await provider.acomplete("hi", role=LLMRole.MANAGER, provider="ollama", data_mode="local-only")

    assert calls == ["qwen3:4b"]
    assert provider._cooled_down("ollama") == frozenset()
