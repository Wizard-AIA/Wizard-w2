from __future__ import annotations

import pandas as pd

from src.core.prompts import create_prompt


def test_code_prompt_qualifies_optional_libraries_and_mixed_dates(monkeypatch) -> None:
    """Optional-package advice must follow runtime capabilities, with usable date guidance."""
    monkeypatch.setattr(
        "src.core.tools.runtime.capabilities",
        lambda session_id=None: frozenset({"pandas", "numpy", "scipy"}),
    )

    prompt = create_prompt("Analyze date values", pd.DataFrame({"date": ["2025-01-02"]}))

    assert "API Contracts (only for libraries listed above)" in prompt
    assert "use duckdb only when listed above" in prompt
    assert "Do not import a library that is not listed above" in prompt
    assert "pd.to_datetime(series, format='mixed', errors='coerce', utc=True).dt.tz_localize(None)" in prompt
