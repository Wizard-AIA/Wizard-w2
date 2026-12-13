"""Applies a session's in-memory BYOK keys to a request, for hosted Cloud Mode.

Kept apart from `request_keys`, which `config` reads on every key lookup: this part
needs `config` itself (the hosted-mode switch and the demo key), and a module that
both imports and is imported by `config` is an import cycle.
"""

from __future__ import annotations

from contextlib import contextmanager

from src.config import settings
from src.core.llm.request_keys import use_request_keys


@contextmanager
def session_key_scope(session, *, allow_demo_fallback: bool = False):
    """Applies a session's in-memory BYOK keys for hosted requests, or no-ops locally."""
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


__all__ = ["session_key_scope"]
