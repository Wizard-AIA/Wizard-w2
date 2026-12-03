"""The first question after a start froze the server for ten seconds or more.

Deciding which actions to offer loaded the skill registry on the event loop, which
embedded every passage of every skill, one request at a time. No session got a frame
until it finished. The end of each turn embedded on the loop as well.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from stubs import ScriptedLLM

from src.config import settings
from src.core.agent.events import EventCollector
from src.core.agent.orchestrator import orchestrator
from src.core.embeddings import EmbeddingService, embedding_service
from src.core.memory import working_memory
from src.core.rag.retriever import context_retriever
from src.core.session import Session
from src.core.skills.registry import skill_registry


def _install_skill(folder: Path) -> None:
    (folder / "totals").mkdir(parents=True)
    body = "Sum the column, then check the row count before reporting it. " * 120
    (folder / "totals" / "SKILL.md").write_text(
        f"---\nname: totals\ndescription: Totalling a column\n---\n{body}", encoding="utf-8"
    )


def _record_embeddings(monkeypatch) -> list[tuple[bool, int]]:
    calls: list[tuple[bool, int]] = []
    original = embedding_service.encode_many

    def encode_many(texts: list[str]):
        try:
            asyncio.get_running_loop()
            on_loop = True
        except RuntimeError:
            on_loop = False
        calls.append((on_loop, len(texts)))
        return original(texts)

    monkeypatch.setattr(embedding_service, "encode_many", encode_many)
    return calls


async def test_a_turn_never_embeds_on_the_event_loop(
    loaded_session: Session, monkeypatch, full_pipeline, tmp_path
) -> None:
    _install_skill(tmp_path)
    monkeypatch.setattr(settings, "SKILLS_BUILTIN_DIR", str(tmp_path))
    monkeypatch.setattr(skill_registry, "_cache", None)
    monkeypatch.setattr(
        "src.core.agent.orchestrator.llm_provider",
        ScriptedLLM(["1. Sum column A.", "```python\nprint(df['A'].sum())\n```", "The total of A is 15."]),
    )
    calls = _record_embeddings(monkeypatch)
    # Stored work from earlier turns is looked up by embedding the question.
    looked_up: set[str] = set()

    def lookup(name: str, empty):
        def run(*args, **kwargs):
            looked_up.add(name)
            embedding_service.encode(name)
            return empty

        return run

    monkeypatch.setattr(working_memory, "get_context_string", lookup("memory", ""))
    monkeypatch.setattr(context_retriever, "retrieve_trajectories", lookup("failures", None))
    monkeypatch.setattr(orchestrator.feedback, "get_similar_examples", lookup("examples", []))
    # A turn with no planner searches no skills first, so deciding the actions
    # is what loads them.
    monkeypatch.setattr(skill_registry, "search", lambda query, limit=None: [])

    await orchestrator.run(loaded_session, "calculate the total of column A", emitter=EventCollector(), mode="deep")

    assert "totals" in {skill.name for skill in skill_registry.list()}, "the skill was never loaded"
    assert looked_up == {"memory", "failures", "examples"}, looked_up
    assert calls and not [call for call in calls if call[0]], calls


def test_a_skill_is_embedded_in_one_request(monkeypatch, tmp_path) -> None:
    _install_skill(tmp_path)
    monkeypatch.setattr(settings, "SKILLS_BUILTIN_DIR", str(tmp_path))
    monkeypatch.setattr(skill_registry, "_cache", None)
    calls = _record_embeddings(monkeypatch)

    (skill,) = [entry for entry in skill_registry.list() if entry.name == "totals"]

    assert len(skill.chunks) > 1
    assert [size for _, size in calls] == [len(skill.chunks)]
    assert all(chunk.embedding is not None for chunk in skill.chunks)


def test_a_stored_vector_is_labelled_with_the_encoder_that_made_it(monkeypatch) -> None:
    """Another thread can switch the encoder between the vector and its label."""
    service = EmbeddingService(use_fallback=True)
    service._remote = SimpleNamespace(provider="stand-in", model="embedder")
    hashed = np.ones(4, dtype=np.float32)

    def encode_many(texts: list[str]):
        if service._remote is None:
            return [hashed for _ in texts]
        service._remote = None  # it failed on the other thread, just after answering
        return [np.zeros(8, dtype=np.float32) for _ in texts]

    monkeypatch.setattr(service, "encode_many", encode_many)
    saved: dict = {}
    monkeypatch.setattr("src.core.memory.embedding_service", service)
    monkeypatch.setattr("src.core.memory.db_mgr.save_memory", lambda **row: saved.update(row))

    working_memory.add_interaction("total of A", "plan", "code", "15")

    assert saved["encoder_id"] == "hash:384"
    assert saved["embedding"] is hashed
