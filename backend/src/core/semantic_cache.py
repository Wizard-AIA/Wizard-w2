"""Exact-repeat cache for previously-successful code.

Repeat questions against the same schema skip planning and code generation
entirely, which is the difference between a 30-second and an instant answer on a
laptop running local models.

The hot in-memory layer sits in front of SQLite so an exact repeated query does
not re-read the persistent cache.
"""

from __future__ import annotations

import hashlib
import json
import threading

from src.core.database import db_mgr
from src.core.infra.cache import get_cache
from src.utils.logging import logger


class SemanticCache:
    def __init__(self):
        self._inflight: dict[str, threading.Lock] = {}
        self._inflight_lock = threading.Lock()

    @staticmethod
    def _exact_key(query: str, columns: list[str], scope: str = "") -> str:
        normalized = query.strip()
        digest = hashlib.blake2b(
            json.dumps([normalized, sorted(columns), scope], ensure_ascii=False, separators=(",", ":")).encode(),
            digest_size=16,
        ).hexdigest()
        return f"semcache:{digest}"

    @staticmethod
    def _scoped_columns(active_columns: list[str], scope: str) -> list[str]:
        """Persist a scope discriminator without changing the cache schema."""
        if not scope:
            return list(active_columns)
        digest = hashlib.blake2b(scope.encode("utf-8"), digest_size=12).hexdigest()
        return [*active_columns, f"__wizard_cache_scope_{digest}"]

    # ------------------------------------------------------------------ #
    def lookup_entry(self, query: str, active_columns: list[str], *, scope: str = "") -> dict | None:
        """Return the stored solution record for the same question and scope."""
        if not query or not active_columns:
            return None

        cache = get_cache()
        cache_columns = self._scoped_columns(active_columns, scope)
        key = self._exact_key(query, cache_columns, scope)
        exact = cache.get(key)
        if isinstance(exact, dict) and exact.get("code"):
            logger.info("Semantic cache hit (exact)")
            return exact
        if isinstance(exact, str) and exact:
            return {"code": exact, "answer": None, "output_hash": None}

        with self._inflight_lock:
            if key not in self._inflight:
                self._inflight[key] = threading.Lock()
            lock = self._inflight[key]

        with lock:
            # Recheck exact cache after acquiring lock
            exact = cache.get(key)
            if isinstance(exact, dict) and exact.get("code"):
                logger.info("Semantic cache hit (exact)")
                return exact
            if isinstance(exact, str) and exact:
                return {"code": exact, "answer": None, "output_hash": None}

            normalized = query.strip()
            entries = db_mgr.get_cache_entries(cache_columns)
            for entry in entries:
                if entry.get("query") == normalized and sorted(entry.get("columns", [])) == sorted(cache_columns):
                    code = entry.get("code")
                    if isinstance(code, str) and code:
                        logger.info("Exact cache hit (persistent)")
                        record = {"code": code, "answer": entry.get("answer"), "output_hash": entry.get("output_hash")}
                        cache.set(key, record, ttl=3600)
                        return record
            return None

    def lookup(self, query: str, active_columns: list[str], *, scope: str = "") -> str | None:
        """Return cached code for legacy callers."""
        entry = self.lookup_entry(query, active_columns, scope=scope)
        return entry["code"] if entry else None

    def add(
        self,
        query: str,
        active_columns: list[str],
        code: str,
        *,
        scope: str = "",
        answer: str | None = None,
        output_hash: str | None = None,
    ):
        """Stores successful code against the query that produced it."""
        if not query or not code or not active_columns:
            return
        try:
            normalized = query.strip()
            cache_columns = self._scoped_columns(active_columns, scope)
            db_mgr.save_cache_entry(normalized, cache_columns, code, answer=answer, output_hash=output_hash)
            get_cache().set(
                self._exact_key(query, cache_columns, scope),
                {"code": code, "answer": answer, "output_hash": output_hash},
                ttl=3600,
            )
            self._evict_if_needed()
        except Exception as exc:
            logger.error("Failed to store semantic cache entry", error=str(exc))

    def _evict_if_needed(self, max_entries: int = 5000) -> None:
        """Remove oldest semantic cache entries beyond the capacity limit."""
        from src.core.database import db_mgr

        try:
            with db_mgr._read() as conn:
                row = conn.execute("SELECT COUNT(*) as cnt FROM semantic_cache").fetchone()
                count = row["cnt"] if row else 0
            if count > max_entries:
                excess = count - max_entries
                with db_mgr._write() as conn:
                    conn.execute(
                        "DELETE FROM semantic_cache WHERE rowid IN "
                        "(SELECT rowid FROM semantic_cache ORDER BY rowid ASC LIMIT ?)",
                        (excess,),
                    )
        except Exception:
            pass  # eviction failure is non-critical

    def clear(self):
        db_mgr.clear_cache()
        get_cache().clear()


semantic_cache = SemanticCache()
