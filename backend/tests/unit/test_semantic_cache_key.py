"""A cached solution belongs to a question and to the data (and workflow) it was written for."""

from __future__ import annotations

import sqlite3

import pytest

from src.core.database import SEMANTIC_CACHE_TABLE, DatabaseManager, db_mgr
from src.core.semantic_cache import SemanticCache, semantic_cache


def _entries_for(query: str) -> list[dict]:
    return [entry for entry in db_mgr.get_cache_entries() if entry["query"] == query]


def test_the_same_question_in_two_scopes_keeps_both_solutions() -> None:
    """Keyed on the question alone, the second `add` replaced the first and the flows evicted each other."""
    columns = ["A", "B"]
    semantic_cache.add("total of a", columns, "print('direct')", scope="flow=direct")
    semantic_cache.add("total of a", columns, "print('agentic')", scope="flow=agentic")

    assert sorted(entry["code"] for entry in _entries_for("total of a")) == ["print('agentic')", "print('direct')"]


def test_the_same_question_on_two_datasets_keeps_both_solutions() -> None:
    semantic_cache.add("average price", ["price", "region"], "print('shop')")
    semantic_cache.add("average price", ["price", "sku"], "print('warehouse')")

    assert len(_entries_for("average price")) == 2


def test_storing_the_same_entry_again_replaces_it() -> None:
    semantic_cache.add("row count", ["A"], "print(1)")
    semantic_cache.add("row count", ["A"], "print(2)")

    entries = _entries_for("row count")
    assert [entry["code"] for entry in entries] == ["print(2)"]


@pytest.mark.parametrize(
    ("stored_question", "new_question"),
    [
        ("total revenue 2025", "total revenue 2026"),
        ("top 5 products", "bottom 5 products"),
        ("include refunds in revenue", "exclude refunds from revenue"),
    ],
)
def test_near_duplicate_questions_never_reuse_each_others_code(
    monkeypatch: pytest.MonkeyPatch, stored_question: str, new_question: str
) -> None:
    # A confident similarity match, which is what the old cache acted on.
    monkeypatch.setattr("src.core.embeddings.embedding_service.rank", lambda *args, **kwargs: [(0.99, 0)])
    cache = SemanticCache()
    columns = ["revenue", "year", "refund"]
    cache.add(stored_question, columns, "print('wrong question')", scope="fixed-scope")
    assert cache.lookup(new_question, columns, scope="fixed-scope") is None


def test_exact_lookup_survives_persistence() -> None:
    from src.core.infra.cache import get_cache

    cache = SemanticCache()
    cache.add("  Rows where code = 'AB' ", ["code"], "print('AB')", scope="same")
    # Clear the hot layer to exercise the SQLite lookup.
    get_cache().clear()

    assert cache.lookup("Rows where code = 'AB'", ["code"], scope="same") == "print('AB')"
    # Case can be data: a different filter value is a different question.
    get_cache().clear()
    assert cache.lookup("Rows where code = 'ab'", ["code"], scope="same") is None


def test_answer_and_output_hash_survive_cache_persistence() -> None:
    from src.core.infra.cache import get_cache

    cache = SemanticCache()
    cache.add("repeat", ["A"], "print(1)", answer="One.", output_hash="abc", scope="same")
    get_cache().clear()

    assert cache.lookup_entry("repeat", ["A"], scope="same") == {
        "code": "print(1)",
        "answer": "One.",
        "output_hash": "abc",
    }


def test_cache_scope_follows_the_conversation_and_documents(loaded_session) -> None:
    from src.core.agent.orchestrator import AnalysisOrchestrator, RunState
    from src.core.ingest.documents import ContextDocument

    def scope() -> str:
        return AnalysisOrchestrator._cache_scope(loaded_session, state=RunState(instruction="and by region?"))

    loaded_session.append_message("user", "and by region?")
    fresh = scope()

    # Asking it again, or the answer landing in history, is still the same question.
    loaded_session.append_message("assistant", "done")
    loaded_session.append_message("user", "and by region?")
    assert scope() == fresh

    loaded_session.append_message("user", "total refunds")
    after_another_question = scope()
    assert after_another_question != fresh

    loaded_session.documents["glossary.md"] = ContextDocument(name="glossary.md", text="net = gross - refunds")
    assert scope() != after_another_question

    # Secondary tables affect multi-table joins, so replacing one invalidates the scope.
    import pandas as pd

    loaded_session.add_dataset("rates.csv", pd.DataFrame({"currency": ["USD"], "rate": [1.0]}))
    with_rates = scope()
    assert with_rates != after_another_question
    loaded_session.add_dataset("rates.csv", pd.DataFrame({"currency": ["USD"], "rate": [1.2]}))
    assert scope() != with_rates


def test_cache_scope_changes_when_data_model_or_data_mode_changes(loaded_session) -> None:
    from src.core.agent.orchestrator import AnalysisOrchestrator, RunState

    state = RunState(instruction="sum revenue", mode="fast", manager_model="manager-a")
    baseline = AnalysisOrchestrator._cache_scope(loaded_session, state=state)

    # Same columns, replaced content must produce a distinct cache identity.
    original_value = loaded_session.df.iloc[0, 0]
    loaded_session.df.iloc[0, 0] = original_value + 1
    replaced_data = AnalysisOrchestrator._cache_scope(loaded_session, state=state)
    assert replaced_data != baseline

    loaded_session.df.iloc[0, 0] = original_value
    loaded_session.models.worker = "worker-b"
    switched_model = AnalysisOrchestrator._cache_scope(loaded_session, state=state)
    assert switched_model != baseline

    loaded_session.models.worker = None
    loaded_session.models.worker_provider = "openai"
    switched_provider = AnalysisOrchestrator._cache_scope(loaded_session, state=state)
    assert switched_provider != baseline

    loaded_session.models.worker_provider = None
    state.mode = "deep"
    switched_mode = AnalysisOrchestrator._cache_scope(loaded_session, state=state)
    assert switched_mode != baseline

    from src.core.agent.routing import Complexity, Intent, Route, Workflow

    deep_route = Route(Intent.INVESTIGATION, Workflow.AGENTIC, Complexity.MODERATE, deep=True)
    deeper_scope = AnalysisOrchestrator._cache_scope(loaded_session, deep_route, state)
    assert deeper_scope != switched_mode

    state.mode = "fast"
    loaded_session.set_data_mode("local-only")
    switched_data_mode = AnalysisOrchestrator._cache_scope(loaded_session, state=state)
    assert switched_data_mode != baseline


def _old_database() -> sqlite3.Connection:
    """A cache table as v1.0.13 and earlier created it: `query` alone is the key."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE semantic_cache (query TEXT PRIMARY KEY, schema_hash TEXT, columns TEXT, code TEXT, embedding BLOB)"
    )
    conn.execute("INSERT INTO semantic_cache VALUES ('q1', 'h1', '[\"A\"]', 'code1', NULL)")
    conn.execute("INSERT INTO semantic_cache VALUES ('q2', NULL, '[\"B\"]', 'code2', NULL)")
    return conn


def _key(conn: sqlite3.Connection) -> list[str]:
    return sorted(row["name"] for row in conn.execute("PRAGMA table_info(semantic_cache)").fetchall() if row["pk"])


def test_an_existing_cache_is_moved_to_the_new_key_without_losing_entries() -> None:
    conn = _old_database()
    assert _key(conn) == ["query"]

    DatabaseManager._rekey_semantic_cache(conn)

    assert _key(conn) == ["query", "schema_hash"]
    rows = {row["query"]: row["code"] for row in conn.execute("SELECT query, code FROM semantic_cache")}
    assert rows == {"q1": "code1", "q2": "code2"}, "a NULL hash becomes the empty one, and nothing is dropped"
    # The point of the change: the same question under another hash is now a separate row.
    conn.execute(
        "INSERT INTO semantic_cache (query, schema_hash, columns, code, embedding) VALUES ('q1', 'other', '[]', 'code3', NULL)"
    )
    assert conn.execute("SELECT COUNT(*) FROM semantic_cache WHERE query = 'q1'").fetchone()[0] == 2


def test_migrating_twice_changes_nothing() -> None:
    conn = _old_database()
    DatabaseManager._rekey_semantic_cache(conn)
    before = [tuple(row) for row in conn.execute("SELECT * FROM semantic_cache ORDER BY query")]
    DatabaseManager._rekey_semantic_cache(conn)
    assert [tuple(row) for row in conn.execute("SELECT * FROM semantic_cache ORDER BY query")] == before


def test_opening_a_v1_0_13_database_upgrades_it_and_keeps_its_cache(tmp_path) -> None:
    """The real upgrade path: a file on disk with the old table, opened by the real constructor."""
    path = tmp_path / "wizard.db"
    old = sqlite3.connect(path)
    old.execute(
        "CREATE TABLE semantic_cache (query TEXT PRIMARY KEY, schema_hash TEXT, columns TEXT, code TEXT, embedding BLOB)"
    )
    old.execute("CREATE INDEX idx_semantic_cache_schema ON semantic_cache(schema_hash)")
    old.execute("INSERT INTO semantic_cache VALUES ('kept', 'h', '[\"A\"]', 'print(1)', NULL)")
    old.commit()
    old.close()

    upgraded = DatabaseManager(str(path))

    with upgraded._read() as conn:
        key = sorted(row["name"] for row in conn.execute("PRAGMA table_info(semantic_cache)") if row["pk"])
        assert key == ["query", "schema_hash"]
        assert conn.execute("SELECT code FROM semantic_cache WHERE query = 'kept'").fetchone()[0] == "print(1)"
        assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'idx_semantic_cache_schema'").fetchone()
    upgraded.close()


def test_a_fresh_database_is_created_with_the_new_key() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(SEMANTIC_CACHE_TABLE)
    assert _key(conn) == ["query", "schema_hash"]
    DatabaseManager._rekey_semantic_cache(conn)  # already right: no rebuild
    assert _key(conn) == ["query", "schema_hash"]


def test_answer_columns_are_added_to_an_existing_database(tmp_path) -> None:
    path = tmp_path / "answer-cache.db"
    old = sqlite3.connect(path)
    old.execute(
        "CREATE TABLE semantic_cache (query TEXT NOT NULL, schema_hash TEXT NOT NULL, columns TEXT, code TEXT, embedding BLOB, PRIMARY KEY(query, schema_hash))"
    )
    old.execute("INSERT INTO semantic_cache VALUES ('saved', 'A', '[\"A\"]', 'print(1)', NULL)")
    old.commit()
    old.close()

    upgraded = DatabaseManager(str(path))
    try:
        with upgraded._read() as conn:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(semantic_cache)")}
            assert {"answer", "output_hash"} <= columns
            row = conn.execute("SELECT code, answer, output_hash FROM semantic_cache WHERE query='saved'").fetchone()
            assert tuple(row) == ("print(1)", None, None)
    finally:
        upgraded.close()
