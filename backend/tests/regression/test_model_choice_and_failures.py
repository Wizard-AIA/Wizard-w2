"""The user picks the provider, model and endpoint, and hears about every failure.

Pinned here: a failed model call names the model and the reason and hands the choice
back; no handler swallows one; and a pick survives a restart.
"""

from __future__ import annotations

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from stubs import ScriptedLLM

from src.api.api import app
from src.core.agent.council import StatisticianAgent
from src.core.agent.events import EventCollector, EventType
from src.core.agent.flow import science_agent
from src.core.agent.orchestrator import RunState, orchestrator
from src.core.database import db_mgr
from src.core.llm.provider import LLMUnavailableError, clean_llm_error_message
from src.core.session import Session


FAILED = "The model 'chosen' on gemini failed: Request timed out. Try again, or pick another model on the Models page."
CODE = "```python\nprint(df['A'].sum())\n```"
SESSION_HEADER = "X-Session-ID"


@pytest.mark.parametrize(
    ("raw", "provider", "must_say"),
    [
        ("Request timed out.", "openai", "Request timed out"),
        ("Connection error.", "ollama", "Check that ollama is running"),
        (
            "Error code: 400 - {'error': {'message': 'model does not support tools', 'type': 'invalid'}}",
            "openai",
            "model does not support tools (HTTP 400)",
        ),
        ("Error code: 529 - {'type': 'error', 'error': {'message': 'Overloaded'}}", "anthropic", "Overloaded"),
        ("certificate verify failed: signed by unknown authority", "custom_gateway", "unknown authority"),
        ("Error code: 401 - {'error': {'message': 'bad key'}}", "openai", "invalid or missing API key"),
    ],
)
def test_every_failure_names_the_model_the_reason_and_the_next_step(raw: str, provider: str, must_say: str) -> None:
    message = clean_llm_error_message(raw, provider=provider, model="chosen")

    assert "'chosen'" in message and provider in message
    assert must_say in message
    assert "pick another model on the Models page" in message
    assert "{" not in message, "no raw dict in front of a user"


class FailsWhen(ScriptedLLM):
    """Scripted, except that any prompt containing ``marker`` fails like a dead model."""

    def __init__(self, marker: str, responses: list[str]):
        super().__init__(responses)
        self.marker = marker

    def _take(self, prompt: str) -> str:
        if self.marker in prompt:
            raise LLMUnavailableError(FAILED)
        return super()._take(prompt)


@pytest.mark.parametrize(
    ("marker", "skipped"),
    [
        ("Analytical Director", "The next step could not be decided"),
        ("Independent Quantitative Auditor", "The result was not independently verified."),
    ],
)
async def test_a_failure_in_the_middle_of_a_turn_is_reported(
    loaded_session: Session, monkeypatch, full_pipeline, marker: str, skipped: str
) -> None:
    stub = FailsWhen(marker, ["1. Sum column A.", CODE, CODE, "The total of A is 15."])
    monkeypatch.setattr("src.core.agent.orchestrator.llm_provider", stub)
    collector = EventCollector()

    await orchestrator.run(loaded_session, "calculate the total of column A", emitter=collector, mode="deep")

    warnings = [event.data["content"] for event in collector.of_type(EventType.WARNING)]
    assert any(skipped in warning and FAILED in warning for warning in warnings), warnings


async def test_a_failed_answer_summary_says_which_model_and_why(loaded_session: Session, monkeypatch) -> None:
    class NoSummary(ScriptedLLM):
        async def stream_to(self, prompt: str, on_delta=None, **kwargs: object) -> str:
            raise LLMUnavailableError(FAILED)

    monkeypatch.setattr("src.core.agent.orchestrator.llm_provider", NoSummary([CODE]))
    collector = EventCollector()

    result = await orchestrator.run(loaded_session, "calculate the total of column A", emitter=collector)

    assert "15" in result.answer, "the work already done is still shown"
    warnings = [event.data["content"] for event in collector.of_type(EventType.WARNING)]
    assert any(FAILED in warning for warning in warnings), warnings


async def test_a_failed_chart_description_is_reported(loaded_session: Session, monkeypatch) -> None:
    class Blind:
        async def describe_image(self, *args: object, **kwargs: object) -> str:
            raise LLMUnavailableError(FAILED)

    monkeypatch.setattr("src.core.agent.orchestrator.llm_provider", Blind())
    state = RunState(instruction="plot A", image="aGk=")
    collector = EventCollector()

    assert await orchestrator._describe_plot(state, loaded_session, collector) == ""

    assert state.warnings == [f"The chart was not described. {FAILED}"]


async def test_a_missing_statistical_caveat_is_reported(monkeypatch) -> None:
    async def dead(*args: object, **kwargs: object) -> str:
        raise LLMUnavailableError(FAILED)

    monkeypatch.setattr("src.core.agent.council.llm_provider.acomplete", dead)

    review = await StatisticianAgent().review("test the correlation", "df.corr()", "The result is significant.")

    assert any(FAILED in note for note in review["feedback"]), review


def test_skipped_ai_cleaning_says_why(session: Session, monkeypatch) -> None:
    def dead(*args: object, **kwargs: object) -> str:
        raise LLMUnavailableError(FAILED)

    monkeypatch.setattr("src.core.agent.flow.llm_provider.complete", dead)
    monkeypatch.setattr("src.core.agent.flow._needs_cleaning", lambda df: True)

    _, _, summary = science_agent.clean_dataset(pd.DataFrame({"A": ["1", " 2"]}), session, "d.csv")

    assert summary == f"Automatic cleaning was skipped. {FAILED}"


def test_skipped_ai_cleaning_reaches_the_upload_warnings(monkeypatch) -> None:
    monkeypatch.setattr(
        science_agent,
        "clean_dataset",
        lambda df, session, filename: (df, {}, f"Automatic cleaning was skipped. {FAILED}"),
    )

    response = TestClient(app).post(
        "/api/datasets", params={"clean": "true"}, files={"file": ("d.csv", b"A\n1\n", "text/csv")}
    )

    assert f"Automatic cleaning was skipped. {FAILED}" in response.json()["warnings"]


def test_a_model_pick_is_saved_when_it_is_made() -> None:
    client = TestClient(app)

    response = client.post("/api/models", json={"manager": "my-choice", "manager_provider": "ollama"})

    saved = db_mgr.get_session_record(response.json()["session_id"])
    assert saved is not None
    assert saved["models"]["manager"] == "my-choice"
    assert saved["models"]["manager_provider"] == "ollama"


def test_models_cannot_change_under_a_running_turn(monkeypatch) -> None:
    """A turn reads the provider on every call but fixed its model name at the start."""
    client = TestClient(app)
    first = client.post("/api/models", json={"manager": "running", "manager_provider": "ollama"})
    headers = {SESSION_HEADER: first.json()["session_id"]}
    monkeypatch.setattr("src.api.deps.session_busy", lambda session_id: True)

    refused = client.post("/api/models", json={"manager_provider": "lmstudio"}, headers=headers)

    assert refused.status_code == 409
    assert "still running" in refused.json()["detail"]
