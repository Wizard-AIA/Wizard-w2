"""Defects an audit found on the answer path.

A cloud planner was sent earlier code unmasked; the answer cache ignored which
endpoint produced an answer; a failed web search looked like an empty one; and
checking a table re-read the whole dataset row by row.
"""

from __future__ import annotations

import pandas as pd
import pytest


def test_planning_prompt_masks_previous_code_for_cloud_manager(loaded_session, monkeypatch) -> None:
    from types import SimpleNamespace

    from src.config import settings
    from src.core.agent.orchestrator import AnalysisOrchestrator, RunState
    from src.core.agent.routing import Complexity, Intent, PlanPolicy, Route, Workflow

    loaded_session.data_mode = "hybrid"
    loaded_session.data_policy.schema_only = True
    loaded_session.models.manager_provider = "openai"
    loaded_session.df["region"] = ["private-region"] * len(loaded_session.df)
    monkeypatch.setattr(
        settings.__class__,
        "provider_openai_base_url",
        lambda _self, provider=None: "https://cloud.example/v1",
    )
    monkeypatch.setattr(AnalysisOrchestrator, "_redact_for", staticmethod(lambda _session, _role: True))
    monkeypatch.setattr(AnalysisOrchestrator, "_code_for_model", staticmethod(lambda *_args, **_kwargs: "MASKED_CODE"))

    captured: dict[str, str | None] = {}

    def planning_prompt(*_args, previous_code=None, **_kwargs):
        captured["previous_code"] = previous_code
        return "planning prompt"

    async def no_skills(*_args, **_kwargs):
        return ""

    async def no_plan(*_args, **_kwargs):
        return "Plan"

    monkeypatch.setattr("src.core.agent.orchestrator.create_planning_prompt", planning_prompt)
    monkeypatch.setattr(AnalysisOrchestrator, "_consult_skills", no_skills)
    monkeypatch.setattr(AnalysisOrchestrator, "_stream_plan", no_plan)
    monkeypatch.setattr(AnalysisOrchestrator, "_reference_documents", lambda *_args, **_kwargs: "")
    monkeypatch.setattr("src.core.semantic_cache.semantic_cache.lookup_entry", lambda *_args, **_kwargs: None)

    state = RunState(
        instruction="make the chart title larger",
        route=Route(Intent.VISUALIZATION, Workflow.AGENTIC, Complexity.MODERATE, plan=PlanPolicy.SELF),
    )
    previous_code = "plt.title('private-region')"
    budget = SimpleNamespace(tier="balanced", max_columns=12, doc_chunks=0)

    import asyncio

    asyncio.run(AnalysisOrchestrator()._orient(state, loaded_session, None, previous_code, budget))

    assert captured["previous_code"] == "MASKED_CODE"


def test_cache_scope_changes_when_configured_endpoint_changes(loaded_session, monkeypatch) -> None:
    from src.config import settings
    from src.core.agent.orchestrator import AnalysisOrchestrator

    loaded_session.models.manager_provider = "openai"
    endpoints = {"openai": "https://first.example/v1"}
    monkeypatch.setattr(
        settings.__class__,
        "provider_root_url",
        lambda _self, provider=None: endpoints.get(provider or "", ""),
    )

    first = AnalysisOrchestrator._cache_scope(loaded_session)
    endpoints["openai"] = "https://second.example/v1"
    second = AnalysisOrchestrator._cache_scope(loaded_session)

    assert second != first


def test_search_failure_is_propagated_and_shown_as_warning(loaded_session, monkeypatch) -> None:
    import asyncio

    from src.core.agent.events import EventCollector, EventType
    from src.core.agent.orchestrator import AnalysisOrchestrator, RunState
    from src.core.tools.search import WebSearchTool

    def failed_search(_self, _query, _num_results=5):
        raise RuntimeError("offline")

    async def permitted(*_args, **_kwargs):
        return True

    async def replan(*_args, **_kwargs):
        return "Plan without search results"

    monkeypatch.setattr(WebSearchTool, "_duckduckgo_search", failed_search)
    orchestrator = AnalysisOrchestrator()
    monkeypatch.setattr(orchestrator, "_permit", permitted)
    monkeypatch.setattr(orchestrator, "_stream_plan", replan)
    state = RunState(instruction="find current information")
    events = EventCollector()

    asyncio.run(orchestrator._run_search(state, loaded_session, "topic", events))

    warning = next(event for event in events.events if event.type is EventType.WARNING)
    assert "offline" in warning.data["content"]
    assert any("offline" in item for item in state.warnings)
    assert state.plan == "Plan without search results"


def test_table_grounding_preserves_numeric_rounding_matches() -> None:
    from src.core.agent.grounding import check_table_grounding

    frame = pd.DataFrame({"value": [1000.4, 2001.0, 3000.0]})
    answer = "| value |\n| --- |\n| 1000 |\n| 2,000 |\n| 9,999 |"

    result = check_table_grounding(answer, [frame])

    assert result["tables_found"] == 1
    assert result["unmatched_cells"] == ["9,999"]
    assert result["grounding_ratio"] == pytest.approx(3 / 4)


def test_the_numeric_window_never_rejects_what_the_full_scan_accepted() -> None:
    from src.core.agent.grounding import _matches, _matches_any

    numbers = sorted([-1000.0, -2.5, -0.004, 0.0, 0.004, 0.125, 1.5, 2.5, 99.5, 1000.4, 1005.0, 1e9, float("inf")])
    for stated in ["-1000", "-3", "-2", "0", "0.00", "0.1", "0.13", "2", "100", "1,000", "1000.0", "1,000,000,000"]:
        value = float(stated.replace(",", ""))
        assert _matches_any(stated, value, numbers) == any(_matches(stated, n) for n in numbers), stated
