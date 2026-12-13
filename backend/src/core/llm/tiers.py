"""How much model a turn justifies.

A module of its own so that turn routing (`core/agent/routing.py`), which decides
the tier, and the model router (`core/llm/router.py`), which keeps the historical
entry point, can each import the enum without importing one another.
"""

from __future__ import annotations

from enum import StrEnum


class TaskTier(StrEnum):
    LIGHTWEIGHT = "lightweight"
    STANDARD = "standard"
    REASONING_HEAVY = "reasoning_heavy"


__all__ = ["TaskTier"]
