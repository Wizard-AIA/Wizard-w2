"""Regression coverage for dead-letter replay HTTP behavior."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.api.routes import dlq


@pytest.mark.asyncio
async def test_replay_marks_entry_only_after_queue_accepts(monkeypatch) -> None:
    calls = []

    class Queue:
        def replay_dead_letter(self, job_id: str, entry: dict):
            calls.append(("submit", job_id))
            return SimpleNamespace(id="new-job")

    monkeypatch.setattr(dlq, "get_queue", lambda: Queue())
    monkeypatch.setattr(dlq.db_mgr, "get_dead_letter", lambda job_id: {"id": job_id})
    monkeypatch.setattr(dlq.db_mgr, "mark_dlq_replayed", lambda job_id: calls.append(("mark", job_id)))

    response = await dlq.replay_dead_letter("failed-job")

    assert calls == [("submit", "failed-job"), ("mark", "failed-job")]
    assert response == {"status": "replayed", "job_id": "failed-job", "replay_job_id": "new-job"}


@pytest.mark.asyncio
async def test_replay_does_not_mark_entry_when_handler_is_unavailable(monkeypatch) -> None:
    marked = False

    class Queue:
        def replay_dead_letter(self, job_id: str, entry: dict):
            raise LookupError("Original handler for dead-letter job is unavailable")

    def mark_replayed(job_id: str) -> None:
        nonlocal marked
        marked = True

    monkeypatch.setattr(dlq, "get_queue", lambda: Queue())
    monkeypatch.setattr(dlq.db_mgr, "get_dead_letter", lambda job_id: {"id": job_id})
    monkeypatch.setattr(dlq.db_mgr, "mark_dlq_replayed", mark_replayed)

    with pytest.raises(HTTPException) as error:
        await dlq.replay_dead_letter("failed-job")

    assert error.value.status_code == 409
    assert not marked


@pytest.mark.asyncio
async def test_deleting_an_entry_that_does_not_exist_is_not_reported_as_done() -> None:
    with pytest.raises(HTTPException) as error:
        await dlq.delete_dead_letter("no-such-job")

    assert error.value.status_code == 404


def test_an_entry_older_than_the_newest_page_can_still_be_found() -> None:
    for index in range(60):
        dlq.db_mgr.save_dead_letter(f"paged-{index}", "kind", None, "boom", None, 1)

    newest = {entry["id"] for entry in dlq.db_mgr.get_dead_letters(limit=50)}
    older = next(f"paged-{index}" for index in range(60) if f"paged-{index}" not in newest)

    assert dlq.db_mgr.get_dead_letter(older)["id"] == older
    for index in range(60):
        dlq.db_mgr.delete_dead_letter(f"paged-{index}")
