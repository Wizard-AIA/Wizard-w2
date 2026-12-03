"""Endpoint-level admission control shared across chat, hybrid workers, and embeddings."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from urllib.parse import urlsplit

from src.config import settings
from src.providers import LOCAL_PROVIDERS, is_local_url


_ENDPOINT_PATH_SUFFIXES = (
    "/api/embed",
    "/api/embeddings",
    "/api/chat",
    "/api/generate",
    "/chat/completions",
    "/embeddings",
    "/completions",
    "/v1",
)


def _normalize_endpoint_url(url: str) -> str:
    """Normalizes chat and embedding endpoint URLs to the shared physical server base."""
    raw = url.strip().rstrip("/")
    if not raw:
        return ""
    parsed = urlsplit(raw)
    if not parsed.scheme or not parsed.netloc:
        return raw.lower()
    path = parsed.path.rstrip("/").lower()
    if ":batchembedcontents" in path or ":embedcontent" in path or ":generatecontent" in path:
        path = ""
    else:
        changed = True
        while changed and path:
            changed = False
            for suffix in _ENDPOINT_PATH_SUFFIXES:
                if path.endswith(suffix):
                    path = path[: -len(suffix)].rstrip("/")
                    changed = True
                    break
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{path}"


class EndpointAdmissionController:
    """Bounds concurrent inference and embedding requests per physical model endpoint.

    Local model servers (Ollama, LM Studio) frequently swap models or exhaust
    memory when chat turns, subagent workers, and embedding calls hit one host at
    once. Sharing one bounded semaphore per normalized ``(provider, base_url)``
    endpoint serializes non-co-resident work safely across both coroutines and
    worker threads without blocking the asyncio event loop.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._semaphores: dict[str, tuple[int, threading.BoundedSemaphore]] = {}

    @staticmethod
    def endpoint_key(provider: str | None, base_url: str | None = None) -> str:
        resolved = settings.resolve_provider(provider)
        url = (base_url or "").strip()
        if not url:
            if resolved == "ollama":
                url = settings.provider_root_url(resolved)
            elif resolved in LOCAL_PROVIDERS:
                url = settings.provider_openai_base_url(resolved)
        normalized = _normalize_endpoint_url(url) if url else resolved
        return f"{resolved}:{normalized}"

    @staticmethod
    def capacity_for(
        provider: str | None,
        *,
        base_url: str | None = None,
        co_resident: bool | None = None,
    ) -> int:
        resolved = settings.resolve_provider(provider)
        local_endpoint = resolved in LOCAL_PROVIDERS or (bool(base_url) and is_local_url(base_url))
        if not local_endpoint:
            return max(4, settings.QUEUE_MAX_WORKERS * 4)
        if co_resident is False:
            return 1
        base = max(1, int(settings.LOCAL_ENDPOINT_MAX_CONCURRENT))
        return max(base, 2) if co_resident else base

    def _semaphore_for(self, key: str, capacity: int) -> threading.BoundedSemaphore:
        target = max(1, int(capacity))
        with self._lock:
            current = self._semaphores.get(key)
            if current is None or current[0] != target:
                sem = threading.BoundedSemaphore(target)
                self._semaphores[key] = (target, sem)
                return sem
            return current[1]

    @contextmanager
    def hold_sync(
        self,
        provider: str | None,
        *,
        base_url: str | None = None,
        co_resident: bool | None = None,
    ) -> Iterator[str]:
        key = self.endpoint_key(provider, base_url=base_url)
        cap = self.capacity_for(provider, base_url=base_url, co_resident=co_resident)
        sem = self._semaphore_for(key, cap)
        sem.acquire()
        try:
            yield key
        finally:
            sem.release()

    @asynccontextmanager
    async def hold_async(
        self,
        provider: str | None,
        *,
        base_url: str | None = None,
        co_resident: bool | None = None,
    ) -> AsyncIterator[str]:
        key = self.endpoint_key(provider, base_url=base_url)
        cap = self.capacity_for(provider, base_url=base_url, co_resident=co_resident)
        sem = self._semaphore_for(key, cap)
        acquired = sem.acquire(blocking=False)
        state_lock = threading.Lock()
        state = {"cancelled": False, "acquired": acquired}

        def _acquire_cancellable() -> None:
            while True:
                with state_lock:
                    if state["cancelled"]:
                        return
                if sem.acquire(timeout=0.05):
                    with state_lock:
                        if state["cancelled"]:
                            sem.release()
                        else:
                            state["acquired"] = True
                        return

        try:
            if not acquired:
                await asyncio.to_thread(_acquire_cancellable)
                with state_lock:
                    acquired = state["acquired"]
            if not acquired:
                raise asyncio.CancelledError()
            yield key
        finally:
            with state_lock:
                state["cancelled"] = True
                should_release = state["acquired"]
                state["acquired"] = False
            if should_release:
                sem.release()

    def reset(self) -> None:
        """Clears cached semaphores (used by tests)."""
        with self._lock:
            self._semaphores.clear()


endpoint_admission = EndpointAdmissionController()
