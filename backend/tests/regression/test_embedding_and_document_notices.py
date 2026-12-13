"""A failed embedding model and a document that leaves the machine were both silent.

Retrieval fell back to keyword matching without a word, and "Summaries only" read
as covering attached documents, which are sent to a cloud model in full.
"""

from __future__ import annotations

import numpy as np
import pytest
from fastapi.testclient import TestClient

from src.api.api import app
from src.api.routes.connections import _public_options
from src.config import settings
from src.core.agent.events import EventCollector, EventType
from src.core.agent.orchestrator import RunState, orchestrator
from src.core.embeddings import EmbeddingService, _failure_reason, _RemoteEncoder, embedding_service
from src.core.ingest.documents import DocumentChunk, _refresh_vectors


FAILED = "The embedding model 'chosen' on openai failed: the server answered HTTP 404."


def test_the_notice_names_the_model_the_reason_and_the_stand_in(monkeypatch) -> None:
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "ollama")
    monkeypatch.setattr(settings, "EMBEDDING_REMOTE_MODEL", "chosen")
    monkeypatch.setattr(_RemoteEncoder, "encode_many", lambda self, texts, timeout=None: None)
    service = EmbeddingService()
    monkeypatch.setattr(service, "_get_model", lambda: None)

    service.encode("a question")
    notice = service.failure_notice()

    assert notice and "'chosen' on ollama failed" in notice
    assert "keyword matching" in notice and "Settings page" in notice


def test_changing_the_choice_forgets_the_old_failure() -> None:
    service = EmbeddingService()
    service.last_failure = FAILED

    service.reset()

    assert service.failure_notice() is None


@pytest.mark.parametrize(
    ("error", "says"),
    [
        (type("ConnectError", (Exception,), {})("http://secret:pw@host"), "could not be reached"),
        (type("ReadTimeout", (Exception,), {})("http://secret:pw@host"), "did not answer in time"),
        (ValueError("http://secret:pw@host"), "the request failed (ValueError)"),
    ],
)
def test_the_reason_is_words_and_never_the_error_text(error: Exception, says: str) -> None:
    reason = _failure_reason(error)

    assert says in reason and "secret" not in reason


def _attach(client: TestClient) -> list[str]:
    response = client.post("/api/documents", files={"file": ("glossary.md", b"# Net\nNet is after refunds.\n")})
    assert response.status_code == 200, response.text
    return response.json()["warnings"]


@pytest.mark.parametrize(
    ("provider", "schema_only", "told"),
    [("openai", True, True), ("openai", False, False), ("ollama", True, False)],
)
def test_attaching_a_document_says_when_it_leaves_the_machine(monkeypatch, provider, schema_only, told) -> None:
    monkeypatch.setattr(settings, "API_PROVIDER", provider)
    monkeypatch.setattr(settings, "WORKER_PROVIDER", "")
    monkeypatch.setattr(settings, "DATA_MODE", "hybrid")
    monkeypatch.setattr(settings, "DATA_SCHEMA_ONLY", schema_only)
    monkeypatch.setattr(settings, "OLLAMA_BASE_URL", "http://127.0.0.1:1")

    warnings = _attach(TestClient(app))

    assert any("covers datasets, not documents" in warning for warning in warnings) is told, warnings


def test_attaching_a_document_says_the_embedder_failed(monkeypatch) -> None:
    monkeypatch.setattr(embedding_service, "last_failure", FAILED)

    warnings = _attach(TestClient(app))

    assert any(FAILED in warning for warning in warnings), warnings
    assert FAILED in TestClient(app).get("/api/config").json()["embeddings_error"]


async def test_a_turn_that_searches_documents_says_so_once(monkeypatch) -> None:
    monkeypatch.setattr(embedding_service, "last_failure", FAILED)
    state = RunState(instruction="what is net?")
    collector = EventCollector()

    await orchestrator._report_embedding_failure(state, collector)
    await orchestrator._report_embedding_failure(state, collector)

    assert len(collector.of_type(EventType.WARNING)) == 1
    assert len(state.warnings) == 1 and FAILED in state.warnings[0]


@pytest.mark.parametrize("embedding", [["not", "numbers"], 7, [[1.0], [2.0]]])
def test_a_reply_with_unusable_values_falls_back_instead_of_raising(monkeypatch, embedding: object) -> None:
    class Reply:
        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict:
            return {"data": [{"index": 0, "embedding": embedding}]}

    encoder = _RemoteEncoder("openai", "chosen")
    client = type("C", (), {"post": lambda *a, **k: Reply()})()
    monkeypatch.setattr(encoder, "_http", lambda: client)
    monkeypatch.setattr("src.core.embeddings._assert_host_allowed", lambda url: None)

    assert encoder.encode_many(["a"]) is None
    assert encoder.last_failure == "provider returned an unusable embedding payload"


@pytest.mark.parametrize(("error", "told"), [(OSError("no cached model"), True), (ImportError("not installed"), False)])
def test_an_installed_local_model_that_will_not_load_is_reported(monkeypatch, error: Exception, told: bool) -> None:
    def fail() -> None:
        raise error

    service = EmbeddingService()
    monkeypatch.setattr(service, "_load_sentence_transformer", fail)
    monkeypatch.setattr(service, "_get_remote", lambda **kwargs: None)

    service.encode("a question")

    assert (service.failure_notice() is not None) is told


def test_chunks_from_an_unrecorded_encoder_are_embedded_again_once(monkeypatch) -> None:
    calls: list[int] = []

    def encode_many(texts: list[str]) -> list[np.ndarray]:
        calls.append(len(texts))
        return [np.ones(3, dtype=np.float32) for _ in texts]

    monkeypatch.setattr(embedding_service, "ensure_resolved", lambda: None)
    monkeypatch.setattr(embedding_service, "encode_many", encode_many)
    monkeypatch.setattr(EmbeddingService, "is_semantic", property(lambda self: True))
    monkeypatch.setattr(EmbeddingService, "encoder_id", property(lambda self: "remote:openai:now"))
    old = DocumentChunk(document="d.md", index=0, text="net is after refunds", embedding=[0.0, 0.0, 1.0])

    _refresh_vectors([old])
    _refresh_vectors([old])

    assert calls == [1] and old.encoder_id == "remote:openai:now"


def test_a_listed_access_key_id_shows_only_its_end() -> None:
    assert _public_options({"access_key_id": "AKIAEXAMPLEKEY1234", "bucket": "b"}) == {
        "access_key_id": "...1234",
        "bucket": "b",
    }


def test_the_suite_never_reads_a_developers_env_file() -> None:
    assert type(settings).model_config["env_file"] is None


def test_printing_the_settings_never_prints_a_key(monkeypatch) -> None:
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GATEWAY_API_KEY", "LMSTUDIO_API_KEY"):
        monkeypatch.setattr(settings, name, "do-not-print")
    monkeypatch.setattr(settings, "API_KEY", "do-not-print")
    monkeypatch.setattr(settings, "REDIS_URL", "redis://:do-not-print@127.0.0.1:1")

    assert "do-not-print" not in repr(settings) and "do-not-print" not in str(settings)
