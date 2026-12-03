"""The planner was told about the active table only, so it planned against the wrong one."""

from __future__ import annotations

import pandas as pd

from src.core.agent.events import EventCollector
from src.core.agent.orchestrator import orchestrator
from src.core.session import Session


async def test_the_planner_is_told_every_loaded_table(session: Session, stub_llm) -> None:
    session.add_dataset("orders.csv", pd.DataFrame({"customer_id": [1], "amount": [20]}))
    session.add_dataset("attribution.csv", pd.DataFrame({"campaign": ["spring"], "clicks": [3]}))
    stub = stub_llm(["1. Total the order amount", "```python\nprint(20)\n```", "ACTION: answer", "The total is 20."])

    await orchestrator.run(
        session=session,
        instruction="Identify drivers of order amount and validate whether they are statistically significant",
        mode="auto",
        emitter=EventCollector(),
    )

    planner = stub.prompts[0]
    assert "<loaded_tables>" in planner
    assert "`tables['orders']`" in planner
    assert "`tables['attribution']` (also available as `df`)" in planner
