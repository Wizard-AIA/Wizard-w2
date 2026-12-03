"""Per-session turn lock registry shared between API transports and core session lifecycle."""

from __future__ import annotations

import asyncio


session_locks: dict[str, asyncio.Lock] = {}


def turn_lock(session_id: str) -> asyncio.Lock:
    return session_locks.setdefault(session_id, asyncio.Lock())


def release_turn_lock(session_id: str) -> None:
    """Drops the session's turn lock when the session is evicted or disposed."""
    lock = session_locks.get(session_id)
    if lock is not None and not lock.locked():
        session_locks.pop(session_id, None)


def session_busy(session_id: str) -> bool:
    lock = session_locks.get(session_id)
    return lock is not None and lock.locked()
