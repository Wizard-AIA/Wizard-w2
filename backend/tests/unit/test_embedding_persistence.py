from __future__ import annotations

import numpy as np

from src.core.database import DatabaseManager
from src.core.embeddings import EmbeddingService, embedding_service


def test_feedback_persists_the_encoder_id_with_its_vector(tmp_path) -> None:
    manager = DatabaseManager(str(tmp_path / "feedback.sqlite"))
    vector = np.ones(768, dtype=np.float32)

    manager.save_feedback("Revenue by region", "print(1)", vector)

    feedback = manager.get_feedbacks()[0]
    assert feedback["encoder_id"] == embedding_service.encoder_id
    np.testing.assert_array_equal(feedback["embedding"], vector)
    manager.close()


def test_vec_table_creation_uses_the_active_vector_width() -> None:
    class Rows:
        def __init__(self, rows=()):
            self.rows = rows

        def fetchall(self):
            return self.rows

        def fetchone(self):
            return self.rows[0] if self.rows else None

    class RecordingConnection:
        def __init__(self):
            self.statements = []

        def execute(self, sql, _params=()):
            self.statements.append(sql)
            if sql.startswith("PRAGMA table_info"):
                return Rows()
            return Rows()

    manager = DatabaseManager.__new__(DatabaseManager)
    manager._has_vec = True
    connection = RecordingConnection()

    manager._ensure_vec_tables(connection, dim=3072)

    create_statements = [sql for sql in connection.statements if sql.startswith("CREATE VIRTUAL TABLE")]
    assert len(create_statements) == 3
    assert all("float[3072]" in sql for sql in create_statements)


def test_vec_tables_with_a_stale_width_are_recreated() -> None:
    class Rows:
        def __init__(self, rows=()):
            self.rows = rows

        def fetchall(self):
            return self.rows

        def fetchone(self):
            return self.rows[0] if self.rows else None

    class RecordingConnection:
        def __init__(self):
            self.statements = []

        def execute(self, sql, _params=()):
            self.statements.append(sql)
            if sql.startswith("PRAGMA table_info"):
                return Rows([{"name": "encoder_id"}, {"name": "policy_scope"}])
            if sql.startswith("SELECT sql FROM sqlite_master"):
                return Rows([{"sql": "CREATE VIRTUAL TABLE vec0(embedding float[384])"}])
            return Rows()

    manager = DatabaseManager.__new__(DatabaseManager)
    manager._has_vec = True
    connection = RecordingConnection()

    manager._ensure_vec_tables(connection, dim=768)

    drop_statements = [sql for sql in connection.statements if sql.startswith("DROP TABLE")]
    create_statements = [sql for sql in connection.statements if sql.startswith("CREATE VIRTUAL TABLE")]
    assert len(drop_statements) == 3
    assert len(create_statements) == 3
    assert all("float[768]" in sql for sql in create_statements)


def test_startup_does_not_drop_an_index_built_at_another_width() -> None:
    class Rows:
        def __init__(self, rows=()):
            self.rows = rows

        def fetchall(self):
            return self.rows

        def fetchone(self):
            return self.rows[0] if self.rows else None

    class RecordingConnection:
        def __init__(self):
            self.statements = []

        def execute(self, sql, _params=()):
            self.statements.append(sql)
            if sql.startswith("PRAGMA table_info"):
                return Rows([{"name": "encoder_id"}, {"name": "policy_scope"}])
            if sql.startswith("SELECT sql FROM sqlite_master"):
                return Rows([{"sql": "CREATE VIRTUAL TABLE vec0(embedding float[768])"}])
            return Rows()

    manager = DatabaseManager.__new__(DatabaseManager)
    manager._has_vec = True
    connection = RecordingConnection()

    manager._ensure_vec_tables(connection)

    assert not [sql for sql in connection.statements if sql.startswith("DROP TABLE")]


def test_ranking_loads_the_encoder_before_deciding_it_is_not_semantic(monkeypatch) -> None:
    service = EmbeddingService(use_fallback=True)

    def load_then_encode(text: str) -> np.ndarray:
        service._model = object()
        return np.array([1.0, 0.0] if text in ("automobile", "car") else [0.0, 1.0], dtype=np.float32)

    monkeypatch.setattr(service, "encode", load_then_encode)
    monkeypatch.setattr(service, "encode_many", lambda texts: [load_then_encode(t) for t in texts])

    # "car" shares no word with "automobile": only the vectors can rank it first.
    ranked = service.rank("automobile", [("banana", None), ("car", None)])

    assert ranked[0][1] == 1
