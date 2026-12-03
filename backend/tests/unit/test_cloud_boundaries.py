"""Places a value could reach a cloud model besides this turn's execution output,
and the two ways the filter was too eager for the person reading the answer.
"""

from __future__ import annotations

import pandas as pd
import pytest

from src.core.execution_output import (
    PlaceholderStream,
    mask_values,
    model_safe_execution_output,
    restore_placeholders,
)


def _orders(rows: int = 60) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "order_id": [f"ORD-{i:05d}" for i in range(rows)],
            "workshop_id": ["W01", "W02"] * (rows // 2),
            "amount": [100.25 + i for i in range(rows)],
        }
    )


def _workshops() -> pd.DataFrame:
    return pd.DataFrame(
        {"workshop_id": ["W01", "W02"], "workshop_name": ["Pine Wheel", "River Spoke"], "region": ["North", "South"]}
    )


def _cloud(session) -> None:
    session.data_mode = "hybrid"
    session.data_policy.schema_only = True
    session.models.manager_provider = "openai"
    session.models.worker_provider = "openai"


def test_a_summary_by_a_lookup_table_keeps_its_labels_and_figures() -> None:
    summary = "workshop_id workshop_name region  collected\nW01  Pine Wheel  North  55872.43\nW02  River Spoke  South  49110.2"

    assert model_safe_execution_output(summary, [_orders(), _workshops()]) == summary


@pytest.mark.parametrize(
    "lookup",
    [
        pd.DataFrame({"customer_id": ["C01", "C02"], "city": ["Pune", "Agra"]}),
        pd.DataFrame({"doctor_id": ["C01", "C02"], "city": ["Pune", "Agra"]}),
        pd.DataFrame({"desk_id": ["C01", "C02"], "name": ["Asha", "Ravi"]}),
    ],
    ids=["customers", "doctors", "named-people"],
)
def test_a_small_table_about_people_is_not_a_lookup(lookup: pd.DataFrame) -> None:
    key, other = lookup.columns
    facts = pd.DataFrame({key: ["C01", "C02"] * 30, "amount": range(60)})

    safe = model_safe_execution_output(f"C01  {lookup[other].iloc[0]}", [facts, lookup])

    assert "C01" not in safe


def test_a_table_referenced_only_a_few_times_is_not_a_lookup() -> None:
    orders = _orders(6)

    safe = model_safe_execution_output("W01  Pine Wheel  North", [orders, _workshops()])

    assert "Pine Wheel" not in safe


@pytest.mark.parametrize(
    "lookup",
    [
        pd.DataFrame({"workshop_id": ["C01", "C02"], "city": ["Pune", "Agra"]}),
        pd.DataFrame({"visit_id": ["C01", "C02"], "visit_name": ["Pune", "Agra"], "age": [41, 7]}),
        pd.DataFrame(
            {"visit_id": ["C01", "C02"], "visit_name": ["Pune", "Agra"], "born": pd.to_datetime(["1990-01-01"] * 2)}
        ),
        pd.DataFrame({"case_id": ["C01", "C02"], "case_name": ["Pune", "Agra"]}),
    ],
    ids=["names-nothing", "numbers", "dates", "individual-cases"],
)
def test_a_table_that_is_not_plain_reference_data_is_not_a_lookup(lookup: pd.DataFrame) -> None:
    key = lookup.columns[0]
    facts = pd.DataFrame({key: ["C01", "C02"] * 30, "amount": range(60)})

    safe = model_safe_execution_output(f"C01  {lookup.iloc[0, 1]}", [facts, lookup])

    assert "C01" not in safe


def test_a_bare_id_column_never_makes_a_lookup_table() -> None:
    lookup = pd.DataFrame({"id": ["C01", "C02"], "city": ["Pune", "Agra"]})
    facts = pd.DataFrame({"id": ["C01", "C02"] * 30, "amount": range(60)})

    assert "C01" not in model_safe_execution_output("C01  Pune", [facts, lookup])


def test_multiindex_columns_are_recognised_as_sensitive() -> None:
    notes = [f"confidential oncology note number {i} about treatment delays" for i in range(5)]
    frame = pd.DataFrame({"narrative": notes})
    frame.columns = pd.MultiIndex.from_tuples([("patient", "notes")])

    safe = model_safe_execution_output("\n".join(f"Case {note}" for note in notes), [frame])

    assert "oncology" not in safe


def test_a_masked_value_gets_a_number_and_comes_back() -> None:
    placeholders: dict[str, str] = {}

    first = model_safe_execution_output("The fake order is ORD-00007.", [_orders()], placeholders=placeholders)
    second = model_safe_execution_output(
        "Check ORD-00007 and ORD-00009 for a@b.co", [_orders()], placeholders=placeholders
    )

    assert first == "The fake order is <value_1>."
    assert "ORD-" not in second and "a@b.co" not in second
    assert second.count("<value_1>") == 1
    assert restore_placeholders(second, placeholders) == "Check ORD-00007 and ORD-00009 for a@b.co"
    assert restore_placeholders("<VALUE_1> and <value_99>", placeholders) == "ORD-00007 and <value_99>"


@pytest.mark.parametrize("size", [1, 2, 3, 7, 100])
def test_placeholders_split_across_a_stream_are_restored(size: int) -> None:
    text = "if a < b then <value_1> is fine, not <value_2>; 3 <"
    stream = PlaceholderStream({"ORD-00007": "<value_1>", "ORD-00009": "<value_2>"})

    shown = "".join(stream.feed(text[i : i + size]) for i in range(0, len(text), size)) + stream.flush()

    assert shown == "if a < b then ORD-00007 is fine, not ORD-00009; 3 <"


def test_code_keeps_every_line_and_loses_the_values() -> None:
    code = "row = df[df.order_id == 'ORD-00007']\nprint(row.amount.sum())"

    assert mask_values(code, [_orders()]) == "row = df[df.order_id == '<redacted>']\nprint(row.amount.sum())"


async def test_the_user_reads_the_value_the_cloud_model_never_saw(session, monkeypatch) -> None:
    from src.core.agent.events import EventCollector, EventType
    from src.core.agent.orchestrator import RunState, orchestrator

    _cloud(session)
    session.add_dataset("orders.csv", _orders())
    prompts: list[str] = []

    async def fake_stream_to(prompt, *, on_delta, **_kwargs):
        prompts.append(prompt)
        for piece in ("The fake order is <val", "ue_1>."):
            await on_delta(piece)

    monkeypatch.setattr("src.core.agent.orchestrator.llm_provider.stream_to", fake_stream_to)
    state = RunState(instruction="Which order is fake?")
    state.code = "print(df.order_id[df.order_id == 'ORD-00007'].iloc[0])"
    state.output = "Fake order: ORD-00007"
    collector = EventCollector()

    await orchestrator._answer(state, session, collector)

    assert "ORD-00007" not in prompts[0]
    assert "<value_1>" in prompts[0] and "<placeholders>" in prompts[0]
    assert state.answer == "The fake order is ORD-00007."
    streamed = "".join(e.data.get("content", "") for e in collector.events if e.type == EventType.CONTENT_DELTA)
    assert streamed == state.answer


async def test_revised_code_keeps_values_the_cloud_worker_never_saw(session, monkeypatch) -> None:
    from src.core.agent.orchestrator import RunState, orchestrator

    _cloud(session)
    session.add_dataset("orders.csv", _orders())
    prompts: list[str] = []

    async def fake_acomplete(prompt, **_kwargs):
        prompts.append(prompt)
        return "```python\nprint(df[df.order_id == '<value_1>'])\n```"

    monkeypatch.setattr("src.core.agent.orchestrator.llm_provider.acomplete", fake_acomplete)
    state = RunState(instruction="Fix it")
    state.failed_code = "print(df[df.order_id == 'ORD-00007'].amont)"
    state.error = "AttributeError: 'DataFrame' object has no attribute 'amont'"
    budget = await orchestrator._budget_for(session, "auto")

    await orchestrator._generate(state, session, None, None, "fix the sum", budget)

    assert "ORD-00007" not in prompts[0] and "<value_1>" in prompts[0]
    assert state.code == "print(df[df.order_id == 'ORD-00007'])"


@pytest.mark.parametrize("tightened_after", [False, True], ids=["policy-already-on", "policy-turned-on-later"])
def test_a_reply_stays_filtered_after_its_dataset_is_removed(session, tightened_after: bool) -> None:
    _cloud(session)
    session.data_policy.schema_only = not tightened_after
    session.add_dataset("orders.csv", _orders())
    session.append_message("assistant", "The fake order is ORD-00007, total 1250.5")
    session.data_policy.schema_only = True
    session.remove_dataset("orders.csv")

    history = session.history_prompt(redact_sensitive=True)

    assert "ORD-00007" not in history
    assert "total 1250.5" in history
    assert "ORD-00007" in session.history()[-1]["content"]


@pytest.mark.parametrize(
    ("result", "kept"),
    [
        ({"rows": [{"order_id": "ORD-00007"}], "summary": "SQL returned 1 row(s)", "source": "local:duckdb"}, "1 row"),
        ({"rows": [{"secret": "zebra"}], "summary": "SQL returned 1 row(s)", "source": "connection:crm"}, "1 row"),
        ({"output": "ORD-00007 paid late", "image": None}, "paid late"),
        ({"upstream": [{"note": "ORD-00007"}]}, "withheld"),
    ],
    ids=["sql", "connection", "code", "other"],
)
def test_workflow_evidence_for_a_cloud_subagent_carries_no_rows(session, result, kept) -> None:
    from src.core.workflows.engine import _evidence

    _cloud(session)
    session.add_dataset("orders.csv", _orders())

    evidence = _evidence(session, result)

    assert kept in evidence
    assert "ORD-00007" not in evidence and "zebra" not in evidence


def test_workflow_evidence_is_whole_when_every_model_is_local(session) -> None:
    from src.core.workflows.engine import _evidence

    session.data_mode = "local-only"
    session.models.manager_provider = "ollama"
    session.models.worker_provider = "ollama"
    session.add_dataset("orders.csv", _orders())

    assert "ORD-00007" in _evidence(session, {"output": "ORD-00007 paid late"})


@pytest.mark.parametrize("size", [1, 3, 200])
def test_a_token_the_model_made_up_never_reaches_the_user(size: int) -> None:
    """A live answer read "<value_7>%" for figures its code never printed."""
    stream = PlaceholderStream({"ACC-00001": "<value_1>"})
    text = "Top account <value_1>, Q2 rate <value_7>%, Q3 <VALUE_8>."

    shown = "".join(stream.feed(text[i : i + size]) for i in range(0, len(text), size)) + stream.flush()

    assert shown == "Top account ACC-00001, Q2 rate n/a%, Q3 n/a."
    assert stream.unknown == {"<value_7>", "<value_8>"}


def test_text_is_untouched_when_nothing_was_masked() -> None:
    stream = PlaceholderStream({})

    assert stream.feed("<value_3>") + stream.flush() == "<value_3>"
