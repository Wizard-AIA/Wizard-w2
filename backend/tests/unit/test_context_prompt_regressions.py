from __future__ import annotations

import pandas as pd

from src.core.prompts import create_prompt, generate_system_context


def test_worker_prompt_explains_loaded_table_joins_and_redacts_values() -> None:
    active = pd.DataFrame({"customer_id": [101, 102], "amount": [20, 30]})
    orders = pd.DataFrame({"customer_id": [102, 103], "region": ["north-secret", "south-secret"]})
    unrelated = pd.DataFrame({"account": ["a", "b"]})

    prompt = create_prompt(
        "Compare customer amounts by region",
        active,
        tables={"active": active, "orders": orders, "accounts": unrelated},
        active_table_key="active",
        redact=True,
    )

    assert "tables['active']" in prompt
    assert "tables['orders']" in prompt and "tables['accounts']" in prompt
    assert "Shared key-like columns with `tables['orders']`" in prompt
    assert "customer_id" in prompt
    assert "sample overlap" in prompt
    assert "join them when the question spans tables" in prompt
    assert "north-secret" not in prompt and "south-secret" not in prompt
    assert "101" not in prompt and "102" not in prompt


def test_worker_prompt_carries_small_date_and_multiple_comparison_guidance() -> None:
    prompt = create_prompt("Compare monthly retention", pd.DataFrame({"month": ["2026-01"]}))

    assert "state the date range actually used" in prompt
    assert "treat an incomplete final period as incomplete" in prompt
    assert "largest gap may be chance" in prompt


def test_system_context_keeps_table_hint_out_when_no_other_tables() -> None:
    frame = pd.DataFrame({"id": [1]})
    prompt = generate_system_context(frame, tables={"active": frame}, active_table_key="active")
    assert "<loaded_tables>" not in prompt


def test_the_code_prompt_names_tables_the_way_the_sandbox_does(session) -> None:
    """It said `tables['orders.csv']`; the key is `orders`, so joins raised KeyError."""
    frame = pd.DataFrame({"order_id": [1]})
    session.add_dataset("orders.csv", frame)

    prompt = create_prompt("join the tables", frame, session_id=session.id)

    assert "tables['orders']" in prompt
    assert "keyed by filename" not in prompt
    assert list(session.tables) == ["orders"]
