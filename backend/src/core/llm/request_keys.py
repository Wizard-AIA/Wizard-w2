"""Per-request and per-session BYOK API-key scope for hosted Cloud Mode.

When running with ``WIZARD_HOSTED_MODE=true``, visitors either use a capped
free demo on preloaded sample data or supply their own provider keys (BYOK)
kept strictly in memory for their session. Keeping the active key set inside
a :class:`~contextvars.ContextVar` avoids mutating global ``settings`` or
writing tenant keys into ``credentials.json`` / ``.env``, while propagating
automatically into async subagent tasks and worker threads.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass(frozen=True)
class RequestKeyScope:
    """Active provider API keys for the current execution context."""

    keys: dict[str, str]
    allow_server_fallback: bool = True


_SCOPE: ContextVar[RequestKeyScope | None] = ContextVar("wizard_request_llm_keys", default=None)


def current_scope() -> RequestKeyScope | None:
    """Returns the active per-request key scope, or ``None`` outside a hosted scope."""
    return _SCOPE.get()


def lookup_key(provider: str) -> str | None:
    """Returns an explicit BYOK key for ``provider`` if active in this context."""
    scope = _SCOPE.get()
    if scope is None:
        return None
    value = (scope.keys.get(provider) or "").strip()
    return value or None


@contextmanager
def use_request_keys(keys: dict[str, str] | None, *, allow_server_fallback: bool = True):
    """Binds ``keys`` for the dynamic extent of this block (including spawned tasks)."""
    token = _SCOPE.set(RequestKeyScope(keys=dict(keys or {}), allow_server_fallback=allow_server_fallback))
    try:
        yield
    finally:
        _SCOPE.reset(token)


@contextmanager
def session_key_scope(session, *, allow_demo_fallback: bool = False):
    """Applies a session's in-memory BYOK keys for hosted requests, or no-ops locally."""
    from src.config import settings

    if not settings.HOSTED_MODE:
        yield
        return

    keys = dict(getattr(session, "byok_keys", {}) or {})
    if allow_demo_fallback:
        demo_provider = settings.HOSTED_DEMO_PROVIDER
        if not keys.get(demo_provider):
            descriptor_key = {
                "gemini": settings.GEMINI_API_KEY,
                "openai": settings.OPENAI_API_KEY,
                "anthropic": settings.ANTHROPIC_API_KEY,
                "custom_gateway": settings.GATEWAY_API_KEY,
            }.get(demo_provider, "")
            if descriptor_key.strip():
                keys[demo_provider] = descriptor_key.strip()

    with use_request_keys(keys, allow_server_fallback=False):
        yield
