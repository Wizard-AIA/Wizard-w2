"""Under schema-only, a cloud model gets summaries and error types, never rows."""

from __future__ import annotations

import time

import numpy as np
import pandas as pd
import pytest

from src.core.execution_output import (
    _BAD_CALL,
    _EXCEPTION,
    _NUMBER,
    _ROW_SERIES,
    WITHHELD,
    model_safe_execution_output,
)


def _frame(rows: int = 40) -> pd.DataFrame:
    rng = np.random.default_rng(7)
    return pd.DataFrame(
        {
            "customer_id": np.arange(100001, 100001 + rows),
            "customer_name": [f"Person{i} Example" for i in range(rows)],
            "email": [f"person{i}@example.test" for i in range(rows)],
            "notes": [f"promised to pay after visit number {i} to the branch" for i in range(rows)],
            "region": rng.choice(["East", "West"], rows),
            "segment": rng.choice(["Enterprise", "Consumer"], rows),
            "revenue": np.round(rng.uniform(1000, 9000, rows), 2),
            "ordered_at": pd.date_range("2026-01-01", periods=rows, freq="D"),
        }
    )


@pytest.fixture
def frame() -> pd.DataFrame:
    return _frame()


def _secrets(frame: pd.DataFrame) -> list[str]:
    first = frame.head(8)
    return [
        *first["customer_id"].astype(str),
        *first["customer_name"],
        *first["email"],
        *first["notes"],
        *(f"{value:.2f}".rstrip("0").rstrip(".") for value in first["revenue"]),
    ]


@pytest.mark.parametrize(
    "render",
    [
        lambda f: str(f.head()),
        lambda f: f.head().to_string(index=False),
        lambda f: f.head().to_markdown(index=False),
        lambda f: f.head().to_csv(index=False),
        lambda f: str(f.head().to_dict("records")),
        lambda f: "Rows: " + str(f[["region", "revenue"]].head().to_dict("records")),
        lambda f: str(f.head().values.tolist()),
        lambda f: str(f[["region", "revenue"]].head(8)),
        lambda f: str(f["revenue"].head(8)),
        lambda f: "Amounts: " + str(f["revenue"].head(8).tolist()),
        lambda f: str(f.iloc[0]),
        lambda f: str(f.iloc[0].to_dict()),
        lambda f: str(f.set_index("customer_name")["revenue"].head()),
        lambda f: "\n".join(f"{r.customer_name} spent {r.revenue}" for r in f.head().itertuples()),
        lambda f: "\n".join(f"{r.ordered_at:%Y-%m-%d} {r.revenue}" for r in f.head().itertuples()),
        lambda f: f"Top note: {f['notes'].iloc[0]}",
        lambda f: f"busiest: {f['customer_name'].iloc[0].lower()}, also {f['customer_name'].iloc[1].upper()}",
        lambda f: f"{f['customer_name'].iloc[0].split()[0]}\n{f['customer_name'].iloc[0].split()[1]} paid the most",
    ],
)
def test_row_level_output_does_not_reach_the_model(render, frame: pd.DataFrame) -> None:
    safe = model_safe_execution_output(render(frame), [frame])

    leaked = [secret for secret in _secrets(frame) if secret.lower() in safe.lower()]
    assert not leaked, safe


@pytest.mark.parametrize(
    "render",
    [
        lambda f: str(f.groupby("region")["revenue"].sum()),
        lambda f: str(f.groupby("region", as_index=False)["revenue"].mean()),
        lambda f: f.groupby(["region", "segment"])["revenue"].agg(["count", "sum"]).to_string(),
        lambda f: str(f["revenue"].describe()),
        lambda f: str(f["segment"].value_counts()),
        lambda f: f"Rows: {len(f)}\nTotal revenue: {f['revenue'].sum():.2f}",
        lambda f: f"Highest single order: {f['revenue'].max()}",
        lambda f: "Completion rate East 53.8%, West 46.2%; p-value 0.0412",
    ],
)
def test_computed_summaries_reach_the_model_unchanged(render, frame: pd.DataFrame) -> None:
    output = render(frame)

    assert model_safe_execution_output(output, [frame]) == output


def test_group_labels_survive_numeric_attribute_columns(frame: pd.DataFrame) -> None:
    """A column like `customer_age` is a measure: its values must not erase counts and rates."""
    frame["customer_age"] = np.arange(20, 20 + len(frame))
    frame["account_balance"] = np.arange(len(frame))
    output = "Group  orders  rate\nEast  23  0.57\nWest  31  0.43"

    assert model_safe_execution_output(output, [frame]) == output


@pytest.mark.parametrize(
    ("message", "expected", "absent"),
    [
        ("KeyError: 'person3@example.test'", "KeyError", "person3"),
        ("KeyError: 'revenu'", "missing key 'revenu'", "Traceback"),
        ("ValueError: could not convert string to float: 'Person3 Example'", "ValueError", "Person3"),
        ("NameError: name 'totals' is not defined", "name 'totals' is not defined", "Traceback"),
        ("pandas.errors.MergeError: No common columns near Person4 Example", "MergeError", "Person4"),
    ],
)
def test_an_error_keeps_its_type_and_code_facts(message: str, expected: str, absent: str, frame) -> None:
    trace = f'Traceback (most recent call last):\n  File "<string>", line 4, in <module>\n{message}'

    safe = model_safe_execution_output(trace, [frame], error=True)

    assert expected in safe
    assert "line 4" in safe
    assert absent not in safe


def test_an_error_names_the_models_own_line_and_a_fixed_hint(frame: pd.DataFrame) -> None:
    """A live run retried blind: the line given was inside pandas, with no cause."""
    trace = (
        "Traceback (most recent call last):\n"
        '  File "<string>", line 12, in <module>\n'
        '  File "/lib/pandas/core/tools/datetimes.py", line 318, in to_datetime\n'
        'ValueError: time data "Person3 Example" doesn\'t match format "%Y-%m-%d"'
    )

    safe = model_safe_execution_output(trace, [frame], error=True)

    assert "line 12 of the code" in safe and "318" not in safe
    assert "format='mixed'" in safe
    assert "Person3" not in safe


@pytest.mark.parametrize(
    "message",
    [
        "CodeGuard refused this generated code: Import of restricted module 'os' is not permitted.. Use `tables`.",
        "Error executing code:\nSyntax Error: invalid syntax on line 3",
        "Error executing code:\nExecution exceeded the 60s time limit.",
        "The model did not return any code.",
    ],
)
def test_errors_wizard_words_itself_reach_the_model(message: str, frame: pd.DataFrame) -> None:
    assert model_safe_execution_output(message, [frame], error=True) == message


def test_a_value_quoted_by_the_guard_is_still_masked(frame: pd.DataFrame) -> None:
    message = "CodeGuard refused this generated code: path '/tmp/person3@example.test' is outside the workspace."

    assert "person3@example.test" not in model_safe_execution_output(message, [frame], error=True)


def test_nothing_is_withheld_without_data(frame: pd.DataFrame) -> None:
    assert model_safe_execution_output("12 rows", []) == "12 rows"
    assert model_safe_execution_output(None, [frame]) == ""
    assert model_safe_execution_output(str(frame.iloc[0]), [frame]) == WITHHELD


def test_large_data_is_filtered_in_reasonable_time() -> None:
    """One pattern per distinct identifier took minutes on a real table."""
    rows = 500_000
    frame = pd.DataFrame(
        {
            "order_id": [f"ORD-{i:07d}" for i in range(rows)],
            "region": ["East", "West"] * (rows // 2),
            "revenue": np.arange(rows, dtype=float) + 0.25,
        }
    )
    output = str(frame.head(20)) + "\nTotal: 125000.5"

    started = time.perf_counter()
    safe = model_safe_execution_output(output, [frame])

    assert time.perf_counter() - started < 5
    assert "ORD-0000003" not in safe
    assert "Total: 125000.5" in safe


async def test_the_answer_model_gets_filtered_output_and_the_ui_keeps_it(session, monkeypatch, frame) -> None:
    from src.core.agent.orchestrator import RunState, orchestrator

    session.data_mode = "hybrid"
    session.data_policy.schema_only = True
    session.models.manager_provider = "openai"
    session.add_dataset("private.csv", frame)
    captured: list[str] = []

    async def fake_stream_to(prompt, *, on_delta, **_kwargs):
        captured.append(prompt)
        await on_delta("There are forty records.")

    monkeypatch.setattr("src.core.agent.orchestrator.llm_provider.stream_to", fake_stream_to)
    state = RunState(instruction="Summarize these records")
    state.output = frame.head().to_string(index=False)

    await orchestrator._answer(state, session, None)

    assert captured
    assert not [secret for secret in _secrets(frame) if secret in captured[0]]
    assert state.output == frame.head().to_string(index=False)


def test_assistant_history_is_filtered_before_it_is_reused(session, frame) -> None:
    session.add_dataset("private.csv", frame)
    session.append_message(
        "assistant",
        "Person1 Example asked twice; total revenue 125000.5\n\n"
        "Reply to person9@example.test.\n\nLast error: `KeyError: 'West-Branch-7'`",
    )

    history = session.history_prompt(redact_sensitive=True)

    for secret in ("Person1 Example", "person9@example.test", "West-Branch-7"):
        assert secret not in history
    assert "total revenue 125000.5" in history


def test_filtering_follows_the_destination_role_and_policy(session, frame) -> None:
    from src.core.agent.orchestrator import orchestrator

    session.add_dataset("private.csv", frame)
    session.data_mode = "hybrid"
    session.data_policy.schema_only = True
    session.models.manager_provider = "openai"
    session.models.worker_provider = "ollama"
    output = "Person2 Example: 10"

    assert orchestrator._output_for_model(session, "manager", output) != output
    assert orchestrator._output_for_model(session, "worker", output) == output

    session.data_policy.schema_only = False
    assert orchestrator._output_for_model(session, "manager", output) == output


async def test_the_council_reviews_filtered_output_under_schema_only(monkeypatch, frame) -> None:
    from src.core.agent.council import ReviewGuard, StatisticianAgent

    received: list[str] = []

    class RecordingLLM:
        async def acomplete(self, prompt: str, **_kwargs):
            received.append(prompt)
            return "Check the sample size."

    monkeypatch.setattr("src.core.agent.council.llm_provider", RecordingLLM())
    summary = model_safe_execution_output("The groups differ significantly; mean revenue: 20.0", [frame])

    await StatisticianAgent().review(
        "run a t-test", "stats.ttest_ind(a, b)", summary, guard=ReviewGuard(data_mode="hybrid")
    )

    assert received and "mean revenue: 20.0" in received[0]


@pytest.mark.parametrize(
    "detail",
    [
        "NDFrame.describe() got an unexpected keyword argument 'numeric_only'",
        "to_html() got multiple values for argument 'index'",
        "to_html() takes 1 positional argument but 2 were given",
        "merge() missing 1 required positional argument: 'right'",
    ],
)
def test_a_wrong_call_is_named_so_the_model_can_correct_it(detail: str, frame: pd.DataFrame) -> None:
    """A live run retried three times on "TypeError: message withheld (line 113)"."""
    trace = f'Traceback (most recent call last):\n  File "<string>", line 4, in <module>\nTypeError: {detail}'

    assert detail in model_safe_execution_output(trace, [frame], error=True)


def test_a_parameter_spelled_from_a_cell_stays_withheld() -> None:
    frame = pd.DataFrame({"secret_name": ["zebulon"] * 40})
    trace = "TypeError: dict() got an unexpected keyword argument 'zebulon'"

    assert "zebulon" not in model_safe_execution_output(trace, [frame], error=True)


def test_a_nan_replacement_gets_a_hint(frame: pd.DataFrame) -> None:
    """A live run failed twice on this: all the model was told was "TypeError (line 24)"."""
    trace = (
        'Traceback (most recent call last):\n  File "<string>", line 24, in <module>\n'
        "TypeError: repl must be a string or callable"
    )

    safe = model_safe_execution_output(trace, [frame], error=True)

    assert "line 24 of the code" in safe and "str.replace needs a string replacement" in safe


def test_placeholder_stream_scrubs_unknown_tokens_across_chunks() -> None:
    from src.core.execution_output import PlaceholderStream

    stream = PlaceholderStream({"Alpha Corp": "<value_1>"})
    rendered = stream.feed("Leader <value_1> earned <val") + stream.feed("ue_99> today.") + stream.flush()

    assert rendered == "Leader Alpha Corp earned n/a today."
    assert stream.unknown == {"<value_99>"}


# Execution output is capped at 20 000 characters before it is scanned, but a regex that
# is quadratic inside that cap still stalls a turn for seconds (a program that prints
# blank lines and then raises took 4.8 s). Each pattern below once did that, or was
# reported as able to.
_ADVERSARIAL = {
    "_EXCEPTION": ["\n" * 20_000, "  \n" * 6_666, "\r\n" * 10_000, " " * 20_000, "a." * 10_000],
    "_ROW_SERIES": ["Name:" + " " * 20_000, "Name:" * 4_000, "Name:" + "\n \n" * 6_666],
    "_NUMBER": ["9" * 20_000 + "a", "1,234," * 3_300 + "x", "9 " * 10_000 + "a", "-9" * 10_000],
    "_BAD_CALL": ["f() missing 1 required positional argument: " + "a " * 10_000 + "!", "a." * 10_000],
}


@pytest.mark.parametrize(
    ("name", "text"),
    [(n, t) for n, texts in _ADVERSARIAL.items() for t in texts],
    # Short ids: pytest keeps the id in an environment variable, and Windows refuses one over 32 767 characters.
    ids=[f"{n}-{i}" for n, texts in _ADVERSARIAL.items() for i, _ in enumerate(texts)],
)
def test_no_output_pattern_is_slow_on_hostile_text(name: str, text: str) -> None:
    scan = {
        "_EXCEPTION": _EXCEPTION.findall,
        "_NUMBER": _NUMBER.findall,
        "_ROW_SERIES": _ROW_SERIES.search,
        "_BAD_CALL": _BAD_CALL.match,
    }
    # Best of three: a shared CI runner can stall one run, and a real quadratic stays slow in all three.
    runs = []
    for _ in range(3):
        started = time.perf_counter()
        scan[name](text)
        runs.append(time.perf_counter() - started)
    assert min(runs) < 0.4, f"{name} took {min(runs):.2f}s on {len(text)} characters"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Name: Alice, dtype: object", True),
        ("Name: , dtype: object", True),
        ("Name:\n  Alice, Length: 3, dtype: object", True),
        ("Name: Alice dtype: object", False),
        ("Name:", False),
        ("Name: " + "a" * 500 + ", dtype: object", True),
    ],
)
def test_row_series_still_recognises_a_pandas_series_footer(text: str, expected: bool) -> None:
    assert bool(_ROW_SERIES.search(text)) is expected


def test_exception_pattern_still_finds_an_error_after_blank_lines_and_a_carriage_return() -> None:
    assert _EXCEPTION.findall("\n\n\r  ValueError: bad value\n") == [("ValueError", "bad value")]
    assert _EXCEPTION.findall("x\n    pandas.errors.ParserError: Expected 2 fields") == [
        ("ParserError", "Expected 2 fields")
    ]


def test_number_pattern_keeps_its_thousands_and_decimal_rules() -> None:
    assert _NUMBER.findall("1,234,567 and 12.50 and -3") == ["1,234,567", "12.50", "-3"]
    assert _NUMBER.findall("1,234,5678 then 42.") == ["1,234", "5678"]  # the pre-rewrite result, kept
    assert _NUMBER.findall("v1.2 abc123 7x") == []
