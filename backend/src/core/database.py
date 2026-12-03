import json
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

from src.config import settings
from src.utils.logging import logger


#: A cached solution belongs to a question *and* the data it was written for: the
#: same words asked of another dataset, or through another workflow, are a
#: different entry. Keyed on the question alone, each one overwrote the last.
SEMANTIC_CACHE_TABLE = """
    CREATE TABLE IF NOT EXISTS semantic_cache (
        query TEXT NOT NULL,
        schema_hash TEXT NOT NULL DEFAULT '',
        columns TEXT,
        code TEXT,
        embedding BLOB,
        answer TEXT,
        output_hash TEXT,
        PRIMARY KEY (query, schema_hash)
    )
    """

SESSION_DATASETS_TABLE = """
    CREATE TABLE IF NOT EXISTS session_datasets (
        id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        name TEXT NOT NULL,
        table_key TEXT NOT NULL,
        generation INTEGER NOT NULL,
        content_hash TEXT NOT NULL,
        row_count INTEGER NOT NULL,
        col_count INTEGER NOT NULL,
        source_format TEXT NOT NULL,
        origin TEXT NOT NULL DEFAULT '',
        artifact_path TEXT NOT NULL,
        catalog TEXT NOT NULL DEFAULT '{}',
        profile TEXT NOT NULL DEFAULT '{}',
        loaded_at REAL NOT NULL,
        removed_at REAL,
        PRIMARY KEY (session_id, id)
    )
    """

SESSION_DOCUMENTS_TABLE = """
    CREATE TABLE IF NOT EXISTS session_documents (
        id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        name TEXT NOT NULL,
        generation INTEGER NOT NULL,
        content_hash TEXT NOT NULL,
        source_format TEXT NOT NULL DEFAULT 'txt',
        text TEXT NOT NULL,
        chunks_json TEXT NOT NULL DEFAULT '[]',
        loaded_at REAL NOT NULL,
        removed_at REAL,
        PRIMARY KEY (session_id, id)
    )
    """

SCHEMA_STATEMENTS = (
    SEMANTIC_CACHE_TABLE,
    """
    CREATE TABLE IF NOT EXISTS trajectories (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        instruction TEXT,
        schema_hash TEXT,
        columns TEXT,
        failed_code TEXT,
        error_message TEXT,
        corrected_code TEXT,
        embedding BLOB
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS feedbacks (
        task TEXT PRIMARY KEY,
        code TEXT,
        embedding BLOB,
        encoder_id TEXT DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS working_memory (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp REAL,
        session_id TEXT,
        instruction TEXT,
        plan TEXT,
        code TEXT,
        result TEXT,
        meta TEXT,
        embedding BLOB
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS schema_registry (
        filename TEXT PRIMARY KEY,
        session_id TEXT,
        columns TEXT,
        row_count INTEGER,
        primary_key TEXT,
        meta TEXT
    )
    """,
    # Recurring analyses, offered to the user for promotion into a named skill.
    #
    # There is deliberately no `session_id`. "You keep doing this" is a claim
    # about many sessions, so a candidate must outlive the one that last bumped
    # it -- which is also why `delete_session_data` does not touch this table and
    # why the test teardown has to clear it explicitly.
    """
    CREATE TABLE IF NOT EXISTS skill_candidates (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL,
        instruction TEXT,
        columns TEXT,
        occurrences INTEGER DEFAULT 1,
        first_seen REAL,
        last_seen REAL,
        plan TEXT,
        code TEXT,
        promoted_to TEXT,
        dismissed INTEGER DEFAULT 0,
        embedding BLOB
    )
    """,
    # Which analyses used which skill -- the half of the milestone's skills
    # browser that the `skill` frame alone cannot answer, since that frame is
    # live and a browser is opened later.
    #
    # No `session_id`, for the same reason `skill_candidates` has none: "this
    # skill has informed eleven analyses" is a claim about the install, not about
    # one browser tab, and a TTL reap would otherwise reset a skill's history to
    # nothing while the skill itself remained.
    """
    CREATE TABLE IF NOT EXISTS skill_usage (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        skill TEXT NOT NULL,
        instruction TEXT,
        timestamp REAL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS chat_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        timestamp REAL NOT NULL,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        meta TEXT
    )
    """,
    # One row per turn's `AnalyticalState` snapshot (see core/analysis/state.py).
    # `message_id` links back to the `chat_messages` row for that turn's answer.
    """
    CREATE TABLE IF NOT EXISTS analysis_state (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        message_id INTEGER,
        timestamp REAL NOT NULL,
        state TEXT NOT NULL
    )
    """,
    # One row per revision of a turn's plan (see core/analysis/plan.py). Also
    # embedded inside analysis_state's JSON blob; this table exists so history
    # can be queried directly without parsing that blob -- ADR 0002.
    """
    CREATE TABLE IF NOT EXISTS plan_revisions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        message_id INTEGER,
        revision_index INTEGER NOT NULL,
        text TEXT NOT NULL,
        why TEXT,
        timestamp REAL NOT NULL
    )
    """,
    # One row per node/edge of a turn's `EvidenceGraph` (see core/analysis/provenance.py).
    # Also embedded inside analysis_state's JSON blob; queryable directly for tracing.
    """
    CREATE TABLE IF NOT EXISTS evidence_nodes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        message_id INTEGER,
        node_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        label TEXT NOT NULL,
        data TEXT NOT NULL,
        at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS evidence_edges (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        message_id INTEGER,
        source TEXT NOT NULL,
        target TEXT NOT NULL,
        relation TEXT NOT NULL
    )
    """,
    # One immutable snapshot per turn (see core/analysis/runs.py) -- ADR 0005. `message_id` is
    # unique: a run is captured exactly once, at `_finalize`, never updated afterwards, so a
    # report or export rendered from this row is unaffected by any later turn in the session.
    """
    CREATE TABLE IF NOT EXISTS analysis_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        message_id INTEGER NOT NULL UNIQUE,
        created_at REAL NOT NULL,
        run TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS dead_letter_jobs (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        payload TEXT,
        error TEXT NOT NULL,
        stack_trace TEXT,
        retry_count INTEGER DEFAULT 0,
        failed_at TEXT DEFAULT (datetime('now')),
        replayed_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS workflow_runs (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        name TEXT NOT NULL,
        goal TEXT NOT NULL,
        status TEXT NOT NULL,
        data_mode TEXT NOT NULL DEFAULT 'local-only',
        spec TEXT NOT NULL,
        error TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS workflow_nodes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL,
        node_id TEXT NOT NULL,
        name TEXT NOT NULL,
        action TEXT NOT NULL,
        status TEXT NOT NULL,
        attempt INTEGER DEFAULT 0,
        result TEXT,
        error TEXT,
        started_at REAL,
        finished_at REAL,
        UNIQUE(run_id, node_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sessions (
        id TEXT PRIMARY KEY,
        created_at REAL NOT NULL,
        last_seen REAL NOT NULL,
        active_dataset TEXT,
        data_mode TEXT NOT NULL DEFAULT 'local-only',
        data_policy TEXT NOT NULL DEFAULT '{}',
        models TEXT NOT NULL DEFAULT '{}',
        permissions TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'active'
    )
    """,
    SESSION_DATASETS_TABLE,
    SESSION_DOCUMENTS_TABLE,
)

INDEX_STATEMENTS = (
    "CREATE INDEX IF NOT EXISTS idx_semantic_cache_schema ON semantic_cache(schema_hash)",
    "CREATE INDEX IF NOT EXISTS idx_trajectories_schema ON trajectories(schema_hash)",
    "CREATE INDEX IF NOT EXISTS idx_working_memory_session ON working_memory(session_id)",
    "CREATE INDEX IF NOT EXISTS idx_working_memory_ts ON working_memory(timestamp)",
    "CREATE INDEX IF NOT EXISTS idx_schema_registry_session ON schema_registry(session_id)",
    "CREATE INDEX IF NOT EXISTS idx_chat_messages_session ON chat_messages(session_id, timestamp)",
    "CREATE INDEX IF NOT EXISTS idx_skill_candidates_kind ON skill_candidates(kind, dismissed)",
    "CREATE INDEX IF NOT EXISTS idx_skill_usage_skill ON skill_usage(skill, timestamp)",
    "CREATE INDEX IF NOT EXISTS idx_analysis_state_message ON analysis_state(message_id)",
    "CREATE INDEX IF NOT EXISTS idx_analysis_state_session ON analysis_state(session_id, timestamp)",
    "CREATE INDEX IF NOT EXISTS idx_plan_revisions_message ON plan_revisions(message_id, revision_index)",
    "CREATE INDEX IF NOT EXISTS idx_plan_revisions_session ON plan_revisions(session_id)",
    "CREATE INDEX IF NOT EXISTS idx_evidence_nodes_message ON evidence_nodes(message_id)",
    "CREATE INDEX IF NOT EXISTS idx_evidence_nodes_session ON evidence_nodes(session_id)",
    "CREATE INDEX IF NOT EXISTS idx_evidence_edges_message ON evidence_edges(message_id)",
    "CREATE INDEX IF NOT EXISTS idx_evidence_edges_session ON evidence_edges(session_id)",
    "CREATE INDEX IF NOT EXISTS idx_analysis_runs_message ON analysis_runs(message_id)",
    "CREATE INDEX IF NOT EXISTS idx_analysis_runs_session ON analysis_runs(session_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_analysis_state_time ON analysis_state(timestamp)",
    "CREATE INDEX IF NOT EXISTS idx_analysis_runs_time ON analysis_runs(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_workflow_runs_session ON workflow_runs(session_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_workflow_nodes_run ON workflow_nodes(run_id, node_id)",
    "CREATE INDEX IF NOT EXISTS idx_sessions_last_seen ON sessions(last_seen DESC)",
    "CREATE INDEX IF NOT EXISTS idx_session_datasets_active ON session_datasets(session_id, removed_at, name)",
    "CREATE INDEX IF NOT EXISTS idx_session_documents_active ON session_documents(session_id, removed_at, name)",
    "CREATE INDEX IF NOT EXISTS idx_working_memory_scope ON working_memory(session_id, policy_scope, encoder_id)",
)

# Columns added after the initial release, applied idempotently on boot.
MIGRATIONS = (
    ("semantic_cache", "schema_hash", "TEXT"),
    ("semantic_cache", "encoder_id", "TEXT DEFAULT ''"),
    ("semantic_cache", "answer", "TEXT"),
    ("semantic_cache", "output_hash", "TEXT"),
    ("feedbacks", "encoder_id", "TEXT DEFAULT ''"),
    ("trajectories", "schema_hash", "TEXT"),
    ("trajectories", "encoder_id", "TEXT DEFAULT ''"),
    ("working_memory", "session_id", "TEXT"),
    ("working_memory", "embedding", "BLOB"),
    ("working_memory", "encoder_id", "TEXT DEFAULT ''"),
    ("working_memory", "project_id", "TEXT DEFAULT ''"),
    ("working_memory", "policy_scope", "TEXT DEFAULT ''"),
    ("schema_registry", "session_id", "TEXT"),
    ("sessions", "permissions", "TEXT NOT NULL DEFAULT '{}'"),
)


class DatabaseManager:
    """
    Unified SQLite store for the semantic cache, failure trajectories, feedback
    examples, working memory, chat transcripts and the multi-file schema registry.

    Connections are pooled per thread and closed deterministically. WAL journalling
    plus a busy timeout are required because FastAPI dispatches blocking work through
    ``asyncio.to_thread``, so several threads hit this database concurrently.
    """

    def __init__(self, db_path: str | None = None):
        self.db_path = str(db_path) if db_path else str(settings.DATA_DIR / "wizard.db")
        # Ensure parent directory exists
        from pathlib import Path

        self._db_path = Path(self.db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._write_lock = threading.Lock()
        self._has_vec = False
        self._init_db()

    # ------------------------------------------------------------------ #
    # Connection lifecycle
    # ------------------------------------------------------------------ #
    def _connection(self) -> sqlite3.Connection:
        """Returns a per-thread connection, creating it on first use."""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            # `isolation_level=None` puts the connection in autocommit mode so
            # transaction boundaries are exactly what `_write` states below --
            # no implicit, *deferred* BEGIN on the first DML statement that
            # would only take SQLite's write lock partway through the block.
            conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA busy_timeout=30000")
                conn.execute("PRAGMA foreign_keys=ON")
            except sqlite3.Error as exc:  # pragma: no cover - pragma support varies
                logger.warning("Failed to apply SQLite pragmas", error=str(exc))

            # Attempt to load sqlite-vec for native vector search
            try:
                conn.enable_load_extension(True)
                import sqlite_vec

                sqlite_vec.load(conn)
                conn.enable_load_extension(False)
                self._has_vec = True
            except (ImportError, Exception):
                self._has_vec = False

            self._local.conn = conn
        return conn

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        yield self._connection()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """Serialised write transaction. SQLite allows a single writer at a time.

        ``BEGIN IMMEDIATE`` takes SQLite's write lock as soon as the
        transaction opens, instead of the default *deferred* BEGIN that only
        acquires it on the first write statement. Under WAL, two connections
        that both start deferred and then try to upgrade to a writer can each
        end up waiting on the other's read lock -- the classic SQLite
        "database is locked" deadlock. Acquiring the lock immediate, while
        still serialised through ``_write_lock`` for connections that share
        this process, closes that window rather than trusting timing alone.
        """
        conn = self._connection()
        with self._write_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def close(self):
        """Closes the calling thread's connection (used by tests and shutdown)."""
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error as exc:
                logger.debug("Connection close failed during shutdown", error=str(exc))
            self._local.conn = None

    @staticmethod
    def _rekey_semantic_cache(conn: sqlite3.Connection) -> None:
        """Moves a cache created with `query` as its only key to `(query, schema_hash)`.

        SQLite cannot change a primary key in place, so the table is rebuilt and
        its rows copied across. Databases created by v1.0.13 and earlier have the
        old shape; a database that already has the new one is left alone.
        """
        key = sorted(row["name"] for row in conn.execute("PRAGMA table_info(semantic_cache)").fetchall() if row["pk"])
        if key == ["query", "schema_hash"]:
            return
        logger.info("Migrating database", table="semantic_cache", change="primary key is now (query, schema_hash)")
        conn.execute("ALTER TABLE semantic_cache RENAME TO semantic_cache_old")
        conn.execute(SEMANTIC_CACHE_TABLE)
        conn.execute(
            "INSERT OR IGNORE INTO semantic_cache (query, schema_hash, columns, code, embedding) "
            "SELECT query, COALESCE(schema_hash, ''), columns, code, embedding FROM semantic_cache_old"
        )
        conn.execute("DROP TABLE semantic_cache_old")

    @staticmethod
    def _rekey_session_tables(conn: sqlite3.Connection) -> None:
        """Migrates `session_datasets` and `session_documents` to composite `(session_id, id)` keys."""
        specs = (
            (
                "session_datasets",
                SESSION_DATASETS_TABLE,
                "id, session_id, name, table_key, generation, content_hash, row_count, col_count, "
                "source_format, origin, artifact_path, catalog, profile, loaded_at, removed_at",
            ),
            (
                "session_documents",
                SESSION_DOCUMENTS_TABLE,
                "id, session_id, name, generation, content_hash, source_format, text, chunks_json, "
                "loaded_at, removed_at",
            ),
        )
        for table, create_sql, cols in specs:
            key = sorted(row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall() if row["pk"])
            if key == ["id", "session_id"]:
                continue
            logger.info("Migrating database", table=table, change="primary key is now (session_id, id)")
            old_table = f"{table}_old"
            conn.execute(f"ALTER TABLE {table} RENAME TO {old_table}")
            conn.execute(create_sql)
            conn.execute(f"INSERT OR IGNORE INTO {table} ({cols}) SELECT {cols} FROM {old_table}")
            conn.execute(f"DROP TABLE {old_table}")

    def _init_db(self):
        """Creates tables and indexes, then applies additive column migrations."""
        try:
            with self._write() as conn:
                for statement in SCHEMA_STATEMENTS:
                    conn.execute(statement)

                self._rekey_semantic_cache(conn)
                self._rekey_session_tables(conn)

                for table, column, coltype in MIGRATIONS:
                    cursor = conn.execute(f"PRAGMA table_info({table})")
                    existing = {row["name"] for row in cursor.fetchall()}
                    if column not in existing:
                        logger.info("Migrating database", table=table, column=column)
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {coltype}")

                for statement in INDEX_STATEMENTS:
                    conn.execute(statement)

                if self._has_vec:
                    self._ensure_vec_tables(conn)

                fts_cols = [row["name"] for row in conn.execute("PRAGMA table_info(fts_trajectories)").fetchall()]
                if fts_cols and fts_cols != ["instruction", "failed_code", "corrected_code"]:
                    conn.execute("DROP TABLE IF EXISTS fts_trajectories")
                conn.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS fts_trajectories "
                    "USING fts5(instruction, failed_code, corrected_code, content='trajectories', content_rowid='id')"
                )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS fts_trajectories_ai AFTER INSERT ON trajectories BEGIN
                        INSERT INTO fts_trajectories(rowid, instruction, failed_code, corrected_code)
                        VALUES (new.id, new.instruction, new.failed_code, new.corrected_code);
                    END
                    """
                )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS fts_trajectories_ad AFTER DELETE ON trajectories BEGIN
                        INSERT INTO fts_trajectories(fts_trajectories, rowid, instruction, failed_code, corrected_code)
                        VALUES ('delete', old.id, old.instruction, old.failed_code, old.corrected_code);
                    END
                    """
                )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS fts_trajectories_au AFTER UPDATE ON trajectories BEGIN
                        INSERT INTO fts_trajectories(fts_trajectories, rowid, instruction, failed_code, corrected_code)
                        VALUES ('delete', old.id, old.instruction, old.failed_code, old.corrected_code);
                        INSERT INTO fts_trajectories(rowid, instruction, failed_code, corrected_code)
                        VALUES (new.id, new.instruction, new.failed_code, new.corrected_code);
                    END
                    """
                )
                if fts_cols != ["instruction", "failed_code", "corrected_code"]:
                    conn.execute("INSERT INTO fts_trajectories(fts_trajectories) VALUES ('rebuild')")

                mem_fts_cols = [row["name"] for row in conn.execute("PRAGMA table_info(fts_memories)").fetchall()]
                if mem_fts_cols and mem_fts_cols != ["instruction", "plan", "result"]:
                    conn.execute("DROP TABLE IF EXISTS fts_memories")
                conn.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS fts_memories "
                    "USING fts5(instruction, plan, result, content='working_memory', content_rowid='id')"
                )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS fts_memories_ai AFTER INSERT ON working_memory BEGIN
                        INSERT INTO fts_memories(rowid, instruction, plan, result)
                        VALUES (new.id, new.instruction, new.plan, new.result);
                    END
                    """
                )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS fts_memories_ad AFTER DELETE ON working_memory BEGIN
                        INSERT INTO fts_memories(fts_memories, rowid, instruction, plan, result)
                        VALUES ('delete', old.id, old.instruction, old.plan, old.result);
                    END
                    """
                )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS fts_memories_au AFTER UPDATE ON working_memory BEGIN
                        INSERT INTO fts_memories(fts_memories, rowid, instruction, plan, result)
                        VALUES ('delete', old.id, old.instruction, old.plan, old.result);
                        INSERT INTO fts_memories(rowid, instruction, plan, result)
                        VALUES (new.id, new.instruction, new.plan, new.result);
                    END
                    """
                )
                if mem_fts_cols != ["instruction", "plan", "result"]:
                    conn.execute("INSERT INTO fts_memories(fts_memories) VALUES ('rebuild')")
            logger.info("SQLite database initialized", path=self.db_path)
        except Exception as e:
            logger.error("Failed to initialize SQLite database", error=str(e))

    def _ensure_vec_tables(self, conn: sqlite3.Connection, dim: int | None = None, only: str | None = None) -> None:
        """Creates or upgrades sqlite-vec tables with scope and encoder metadata columns.

        A table's width is changed only when a vector of another width is about to
        be written to it. At startup the width is unknown, and assuming 384 would
        drop every 768-wide index on each restart.
        """
        if not self._has_vec:
            return
        safe_dim = max(1, int(dim or 384))
        specs = {
            "vec_semantic_cache": f"embedding float[{safe_dim}], +cache_key TEXT, +encoder_id TEXT",
            "vec_trajectories": f"embedding float[{safe_dim}], +session_id TEXT, +encoder_id TEXT, +policy_scope TEXT",
            "vec_memories": (
                f"embedding float[{safe_dim}], +session_id TEXT, +encoder_id TEXT, +project_id TEXT, +policy_scope TEXT"
            ),
        }
        for table, definition in specs.items():
            if only is not None and table != only:
                continue
            cols = [row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]
            required = ["encoder_id", "policy_scope"] if table != "vec_semantic_cache" else ["encoder_id"]
            table_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
            ).fetchone()
            existing_sql = str(table_row["sql"] or "") if table_row else ""
            resized = dim is not None and f"float[{safe_dim}]" not in existing_sql
            if cols and (not all(col in cols for col in required) or resized):
                conn.execute(f"DROP TABLE IF EXISTS {table}")
            conn.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS {table} USING vec0({definition})")

    def _upsert_vec_row(
        self,
        conn: sqlite3.Connection,
        table: str,
        rowid: int,
        embedding: np.ndarray | None,
        metadata: dict[str, str],
    ) -> None:
        if not self._has_vec or embedding is None:
            return
        arr = np.asarray(embedding, dtype=np.float32).ravel()
        if arr.size == 0:
            return
        self._ensure_vec_tables(conn, dim=arr.size, only=table)
        import struct

        blob = struct.pack(f"{arr.size}f", *arr.tolist())
        cols = ["rowid", "embedding", *metadata.keys()]
        placeholders = ", ".join("?" for _ in cols)
        try:
            conn.execute(f"DELETE FROM {table} WHERE rowid = ?", (rowid,))
            conn.execute(
                f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({placeholders})",
                (rowid, blob, *metadata.values()),
            )
        except sqlite3.Error as exc:
            # Skip silently when embedding width differs from an existing vec0 virtual table.
            logger.debug("Skipped vec0 write due to dimension mismatch", table=table, error=str(exc))

    # ------------------------------------------------------------------ #
    # Backup and WAL Checkpoint
    # ------------------------------------------------------------------ #
    def backup(self, dest_path: Path | None = None) -> Path:
        """Create a hot, non-blocking backup of the database using the online backup API."""
        import sqlite3 as _sqlite3

        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        dest = dest_path or self._db_path.parent / "backups" / f"wizard_{ts}.db"
        dest.parent.mkdir(parents=True, exist_ok=True)
        src_conn = self._connection()
        dst_conn = _sqlite3.connect(str(dest))
        try:
            src_conn.backup(dst_conn, pages=256, sleep=0.01)
        finally:
            dst_conn.close()
        logger.info("database_backup_completed", dest=str(dest), size_bytes=dest.stat().st_size)
        return dest

    def checkpoint(self) -> None:
        """Force a WAL checkpoint to truncate the WAL file."""
        with self._write() as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        logger.info("wal_checkpoint_completed")

    def prune_backups(self, max_count: int = 7) -> int:
        """Remove old backup files, retaining the most recent *max_count*."""
        backup_dir = self._db_path.parent / "backups"
        if not backup_dir.exists():
            return 0
        backups = sorted(backup_dir.glob("wizard_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
        removed = 0
        for old in backups[max_count:]:
            old.unlink(missing_ok=True)
            removed += 1
        if removed:
            logger.info("backup_pruning_completed", removed=removed, retained=min(len(backups), max_count))
        return removed

    # ------------------------------------------------------------------ #
    # Dead-Letter Queue
    # ------------------------------------------------------------------ #
    def save_dead_letter(
        self, job_id: str, kind: str, payload: str | None, error: str, stack_trace: str | None, retry_count: int
    ) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO dead_letter_jobs (id, kind, payload, error, stack_trace, retry_count) VALUES (?, ?, ?, ?, ?, ?)",
                (job_id, kind, payload, error, stack_trace, retry_count),
            )

    def get_dead_letters(self, limit: int = 50) -> list[dict]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM dead_letter_jobs WHERE replayed_at IS NULL ORDER BY failed_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def get_dead_letter(self, job_id: str) -> dict | None:
        """One unresolved entry, however old: the listing is only the newest page."""
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM dead_letter_jobs WHERE id = ? AND replayed_at IS NULL", (job_id,)
            ).fetchone()
            return dict(row) if row else None

    def mark_dlq_replayed(self, job_id: str) -> None:
        with self._write() as conn:
            conn.execute("UPDATE dead_letter_jobs SET replayed_at = datetime('now') WHERE id = ?", (job_id,))

    def delete_dead_letter(self, job_id: str) -> bool:
        """Whether there was such an entry to delete."""
        with self._write() as conn:
            return conn.execute("DELETE FROM dead_letter_jobs WHERE id = ?", (job_id,)).rowcount > 0

    # ------------------------------------------------------------------ #
    # Vector serialization
    # ------------------------------------------------------------------ #
    @staticmethod
    def _serialize_vector(vec: np.ndarray) -> bytes:
        return np.asarray(vec, dtype=np.float32).tobytes()

    @staticmethod
    def _deserialize_vector(blob: bytes | None) -> np.ndarray | None:
        if not blob:
            return None
        return np.frombuffer(blob, dtype=np.float32)

    @staticmethod
    def _schema_hash(columns: list[str]) -> str:
        return ",".join(sorted(columns))

    # ------------------------------------------------------------------ #
    # Semantic Cache
    # ------------------------------------------------------------------ #
    def get_cache_entries(self, active_columns: list[str] | None = None) -> list[dict[str, Any]]:
        try:
            with self._read() as conn:
                if active_columns is not None:
                    rows = conn.execute(
                        "SELECT query, columns, code, embedding, answer, output_hash, COALESCE(encoder_id, '') AS encoder_id"
                        " FROM semantic_cache WHERE schema_hash = ?",
                        (self._schema_hash(active_columns),),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT query, columns, code, embedding, answer, output_hash, COALESCE(encoder_id, '') AS encoder_id"
                        " FROM semantic_cache"
                    ).fetchall()

                return [
                    {
                        "query": row["query"],
                        "columns": json.loads(row["columns"]),
                        "code": row["code"],
                        "answer": row["answer"],
                        "output_hash": row["output_hash"],
                        "embedding": self._deserialize_vector(row["embedding"]),
                        "encoder_id": row["encoder_id"],
                    }
                    for row in rows
                ]
        except Exception as e:
            logger.error("Failed to fetch semantic cache from database", error=str(e))
            return []

    def save_cache_entry(
        self,
        query: str,
        columns: list[str],
        code: str,
        embedding: np.ndarray | None = None,
        *,
        encoder_id: str = "",
        answer: str | None = None,
        output_hash: str | None = None,
    ):
        try:
            normalized = query.strip()
            schema_hash = self._schema_hash(columns)
            with self._write() as conn:
                cursor = conn.execute(
                    "INSERT OR REPLACE INTO semantic_cache (query, schema_hash, columns, code, embedding, encoder_id, answer, output_hash)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        normalized,
                        schema_hash,
                        json.dumps(columns),
                        code,
                        None if embedding is None else self._serialize_vector(embedding),
                        encoder_id,
                        answer,
                        output_hash,
                    ),
                )
                rowid = int(cursor.lastrowid or 0)
                if rowid and embedding is not None:
                    self._upsert_vec_row(
                        conn,
                        "vec_semantic_cache",
                        rowid,
                        embedding,
                        {"cache_key": f"{normalized}|{schema_hash}", "encoder_id": encoder_id},
                    )
        except Exception as e:
            logger.error("Failed to save semantic cache entry", error=str(e))

    def clear_cache(self):
        try:
            with self._write() as conn:
                conn.execute("DELETE FROM semantic_cache")
        except Exception as e:
            logger.error("Failed to clear semantic cache", error=str(e))

    def clear_cache_by_session(self, session_id: str) -> None:
        """Remove cache entries for a specific session."""
        try:
            with self._read() as conn:
                rows = conn.execute(
                    "SELECT columns FROM schema_registry WHERE session_id = ?", (session_id,)
                ).fetchall()
                if not rows:
                    return
                active_columns = []
                for row in rows:
                    if row["columns"]:
                        active_columns.extend(json.loads(row["columns"]))
                schema_hash = self._schema_hash(active_columns)
            with self._write() as conn:
                conn.execute("DELETE FROM semantic_cache WHERE schema_hash = ?", (schema_hash,))
        except Exception as e:
            logger.error("Failed to clear semantic cache by session", error=str(e))

    # ------------------------------------------------------------------ #
    # Trajectories (failure -> fix memory)
    # ------------------------------------------------------------------ #
    def get_trajectory_entries(self, active_columns: list[str] | None = None) -> list[dict[str, Any]]:
        try:
            with self._read() as conn:
                base = (
                    "SELECT instruction, columns, failed_code, error_message, corrected_code, embedding,"
                    " COALESCE(encoder_id, '') AS encoder_id FROM trajectories"
                )
                if active_columns is not None:
                    rows = conn.execute(
                        f"{base} WHERE schema_hash = ?", (self._schema_hash(active_columns),)
                    ).fetchall()
                else:
                    rows = conn.execute(base).fetchall()

                return [
                    {
                        "instruction": row["instruction"],
                        "columns": json.loads(row["columns"]),
                        "failed_code": row["failed_code"],
                        "error_message": row["error_message"],
                        "corrected_code": row["corrected_code"],
                        "embedding": self._deserialize_vector(row["embedding"]),
                        "encoder_id": row["encoder_id"],
                    }
                    for row in rows
                ]
        except Exception as e:
            logger.error("Failed to fetch trajectories from database", error=str(e))
            return []

    def save_trajectory(
        self,
        instruction: str,
        columns: list[str],
        failed_code: str,
        error_message: str,
        corrected_code: str,
        embedding: np.ndarray | None,
        *,
        encoder_id: str = "",
    ):
        try:
            with self._write() as conn:
                cursor = conn.execute(
                    "INSERT INTO trajectories"
                    " (instruction, schema_hash, columns, failed_code, error_message, corrected_code, embedding, encoder_id)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        instruction.strip().lower(),
                        self._schema_hash(columns),
                        json.dumps(columns),
                        failed_code,
                        error_message,
                        corrected_code,
                        self._serialize_vector(embedding) if embedding is not None else None,
                        encoder_id,
                    ),
                )
                rowid = int(cursor.lastrowid or 0)
                if rowid and embedding is not None:
                    self._upsert_vec_row(
                        conn,
                        "vec_trajectories",
                        rowid,
                        embedding,
                        {"session_id": "", "encoder_id": encoder_id, "policy_scope": ""},
                    )
        except Exception as e:
            logger.error("Failed to save trajectory memory", error=str(e))

    # ------------------------------------------------------------------ #
    # Skill candidates (recurring analyses, offered for promotion)
    # ------------------------------------------------------------------ #
    def get_skill_candidates(self, kind: str | None = None, include_settled: bool = False) -> list[dict[str, Any]]:
        """Candidates, newest activity first.

        ``include_settled`` brings back the ones already promoted or dismissed,
        which only the clustering path wants: a dismissed candidate must still be
        *matched* against, or the next occurrence inserts a fresh row and the
        offer the user just declined comes straight back.
        """
        try:
            with self._read() as conn:
                clauses: list[str] = []
                params: list[Any] = []
                if kind:
                    clauses.append("kind = ?")
                    params.append(kind)
                if not include_settled:
                    clauses.append("dismissed = 0 AND promoted_to IS NULL")
                where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
                rows = conn.execute(
                    "SELECT id, kind, instruction, columns, occurrences, first_seen, last_seen,"
                    f" plan, code, promoted_to, dismissed, embedding FROM skill_candidates{where}"
                    " ORDER BY last_seen DESC",
                    tuple(params),
                ).fetchall()

                return [
                    {
                        "id": row["id"],
                        "kind": row["kind"],
                        "instruction": row["instruction"],
                        "columns": json.loads(row["columns"] or "[]"),
                        "occurrences": row["occurrences"],
                        "first_seen": row["first_seen"],
                        "last_seen": row["last_seen"],
                        "plan": row["plan"] or "",
                        "code": row["code"] or "",
                        "promoted_to": row["promoted_to"],
                        "dismissed": bool(row["dismissed"]),
                        "embedding": self._deserialize_vector(row["embedding"]),
                    }
                    for row in rows
                ]
        except Exception as e:
            logger.error("Failed to fetch skill candidates", error=str(e))
            return []

    def add_skill_candidate(
        self,
        kind: str,
        instruction: str,
        columns: list[str],
        plan: str,
        code: str,
        embedding: np.ndarray | None,
    ) -> int:
        """Records a first occurrence. Returns the new row id, or 0 on failure."""
        now = time.time()
        try:
            with self._write() as conn:
                cursor = conn.execute(
                    "INSERT INTO skill_candidates"
                    " (kind, instruction, columns, occurrences, first_seen, last_seen, plan, code, embedding)"
                    " VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?)",
                    (
                        kind,
                        instruction.strip(),
                        json.dumps(columns),
                        now,
                        now,
                        plan,
                        code,
                        self._serialize_vector(embedding) if embedding is not None else None,
                    ),
                )
                return int(cursor.lastrowid or 0)
        except Exception as e:
            logger.error("Failed to record a skill candidate", error=str(e))
            return 0

    def bump_skill_candidate(self, candidate_id: int, plan: str = "", code: str = "") -> int:
        """Counts another occurrence. Returns the new count, or 0 on failure.

        The plan and code are refreshed rather than appended: what the user would
        promote is how they do this *now*, and the first attempt at a recurring
        analysis is usually the worst one.
        """
        try:
            with self._write() as conn:
                conn.execute(
                    "UPDATE skill_candidates SET occurrences = occurrences + 1, last_seen = ?,"
                    " plan = COALESCE(NULLIF(?, ''), plan), code = COALESCE(NULLIF(?, ''), code)"
                    " WHERE id = ?",
                    (time.time(), plan, code, candidate_id),
                )
                row = conn.execute("SELECT occurrences FROM skill_candidates WHERE id = ?", (candidate_id,)).fetchone()
                return int(row["occurrences"]) if row else 0
        except Exception as e:
            logger.error("Failed to bump a skill candidate", error=str(e))
            return 0

    def settle_skill_candidate(self, candidate_id: int, promoted_to: str | None = None) -> bool:
        """Marks a candidate promoted (with the skill's name) or dismissed."""
        try:
            with self._write() as conn:
                if promoted_to:
                    cursor = conn.execute(
                        "UPDATE skill_candidates SET promoted_to = ? WHERE id = ?", (promoted_to, candidate_id)
                    )
                else:
                    cursor = conn.execute("UPDATE skill_candidates SET dismissed = 1 WHERE id = ?", (candidate_id,))
                # Zero rows matched means the id is unknown. Returning True there
                # made the dismiss route answer 200 for a candidate that never
                # existed -- `promotion.dismiss` hands this straight to the 404.
                return cursor.rowcount > 0
        except Exception as e:
            logger.error("Failed to settle a skill candidate", error=str(e))
            return False

    def clear_skill_candidates(self):
        """Removes every candidate. For the test suite's teardown.

        These rows outlive a session on purpose, which without this means they
        outlive a *test* -- and an occurrence count carried into the next test
        makes a promotion threshold fire in a test that never asked a question
        twice. Order-dependent and invisible when the file is run alone.
        """
        try:
            with self._write() as conn:
                conn.execute("DELETE FROM skill_candidates")
        except Exception as e:
            logger.error("Failed to clear skill candidates", error=str(e))

    # ------------------------------------------------------------------ #
    # Skill usage ("which analyses used which skill")
    # ------------------------------------------------------------------ #
    def record_skill_usage(self, skills: list[str], instruction: str):
        """Notes that these skills informed this question.

        Written once per turn rather than once per retrieval: a skill can match
        at planning and again through ``consult``, and the browser's claim is
        "this skill informed that analysis", not "it was read twice".
        """
        rows = [(name, (instruction or "").strip()[:500], time.time()) for name in skills if name]
        if not rows:
            return
        try:
            with self._write() as conn:
                conn.executemany("INSERT INTO skill_usage (skill, instruction, timestamp) VALUES (?, ?, ?)", rows)
        except Exception as e:
            logger.error("Failed to record skill usage", error=str(e))

    def skill_usage_summary(self) -> dict[str, dict]:
        """Per skill: how many analyses it informed, and when it last did.

        One aggregate query for every skill rather than one per skill, because
        this renders on a page that lists all of them.
        """
        try:
            with self._read() as conn:
                rows = conn.execute(
                    "SELECT skill, COUNT(*) AS uses, MAX(timestamp) AS last_used FROM skill_usage GROUP BY skill"
                ).fetchall()
            return {row["skill"]: {"uses": int(row["uses"]), "last_used": row["last_used"]} for row in rows}
        except Exception as e:
            logger.error("Failed to read skill usage", error=str(e))
            return {}

    def get_skill_usage(self, skill: str, limit: int = 10) -> list[dict]:
        """The most recent questions this skill informed, newest first."""
        try:
            with self._read() as conn:
                rows = conn.execute(
                    "SELECT instruction, timestamp FROM skill_usage WHERE skill = ? ORDER BY timestamp DESC LIMIT ?",
                    (skill, limit),
                ).fetchall()
            return [{"instruction": row["instruction"] or "", "timestamp": row["timestamp"]} for row in rows]
        except Exception as e:
            logger.error("Failed to read skill usage", error=str(e))
            return []

    def clear_skill_usage(self):
        """Removes every usage row. For the test suite's teardown.

        Same reasoning as ``clear_skill_candidates``: no ``session_id`` means
        nothing else clears these, and a count carried into the next test makes a
        freshly written skill look like one that has been used for months.
        """
        try:
            with self._write() as conn:
                conn.execute("DELETE FROM skill_usage")
        except Exception as e:
            logger.error("Failed to clear skill usage", error=str(e))

    # ------------------------------------------------------------------ #
    # Feedbacks (few-shot successes)
    # ------------------------------------------------------------------ #
    def get_feedbacks(self) -> list[dict[str, Any]]:
        try:
            with self._read() as conn:
                rows = conn.execute(
                    "SELECT task, code, embedding, COALESCE(encoder_id, '') AS encoder_id FROM feedbacks"
                ).fetchall()
                return [
                    {
                        "task": row["task"],
                        "code": row["code"],
                        "embedding": self._deserialize_vector(row["embedding"]),
                        "encoder_id": row["encoder_id"],
                    }
                    for row in rows
                ]
        except Exception as e:
            logger.error("Failed to fetch feedbacks from database", error=str(e))
            return []

    def save_feedback(
        self,
        task: str,
        code: str,
        embedding: np.ndarray | None = None,
        encoder_id: str | None = None,
    ):
        try:
            if embedding is not None and encoder_id is None:
                from src.core.embeddings import embedding_service

                encoder_id = embedding_service.encoder_id
            with self._write() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO feedbacks (task, code, embedding, encoder_id) VALUES (?, ?, ?, ?)",
                    (
                        task.strip().lower(),
                        code,
                        self._serialize_vector(embedding) if embedding is not None else None,
                        encoder_id or "",
                    ),
                )
        except Exception as e:
            logger.error("Failed to save feedback entry", error=str(e))

    # ------------------------------------------------------------------ #
    # Working Memory
    # ------------------------------------------------------------------ #
    def get_memories(
        self,
        session_id: str | None = None,
        limit: int | None = None,
        *,
        policy_scope: str | None = None,
        project_id: str | None = None,
    ) -> list[dict[str, Any]]:
        try:
            with self._read() as conn:
                sql = (
                    "SELECT id, timestamp, session_id, instruction, plan, code, result, meta, embedding,"
                    " COALESCE(encoder_id, '') AS encoder_id,"
                    " COALESCE(project_id, '') AS project_id,"
                    " COALESCE(policy_scope, '') AS policy_scope"
                    " FROM working_memory"
                )
                clauses: list[str] = []
                params: list[Any] = []
                if session_id:
                    clauses.append("session_id = ?")
                    params.append(session_id)
                if policy_scope is not None:
                    clauses.append("COALESCE(policy_scope, '') = ?")
                    params.append(policy_scope)
                if project_id is not None:
                    clauses.append("COALESCE(project_id, '') = ?")
                    params.append(project_id)
                if clauses:
                    sql += " WHERE " + " AND ".join(clauses)
                if limit:
                    # Bound the candidate set to recent interactions first; the
                    # retriever then ranks that set for semantic relevance.
                    sql += " ORDER BY timestamp DESC, id DESC LIMIT ?"
                    params.append(limit)
                else:
                    sql += " ORDER BY timestamp ASC"
                rows = conn.execute(sql, params).fetchall()
                if limit:
                    rows.reverse()
                return [self._memory_row(row) for row in rows]
        except Exception as e:
            logger.error("Failed to fetch working memory from database", error=str(e))
            return []

    def get_recent_memories(self, session_id: str | None, timespan_seconds: int) -> list[dict[str, Any]]:
        """Memories newer than ``timespan_seconds``, oldest first."""
        import time

        cutoff = time.time() - timespan_seconds
        try:
            with self._read() as conn:
                sql = (
                    "SELECT id, timestamp, session_id, instruction, plan, code, result, meta, embedding,"
                    " COALESCE(encoder_id, '') AS encoder_id,"
                    " COALESCE(project_id, '') AS project_id,"
                    " COALESCE(policy_scope, '') AS policy_scope"
                    " FROM working_memory WHERE timestamp >= ?"
                )
                params: list[Any] = [cutoff]
                if session_id:
                    sql += " AND session_id = ?"
                    params.append(session_id)
                sql += " ORDER BY timestamp ASC"
                rows = conn.execute(sql, params).fetchall()
                return [self._memory_row(row) for row in rows]
        except Exception as e:
            logger.error("Failed to fetch recent working memory", error=str(e))
            return []

    def search_memories(self, query: str, limit: int = 3, session_id: str | None = None) -> list[dict[str, Any]]:
        """Keyword fallback search. Vector search lives in the RAG retriever."""
        try:
            query_terms = [f"%{term.strip().lower()}%" for term in query.split() if term.strip()]
            if not query_terms:
                return []

            where_clauses = []
            params: list[Any] = []
            for term in query_terms:
                where_clauses.append("(LOWER(instruction) LIKE ? OR LOWER(plan) LIKE ?)")
                params.extend([term, term])

            if session_id:
                where_clauses.append("session_id = ?")
                params.append(session_id)

            sql = (
                "SELECT timestamp, session_id, instruction, plan, code, result, meta, embedding FROM working_memory"
                f" WHERE {' AND '.join(where_clauses)} ORDER BY timestamp DESC LIMIT ?"
            )
            params.append(limit)

            with self._read() as conn:
                rows = conn.execute(sql, params).fetchall()
                return [self._memory_row(row) for row in rows]
        except Exception as e:
            logger.error("Failed to search working memory in database", error=str(e))
            return []

    def _memory_row(self, row: sqlite3.Row) -> dict[str, Any]:
        meta: dict[str, Any] = {}
        try:
            meta = json.loads(row["meta"]) if row["meta"] else {}
        except (TypeError, ValueError) as exc:
            logger.debug("Could not parse a row's stored meta column", error=str(exc))
        keys = row.keys()
        return {
            "id": row["id"] if "id" in keys else None,
            "timestamp": row["timestamp"],
            "session_id": row["session_id"] if "session_id" in keys else None,
            "instruction": row["instruction"],
            "plan": row["plan"],
            "code": row["code"],
            "result": row["result"],
            "meta": meta,
            "embedding": self._deserialize_vector(row["embedding"]) if "embedding" in keys else None,
            "encoder_id": row["encoder_id"] if "encoder_id" in keys else "",
            "project_id": row["project_id"] if "project_id" in keys else "",
            "policy_scope": row["policy_scope"] if "policy_scope" in keys else "",
        }

    def save_memory(
        self,
        timestamp: float,
        instruction: str,
        plan: str,
        code: str,
        result: str,
        meta: dict[str, Any] | None = None,
        session_id: str | None = None,
        embedding: np.ndarray | None = None,
        *,
        encoder_id: str = "",
        project_id: str = "",
        policy_scope: str = "",
    ):
        try:
            with self._write() as conn:
                cursor = conn.execute(
                    "INSERT INTO working_memory"
                    " (timestamp, session_id, instruction, plan, code, result, meta, embedding,"
                    "  encoder_id, project_id, policy_scope)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        timestamp,
                        session_id,
                        instruction,
                        plan,
                        code,
                        result,
                        json.dumps(meta or {}),
                        self._serialize_vector(embedding) if embedding is not None else None,
                        encoder_id,
                        project_id,
                        policy_scope,
                    ),
                )
                rowid = int(cursor.lastrowid or 0)
                if rowid and embedding is not None:
                    self._upsert_vec_row(
                        conn,
                        "vec_memories",
                        rowid,
                        embedding,
                        {
                            "session_id": session_id or "",
                            "encoder_id": encoder_id,
                            "project_id": project_id,
                            "policy_scope": policy_scope,
                        },
                    )
        except Exception as e:
            logger.error("Failed to save working memory entry", error=str(e))

    def prune_memories(self, keep_last: int = 500):
        """Bounds unbounded growth of the memory table."""
        try:
            with self._write() as conn:
                conn.execute(
                    "DELETE FROM working_memory WHERE id NOT IN"
                    " (SELECT id FROM working_memory ORDER BY timestamp DESC LIMIT ?)",
                    (keep_last,),
                )
        except Exception as e:
            logger.error("Failed to prune working memory", error=str(e))

    # ------------------------------------------------------------------ #
    # Chat transcripts (multi-turn context)
    # ------------------------------------------------------------------ #
    def append_chat_message(self, session_id: str, role: str, content: str, meta: dict[str, Any] | None = None) -> int:
        """Records one chat message. Returns the new row id, or 0 on failure.

        The id is what a later "export this turn" request keys on -- see
        `get_chat_message` -- since `meta` is the only place the ordered,
        actually-executed steps of a turn are persisted past the run itself.
        """
        import time

        try:
            with self._write() as conn:
                cursor = conn.execute(
                    "INSERT INTO chat_messages (session_id, timestamp, role, content, meta) VALUES (?, ?, ?, ?, ?)",
                    (session_id, time.time(), role, content, json.dumps(meta or {})),
                )
                return int(cursor.lastrowid or 0)
        except Exception as e:
            logger.error("Failed to append chat message", error=str(e))
            return 0

    def get_chat_messages(
        self,
        session_id: str,
        limit: int = 20,
        *,
        include_meta: bool = False,
    ) -> list[dict[str, Any]]:
        try:
            with self._read() as conn:
                rows = conn.execute(
                    "SELECT id, role, content, timestamp, meta FROM chat_messages"
                    " WHERE session_id = ? ORDER BY timestamp DESC, id DESC LIMIT ?",
                    (session_id, limit),
                ).fetchall()
                messages: list[dict[str, Any]] = []
                for row in rows:
                    entry: dict[str, Any] = {
                        "role": row["role"],
                        "content": row["content"],
                        "timestamp": row["timestamp"],
                    }
                    if include_meta:
                        entry["id"] = row["id"]
                        try:
                            entry["meta"] = json.loads(row["meta"]) if row["meta"] else {}
                        except (TypeError, ValueError):
                            entry["meta"] = {}
                    messages.append(entry)
                messages.reverse()
                return messages
        except Exception as e:
            logger.error("Failed to fetch chat messages", error=str(e))
            return []

    def get_last_assistant_turn(self, session_id: str, *, tasks_only: bool = False) -> dict[str, Any] | None:
        """The most recent assistant message, with its persisted ``meta``.

        ``tasks_only`` skips conversational replies (``meta.workflow == "converse"``)
        so a greeting between an analysis and a question about it does not hide the
        analysis. Rows written before v1.0.14 carry no ``workflow`` and count as
        tasks, which is what they were.
        """
        try:
            with self._read() as conn:
                rows = conn.execute(
                    "SELECT id, role, content, timestamp, meta FROM chat_messages"
                    " WHERE session_id = ? AND role = 'assistant' ORDER BY id DESC LIMIT 12",
                    (session_id,),
                ).fetchall()
            for row in rows:
                meta = json.loads(row["meta"]) if row["meta"] else {}
                if tasks_only and meta.get("workflow") == "converse":
                    continue
                return {
                    "id": row["id"],
                    "role": row["role"],
                    "content": row["content"],
                    "timestamp": row["timestamp"],
                    "meta": meta,
                }
            return None
        except Exception as e:
            logger.error("Failed to fetch the last assistant turn", error=str(e))
            return None

    def get_chat_message(self, session_id: str, message_id: int) -> dict[str, Any] | None:
        """One message by id, scoped to ``session_id`` so a message id from a
        different session can never be looked up -- the export route's only
        access check.
        """
        try:
            with self._read() as conn:
                row = conn.execute(
                    "SELECT id, role, content, timestamp, meta FROM chat_messages WHERE id = ? AND session_id = ?",
                    (message_id, session_id),
                ).fetchone()
                if row is None:
                    return None
                meta = json.loads(row["meta"]) if row["meta"] else {}
                return {
                    "id": row["id"],
                    "role": row["role"],
                    "content": row["content"],
                    "timestamp": row["timestamp"],
                    "meta": meta,
                }
        except Exception as e:
            logger.error("Failed to fetch chat message", error=str(e))
            return None

    def delete_session_data(self, session_id: str):
        try:
            with self._write() as conn:
                if self._has_vec:
                    conn.execute(
                        "DELETE FROM vec_memories WHERE rowid IN (SELECT id FROM working_memory WHERE session_id = ?)",
                        (session_id,),
                    )
                conn.execute("DELETE FROM chat_messages WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM working_memory WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM schema_registry WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM analysis_state WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM plan_revisions WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM evidence_nodes WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM evidence_edges WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM analysis_runs WHERE session_id = ?", (session_id,))
                conn.execute(
                    "DELETE FROM workflow_nodes WHERE run_id IN (SELECT id FROM workflow_runs WHERE session_id = ?)",
                    (session_id,),
                )
                conn.execute("DELETE FROM workflow_runs WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM session_datasets WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM session_documents WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        except Exception as e:
            logger.error("Failed to delete session data", error=str(e))

    # ------------------------------------------------------------------ #
    # Analytical state (core/analysis/state.py)
    # ------------------------------------------------------------------ #
    def save_analysis_state(self, session_id: str, message_id: int | None, state: dict[str, Any]) -> int:
        """Persists one turn's `AnalyticalState` snapshot. Returns the new row id, or 0 on failure."""
        try:
            with self._write() as conn:
                cursor = conn.execute(
                    "INSERT INTO analysis_state (session_id, message_id, timestamp, state) VALUES (?, ?, ?, ?)",
                    (session_id, message_id, time.time(), json.dumps(state)),
                )
                return int(cursor.lastrowid or 0)
        except Exception as e:
            logger.error("Failed to save analysis state", error=str(e))
            return 0

    def get_analysis_state(self, message_id: int) -> dict[str, Any] | None:
        """The most recent analytical state snapshot for a given turn's message id."""
        try:
            with self._read() as conn:
                row = conn.execute(
                    "SELECT state FROM analysis_state WHERE message_id = ? ORDER BY id DESC LIMIT 1",
                    (message_id,),
                ).fetchone()
                if row is None or not row["state"]:
                    return None
                return json.loads(row["state"])
        except Exception as e:
            logger.error("Failed to fetch analysis state", error=str(e))
            return None

    def save_plan_revisions(self, session_id: str, message_id: int | None, revisions: list[dict[str, Any]]) -> None:
        """Persists a turn's full plan revision history. Append-only, never replaces a row."""
        if not revisions:
            return
        try:
            with self._write() as conn:
                conn.executemany(
                    "INSERT INTO plan_revisions"
                    " (session_id, message_id, revision_index, text, why, timestamp) VALUES (?, ?, ?, ?, ?, ?)",
                    [
                        (session_id, message_id, revision["index"], revision["text"], revision["why"], revision["at"])
                        for revision in revisions
                    ],
                )
        except Exception as e:
            logger.error("Failed to save plan revisions", error=str(e))

    def get_plan_revisions(self, message_id: int) -> list[dict[str, Any]]:
        """One turn's plan revision history, oldest first."""
        try:
            with self._read() as conn:
                rows = conn.execute(
                    "SELECT revision_index, text, why, timestamp FROM plan_revisions"
                    " WHERE message_id = ? ORDER BY revision_index",
                    (message_id,),
                ).fetchall()
                return [
                    {"index": row["revision_index"], "text": row["text"], "why": row["why"], "at": row["timestamp"]}
                    for row in rows
                ]
        except Exception as e:
            logger.error("Failed to fetch plan revisions", error=str(e))
            return []

    # ------------------------------------------------------------------ #
    # Evidence graph (core/analysis/provenance.py)
    # ------------------------------------------------------------------ #
    def save_evidence_graph(self, session_id: str, message_id: int | None, graph: dict[str, Any]) -> None:
        """Persists a turn's evidence graph as rows, one per node and per edge."""
        nodes = graph.get("nodes") or []
        edges = graph.get("edges") or []
        if not nodes and not edges:
            return
        try:
            with self._write() as conn:
                if nodes:
                    conn.executemany(
                        "INSERT INTO evidence_nodes"
                        " (session_id, message_id, node_id, kind, label, data, at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        [
                            (
                                session_id,
                                message_id,
                                node["id"],
                                node["kind"],
                                node["label"],
                                json.dumps(node.get("data") or {}),
                                node["at"],
                            )
                            for node in nodes
                        ],
                    )
                if edges:
                    conn.executemany(
                        "INSERT INTO evidence_edges (session_id, message_id, source, target, relation)"
                        " VALUES (?, ?, ?, ?, ?)",
                        [(session_id, message_id, edge["source"], edge["target"], edge["relation"]) for edge in edges],
                    )
        except Exception as e:
            logger.error("Failed to save evidence graph", error=str(e))

    def get_evidence_graph(self, message_id: int) -> dict[str, Any]:
        """One turn's evidence graph, in the shape `EvidenceGraph.from_dict` expects."""
        try:
            with self._read() as conn:
                node_rows = conn.execute(
                    "SELECT node_id, kind, label, data, at FROM evidence_nodes WHERE message_id = ? ORDER BY id",
                    (message_id,),
                ).fetchall()
                edge_rows = conn.execute(
                    "SELECT source, target, relation FROM evidence_edges WHERE message_id = ? ORDER BY id",
                    (message_id,),
                ).fetchall()
                return {
                    "nodes": [
                        {
                            "id": row["node_id"],
                            "kind": row["kind"],
                            "label": row["label"],
                            "data": json.loads(row["data"]),
                            "at": row["at"],
                        }
                        for row in node_rows
                    ],
                    "edges": [
                        {"source": row["source"], "target": row["target"], "relation": row["relation"]}
                        for row in edge_rows
                    ],
                }
        except Exception as e:
            logger.error("Failed to fetch evidence graph", error=str(e))
            return {"nodes": [], "edges": []}

    # ------------------------------------------------------------------ #
    # Analysis runs (core/analysis/runs.py) -- ADR 0005
    # ------------------------------------------------------------------ #
    def save_analysis_run(self, session_id: str, message_id: int, run: dict[str, Any]) -> None:
        """Persists one turn's immutable `AnalysisRun` snapshot. Captured once, at `_finalize`,
        and never updated afterwards -- `message_id` is unique so a later turn cannot overwrite it."""
        try:
            with self._write() as conn:
                conn.execute(
                    "INSERT INTO analysis_runs (session_id, message_id, created_at, run) VALUES (?, ?, ?, ?)"
                    " ON CONFLICT(message_id) DO NOTHING",
                    (session_id, message_id, time.time(), json.dumps(run)),
                )
        except Exception as e:
            logger.error("Failed to save analysis run", error=str(e))

    def get_analysis_run(self, message_id: int) -> dict[str, Any] | None:
        """The immutable run snapshot for one turn, or `None` if it was never captured."""
        try:
            with self._read() as conn:
                row = conn.execute("SELECT run FROM analysis_runs WHERE message_id = ?", (message_id,)).fetchone()
                return json.loads(row["run"]) if row is not None else None
        except Exception as e:
            logger.error("Failed to fetch analysis run", error=str(e))
            return None

    def get_recent_analysis_runs(self, session_id: str | None, timespan_seconds: int) -> list[dict[str, Any]]:
        """Runs captured within `timespan_seconds`, oldest first -- the same reporting window
        `get_recent_memories` uses, over immutable run snapshots instead of working memory."""
        cutoff = time.time() - timespan_seconds
        try:
            with self._read() as conn:
                sql = "SELECT run FROM analysis_runs WHERE created_at >= ?"
                params: list[Any] = [cutoff]
                if session_id:
                    sql += " AND session_id = ?"
                    params.append(session_id)
                sql += " ORDER BY created_at ASC"
                rows = conn.execute(sql, params).fetchall()
                return [json.loads(row["run"]) for row in rows]
        except Exception as e:
            logger.error("Failed to fetch recent analysis runs", error=str(e))
            return []

    def prune_analysis_runs(self, keep_last: int = 500) -> None:
        """Bounds unbounded growth of the runs table, the same pattern `prune_memories` uses."""
        try:
            with self._write() as conn:
                conn.execute(
                    "DELETE FROM analysis_runs WHERE id NOT IN"
                    " (SELECT id FROM analysis_runs ORDER BY created_at DESC, id DESC LIMIT ?)",
                    (keep_last,),
                )
        except Exception as e:
            logger.error("Failed to prune analysis runs", error=str(e))

    def prune_old_analysis_data(self, days: int = 7) -> dict[str, int]:
        """Prunes historical analytical states, plan revisions, evidence graphs, and runs older than `days`."""
        cutoff = time.time() - (days * 86400)
        deleted: dict[str, int] = {}
        try:
            with self._write() as conn:
                for table, col in [
                    ("analysis_state", "timestamp"),
                    ("plan_revisions", "timestamp"),
                    ("evidence_nodes", "at"),
                    ("analysis_runs", "created_at"),
                ]:
                    cur = conn.execute(f"DELETE FROM {table} WHERE {col} < ?", (cutoff,))
                    deleted[table] = int(cur.rowcount or 0)
                edge_cur = conn.execute(
                    "DELETE FROM evidence_edges"
                    " WHERE NOT EXISTS ("
                    "   SELECT 1 FROM evidence_nodes n"
                    "   WHERE n.session_id = evidence_edges.session_id"
                    "     AND COALESCE(n.message_id, -1) = COALESCE(evidence_edges.message_id, -1)"
                    "     AND n.node_id = evidence_edges.source"
                    " ) OR NOT EXISTS ("
                    "   SELECT 1 FROM evidence_nodes n"
                    "   WHERE n.session_id = evidence_edges.session_id"
                    "     AND COALESCE(n.message_id, -1) = COALESCE(evidence_edges.message_id, -1)"
                    "     AND n.node_id = evidence_edges.target"
                    " )"
                )
                deleted["evidence_edges"] = int(edge_cur.rowcount or 0)
            logger.info("Pruned old analysis data", days=days, deleted=deleted)
        except Exception as e:
            logger.error("Failed to prune old analysis data", error=str(e))
        return deleted

    # ------------------------------------------------------------------ #
    # Schema Registry
    # ------------------------------------------------------------------ #
    def save_schema(
        self,
        filename: str,
        columns: list[str],
        row_count: int,
        primary_key: str,
        meta: dict[str, Any] | None = None,
        session_id: str | None = None,
    ):
        try:
            with self._write() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO schema_registry"
                    " (filename, session_id, columns, row_count, primary_key, meta) VALUES (?, ?, ?, ?, ?, ?)",
                    (filename, session_id, json.dumps(columns), row_count, primary_key, json.dumps(meta or {})),
                )
            logger.info("Saved schema to database registry", filename=filename)
        except Exception as e:
            logger.error("Failed to save schema registry entry", error=str(e))

    def get_schemas(self, session_id: str | None = None) -> list[dict[str, Any]]:
        try:
            with self._read() as conn:
                sql = "SELECT filename, session_id, columns, row_count, primary_key, meta FROM schema_registry"
                params: list[Any] = []
                if session_id:
                    sql += " WHERE session_id = ?"
                    params.append(session_id)
                rows = conn.execute(sql, params).fetchall()

                entries = []
                for row in rows:
                    try:
                        cols = json.loads(row["columns"]) if row["columns"] else []
                    except (TypeError, ValueError):
                        cols = []
                    try:
                        meta = json.loads(row["meta"]) if row["meta"] else {}
                    except (TypeError, ValueError):
                        meta = {}
                    entries.append(
                        {
                            "filename": row["filename"],
                            "session_id": row["session_id"],
                            "columns": cols,
                            "row_count": row["row_count"],
                            "primary_key": row["primary_key"],
                            "meta": meta,
                        }
                    )
                return entries
        except Exception as e:
            logger.error("Failed to fetch schemas from registry", error=str(e))
            return []

    def delete_schema(self, filename: str, session_id: str | None = None):
        try:
            with self._write() as conn:
                if session_id:
                    conn.execute(
                        "DELETE FROM schema_registry WHERE filename = ? AND session_id = ?", (filename, session_id)
                    )
                else:
                    conn.execute("DELETE FROM schema_registry WHERE filename = ?", (filename,))
            logger.info("Deleted schema from registry", filename=filename)
        except Exception as e:
            logger.error("Failed to delete schema registry entry", error=str(e))

    def vector_search(
        self,
        table: str,
        query_embedding: list[float],
        k: int = 10,
        *,
        session_id: str | None = None,
        encoder_id: str | None = None,
        policy_scope: str | None = None,
    ) -> list[tuple[int, float]]:
        """KNN vector search using sqlite-vec, returns (rowid, distance) pairs."""
        if not self._has_vec or table not in {"semantic_cache", "trajectories", "memories"}:
            return []  # caller falls back to in-memory ranking
        import struct

        blob = struct.pack(f"{len(query_embedding)}f", *query_embedding)
        clauses = ["embedding MATCH ?", "k = ?"]
        params: list[Any] = [blob, k]
        if session_id is not None and table in {"trajectories", "memories"}:
            clauses.append("session_id = ?")
            params.append(session_id)
        if encoder_id is not None:
            clauses.append("encoder_id = ?")
            params.append(encoder_id)
        if policy_scope is not None and table in {"trajectories", "memories"}:
            clauses.append("policy_scope = ?")
            params.append(policy_scope)
        try:
            with self._read() as conn:
                rows = conn.execute(
                    f"SELECT rowid, distance FROM vec_{table} WHERE {' AND '.join(clauses)}",
                    tuple(params),
                ).fetchall()
            return [(r["rowid"], r["distance"]) for r in rows]
        except sqlite3.Error as exc:
            logger.debug("sqlite-vec search fell back to in-memory ranking", table=table, error=str(exc))
            return []

    def fts_search(
        self,
        table: str,
        query: str,
        limit: int = 20,
        *,
        session_id: str | None = None,
        policy_scope: str | None = None,
    ) -> list[dict]:
        """Full-text search using FTS5 BM25 ranking with safe token fallback and optional scope filter."""
        import re

        if table not in {"trajectories", "memories"}:
            return []
        tokens = re.findall(r"[A-Za-z0-9_]{2,}", query or "")
        safe_query = " OR ".join(f'"{tok}"' for tok in tokens[:16]) if tokens else ""
        if not safe_query:
            return []
        try:
            with self._read() as conn:
                if table == "memories":
                    clauses = ["fts_memories MATCH ?"]
                    params: list[Any] = [safe_query]
                    if session_id:
                        clauses.append("m.session_id = ?")
                        params.append(session_id)
                    if policy_scope is not None:
                        clauses.append("COALESCE(m.policy_scope, '') = ?")
                        params.append(policy_scope)
                    params.append(limit)
                    rows = conn.execute(
                        "SELECT fts_memories.rowid AS rowid, fts_memories.rank AS rank"
                        " FROM fts_memories JOIN working_memory m ON m.id = fts_memories.rowid"
                        f" WHERE {' AND '.join(clauses)} ORDER BY rank LIMIT ?",
                        tuple(params),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT rowid, rank FROM fts_trajectories WHERE fts_trajectories MATCH ? ORDER BY rank LIMIT ?",
                        (safe_query, limit),
                    ).fetchall()
            return [{"rowid": r["rowid"], "score": -r["rank"]} for r in rows]
        except Exception as exc:
            logger.debug("FTS5 search failed", table=table, error=str(exc))
            return []

    # ------------------------------------------------------------------ #
    # Workflow Runs & Nodes
    # ------------------------------------------------------------------ #
    def save_workflow_checkpoint(
        self,
        *,
        run_id: str,
        session_id: str,
        name: str,
        goal: str,
        status: str,
        data_mode: str,
        spec: dict[str, Any],
        error: str | None = None,
        created_at: float | None = None,
        updated_at: float | None = None,
        nodes: list[dict[str, Any]] | None = None,
    ) -> None:
        """Atomically saves a workflow run and all node states in one transaction."""
        now = time.time()
        created = created_at if created_at is not None else now
        updated = updated_at if updated_at is not None else now
        with self._write() as conn:
            conn.execute(
                """
                INSERT INTO workflow_runs (id, session_id, name, goal, status, data_mode, spec, error, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    status = excluded.status,
                    spec = excluded.spec,
                    error = excluded.error,
                    updated_at = excluded.updated_at
                """,
                (run_id, session_id, name, goal, status, data_mode, json.dumps(spec), error, created, updated),
            )
            for node in nodes or ():
                res = node.get("result")
                serialized_result = None if res is None else json.dumps(res, default=str)
                conn.execute(
                    """
                    INSERT INTO workflow_nodes
                        (run_id, node_id, name, action, status, attempt, result, error, started_at, finished_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(run_id, node_id) DO UPDATE SET
                        status = excluded.status,
                        attempt = excluded.attempt,
                        result = excluded.result,
                        error = excluded.error,
                        started_at = COALESCE(excluded.started_at, workflow_nodes.started_at),
                        finished_at = excluded.finished_at
                    """,
                    (
                        run_id,
                        node["node_id"],
                        node["name"],
                        node["action"],
                        node["status"],
                        int(node.get("attempt", 0)),
                        serialized_result,
                        node.get("error"),
                        node.get("started_at"),
                        node.get("finished_at"),
                    ),
                )

    def save_workflow_run(
        self,
        *,
        run_id: str,
        session_id: str,
        name: str,
        goal: str,
        status: str,
        data_mode: str,
        spec: dict[str, Any],
        error: str | None = None,
        created_at: float | None = None,
        updated_at: float | None = None,
    ) -> None:
        now = time.time()
        created = created_at if created_at is not None else now
        updated = updated_at if updated_at is not None else now
        try:
            with self._write() as conn:
                conn.execute(
                    """
                    INSERT INTO workflow_runs (id, session_id, name, goal, status, data_mode, spec, error, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        status = excluded.status,
                        spec = excluded.spec,
                        error = excluded.error,
                        updated_at = excluded.updated_at
                    """,
                    (run_id, session_id, name, goal, status, data_mode, json.dumps(spec), error, created, updated),
                )
        except Exception as e:
            logger.error("Failed to save workflow run", run_id=run_id, error=str(e))
            raise

    def get_workflow_run(self, run_id: str) -> dict[str, Any] | None:
        try:
            with self._read() as conn:
                row = conn.execute("SELECT * FROM workflow_runs WHERE id = ?", (run_id,)).fetchone()
                if not row:
                    return None
                return {
                    "id": row["id"],
                    "session_id": row["session_id"],
                    "name": row["name"],
                    "goal": row["goal"],
                    "status": row["status"],
                    "data_mode": row["data_mode"],
                    "spec": json.loads(row["spec"]),
                    "error": row["error"],
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                }
        except Exception as e:
            logger.error("Failed to fetch workflow run", run_id=run_id, error=str(e))
            return None

    def list_workflow_runs(self, session_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        try:
            with self._read() as conn:
                if session_id:
                    rows = conn.execute(
                        "SELECT * FROM workflow_runs WHERE session_id = ? ORDER BY created_at DESC LIMIT ?",
                        (session_id, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM workflow_runs ORDER BY created_at DESC LIMIT ?",
                        (limit,),
                    ).fetchall()
                return [
                    {
                        "id": row["id"],
                        "session_id": row["session_id"],
                        "name": row["name"],
                        "goal": row["goal"],
                        "status": row["status"],
                        "data_mode": row["data_mode"],
                        "spec": json.loads(row["spec"]),
                        "error": row["error"],
                        "created_at": row["created_at"],
                        "updated_at": row["updated_at"],
                    }
                    for row in rows
                ]
        except Exception as e:
            logger.error("Failed to list workflow runs", error=str(e))
            return []

    def upsert_workflow_node(
        self,
        *,
        run_id: str,
        node_id: str,
        name: str,
        action: str,
        status: str,
        attempt: int = 0,
        result: Any = None,
        error: str | None = None,
        started_at: float | None = None,
        finished_at: float | None = None,
    ) -> None:
        try:
            serialized_result = None if result is None else json.dumps(result, default=str)
            with self._write() as conn:
                conn.execute(
                    """
                    INSERT INTO workflow_nodes
                        (run_id, node_id, name, action, status, attempt, result, error, started_at, finished_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(run_id, node_id) DO UPDATE SET
                        status = excluded.status,
                        attempt = excluded.attempt,
                        result = excluded.result,
                        error = excluded.error,
                        started_at = COALESCE(excluded.started_at, workflow_nodes.started_at),
                        finished_at = excluded.finished_at
                    """,
                    (run_id, node_id, name, action, status, attempt, serialized_result, error, started_at, finished_at),
                )
        except Exception as e:
            logger.error("Failed to upsert workflow node", run_id=run_id, node_id=node_id, error=str(e))

    def list_workflow_nodes(self, run_id: str) -> list[dict[str, Any]]:
        try:
            with self._read() as conn:
                rows = conn.execute(
                    "SELECT * FROM workflow_nodes WHERE run_id = ? ORDER BY id ASC",
                    (run_id,),
                ).fetchall()
                nodes: list[dict[str, Any]] = []
                for row in rows:
                    raw_res = row["result"]
                    parsed_res = None
                    if raw_res is not None:
                        try:
                            parsed_res = json.loads(raw_res)
                        except json.JSONDecodeError:
                            parsed_res = raw_res
                    nodes.append(
                        {
                            "run_id": row["run_id"],
                            "node_id": row["node_id"],
                            "name": row["name"],
                            "action": row["action"],
                            "status": row["status"],
                            "attempt": row["attempt"],
                            "result": parsed_res,
                            "error": row["error"],
                            "started_at": row["started_at"],
                            "finished_at": row["finished_at"],
                        }
                    )
                return nodes
        except Exception as e:
            logger.error("Failed to list workflow nodes", run_id=run_id, error=str(e))
            return []

    # ------------------------------------------------------------------ #
    # Durable Sessions & Immutable Data/Document Generations
    # ------------------------------------------------------------------ #
    def upsert_session(
        self,
        session_id: str,
        *,
        created_at: float,
        last_seen: float,
        active_dataset: str | None,
        data_mode: str,
        data_policy: dict[str, Any],
        models: dict[str, Any],
        permissions: dict[str, Any] | None = None,
        status: str = "active",
    ) -> None:
        try:
            with self._write() as conn:
                conn.execute(
                    """
                    INSERT INTO sessions (id, created_at, last_seen, active_dataset, data_mode, data_policy, models, permissions, status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        last_seen = excluded.last_seen,
                        active_dataset = excluded.active_dataset,
                        data_mode = excluded.data_mode,
                        data_policy = excluded.data_policy,
                        models = excluded.models,
                        permissions = excluded.permissions,
                        status = excluded.status
                    """,
                    (
                        session_id,
                        created_at,
                        last_seen,
                        active_dataset,
                        data_mode,
                        json.dumps(data_policy),
                        json.dumps(models),
                        json.dumps(permissions or {}),
                        status,
                    ),
                )
        except Exception as e:
            logger.error("Failed to persist session record", session_id=session_id, error=str(e))

    def set_session_status(self, session_id: str, status: str, *, last_seen: float | None = None) -> None:
        try:
            with self._write() as conn:
                if last_seen is not None:
                    conn.execute(
                        "UPDATE sessions SET status = ?, last_seen = ? WHERE id = ?",
                        (status, last_seen, session_id),
                    )
                else:
                    conn.execute("UPDATE sessions SET status = ? WHERE id = ?", (status, session_id))
        except Exception as e:
            logger.error("Failed to update session status", session_id=session_id, error=str(e))

    def get_session_record(self, session_id: str) -> dict[str, Any] | None:
        try:
            with self._read() as conn:
                row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
                if row is None:
                    return None
                return {
                    "id": row["id"],
                    "created_at": row["created_at"],
                    "last_seen": row["last_seen"],
                    "active_dataset": row["active_dataset"],
                    "data_mode": row["data_mode"],
                    "data_policy": json.loads(row["data_policy"] or "{}"),
                    "models": json.loads(row["models"] or "{}"),
                    "permissions": json.loads(row["permissions"] or "{}"),
                    "status": row["status"],
                }
        except Exception as e:
            logger.error("Failed to fetch session record", session_id=session_id, error=str(e))
            return None

    def list_sessions(self, limit: int = 50) -> list[dict[str, Any]]:
        try:
            with self._read() as conn:
                rows = conn.execute(
                    """
                    SELECT s.*,
                        (SELECT COUNT(*) FROM session_datasets d WHERE d.session_id = s.id AND d.removed_at IS NULL) AS dataset_count,
                        (SELECT COUNT(*) FROM session_documents doc WHERE doc.session_id = s.id AND doc.removed_at IS NULL) AS document_count,
                        (SELECT COUNT(*) FROM chat_messages m WHERE m.session_id = s.id) AS message_count
                    FROM sessions s
                    ORDER BY s.last_seen DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
                return [
                    {
                        "session_id": row["id"],
                        "created_at": row["created_at"],
                        "last_seen": row["last_seen"],
                        "active_dataset": row["active_dataset"],
                        "data_mode": row["data_mode"],
                        "status": row["status"],
                        "dataset_count": int(row["dataset_count"] or 0),
                        "document_count": int(row["document_count"] or 0),
                        "message_count": int(row["message_count"] or 0),
                    }
                    for row in rows
                ]
        except Exception as e:
            logger.error("Failed to list durable sessions", error=str(e))
            return []

    def next_dataset_generation(self, session_id: str, name: str) -> int:
        try:
            with self._read() as conn:
                row = conn.execute(
                    "SELECT COALESCE(MAX(generation), 0) AS max_gen FROM session_datasets WHERE session_id = ? AND name = ?",
                    (session_id, name),
                ).fetchone()
                return int(row["max_gen"] or 0) + 1
        except Exception:
            return 1

    def save_dataset_generation(
        self,
        *,
        generation_id: str,
        session_id: str,
        name: str,
        table_key: str,
        generation: int,
        content_hash: str,
        row_count: int,
        col_count: int,
        source_format: str,
        origin: str,
        artifact_path: str,
        catalog: dict[str, Any],
        profile: dict[str, Any],
        loaded_at: float,
    ) -> None:
        try:
            with self._write() as conn:
                conn.execute(
                    "UPDATE session_datasets SET removed_at = ? WHERE session_id = ? AND name = ? AND removed_at IS NULL",
                    (loaded_at, session_id, name),
                )
                conn.execute(
                    """
                    INSERT INTO session_datasets
                        (id, session_id, name, table_key, generation, content_hash, row_count, col_count,
                         source_format, origin, artifact_path, catalog, profile, loaded_at, removed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                    ON CONFLICT(session_id, id) DO UPDATE SET
                        artifact_path = excluded.artifact_path,
                        catalog = excluded.catalog,
                        profile = excluded.profile,
                        removed_at = NULL
                    """,
                    (
                        generation_id,
                        session_id,
                        name,
                        table_key,
                        generation,
                        content_hash,
                        row_count,
                        col_count,
                        source_format,
                        origin,
                        artifact_path,
                        json.dumps(catalog),
                        json.dumps(profile),
                        loaded_at,
                    ),
                )
        except Exception as e:
            logger.error("Failed to save dataset generation", session_id=session_id, name=name, error=str(e))

    def mark_dataset_removed(self, session_id: str, name: str, *, removed_at: float | None = None) -> None:
        ts = time.time() if removed_at is None else removed_at
        try:
            with self._write() as conn:
                conn.execute(
                    "UPDATE session_datasets SET removed_at = ? WHERE session_id = ? AND name = ? AND removed_at IS NULL",
                    (ts, session_id, name),
                )
        except Exception as e:
            logger.error("Failed to mark dataset removed", session_id=session_id, name=name, error=str(e))

    def list_active_dataset_generations(self, session_id: str) -> list[dict[str, Any]]:
        try:
            with self._read() as conn:
                rows = conn.execute(
                    "SELECT * FROM session_datasets WHERE session_id = ? AND removed_at IS NULL ORDER BY loaded_at ASC, generation ASC",
                    (session_id,),
                ).fetchall()
                return [
                    {
                        "id": row["id"],
                        "session_id": row["session_id"],
                        "name": row["name"],
                        "table_key": row["table_key"],
                        "generation": row["generation"],
                        "content_hash": row["content_hash"],
                        "row_count": row["row_count"],
                        "col_count": row["col_count"],
                        "source_format": row["source_format"],
                        "origin": row["origin"],
                        "artifact_path": row["artifact_path"],
                        "catalog": json.loads(row["catalog"] or "{}"),
                        "profile": json.loads(row["profile"] or "{}"),
                        "loaded_at": row["loaded_at"],
                    }
                    for row in rows
                ]
        except Exception as e:
            logger.error("Failed to list active dataset generations", session_id=session_id, error=str(e))
            return []

    def next_document_generation(self, session_id: str, name: str) -> int:
        try:
            with self._read() as conn:
                row = conn.execute(
                    "SELECT COALESCE(MAX(generation), 0) AS max_gen FROM session_documents WHERE session_id = ? AND name = ?",
                    (session_id, name),
                ).fetchone()
                return int(row["max_gen"] or 0) + 1
        except Exception:
            return 1

    def save_document_generation(
        self,
        *,
        generation_id: str,
        session_id: str,
        name: str,
        generation: int,
        content_hash: str,
        source_format: str,
        text: str,
        chunks: list[dict[str, Any]],
        loaded_at: float,
    ) -> None:
        try:
            with self._write() as conn:
                conn.execute(
                    "UPDATE session_documents SET removed_at = ? WHERE session_id = ? AND name = ? AND removed_at IS NULL",
                    (loaded_at, session_id, name),
                )
                conn.execute(
                    """
                    INSERT INTO session_documents
                        (id, session_id, name, generation, content_hash, source_format, text, chunks_json, loaded_at, removed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                    ON CONFLICT(session_id, id) DO UPDATE SET
                        text = excluded.text,
                        chunks_json = excluded.chunks_json,
                        removed_at = NULL
                    """,
                    (
                        generation_id,
                        session_id,
                        name,
                        generation,
                        content_hash,
                        source_format,
                        text,
                        json.dumps(chunks),
                        loaded_at,
                    ),
                )
        except Exception as e:
            logger.error("Failed to save document generation", session_id=session_id, name=name, error=str(e))

    def mark_document_removed(self, session_id: str, name: str, *, removed_at: float | None = None) -> None:
        ts = time.time() if removed_at is None else removed_at
        try:
            with self._write() as conn:
                conn.execute(
                    "UPDATE session_documents SET removed_at = ? WHERE session_id = ? AND name = ? AND removed_at IS NULL",
                    (ts, session_id, name),
                )
        except Exception as e:
            logger.error("Failed to mark document removed", session_id=session_id, name=name, error=str(e))

    def list_active_document_generations(self, session_id: str) -> list[dict[str, Any]]:
        try:
            with self._read() as conn:
                rows = conn.execute(
                    "SELECT * FROM session_documents WHERE session_id = ? AND removed_at IS NULL ORDER BY loaded_at ASC, generation ASC",
                    (session_id,),
                ).fetchall()
                return [
                    {
                        "id": row["id"],
                        "session_id": row["session_id"],
                        "name": row["name"],
                        "generation": row["generation"],
                        "content_hash": row["content_hash"],
                        "source_format": row["source_format"],
                        "text": row["text"],
                        "chunks": json.loads(row["chunks_json"] or "[]"),
                        "loaded_at": row["loaded_at"],
                    }
                    for row in rows
                ]
        except Exception as e:
            logger.error("Failed to list active document generations", session_id=session_id, error=str(e))
            return []


# Singleton instance
db_mgr = DatabaseManager()
