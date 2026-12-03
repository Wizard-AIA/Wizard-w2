"""Where settings saved from the UI go, and that the tests never touch the real one."""

from __future__ import annotations

from pathlib import Path

from src.api.routes import meta
from src.config import settings


#: Kept from before the autouse fixture replaces it.
_REAL_ENV_FILE_PATH = meta._env_file_path


def test_the_suite_never_writes_the_developers_env_file() -> None:
    real = [settings.BASE_DIR / ".env", settings.BASE_DIR.parent / ".env"]
    before = {path: path.read_bytes() for path in real if path.is_file()}

    meta._persist_env_file({"EXECUTION_BACKEND": "inprocess"})

    assert meta._env_file_path() not in real
    assert "EXECUTION_BACKEND=inprocess" in meta._env_file_path().read_text()
    assert {path: path.read_bytes() for path in real if path.is_file()} == before


def test_a_missing_env_file_is_created_where_it_will_be_read(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(meta, "_env_file_path", _REAL_ENV_FILE_PATH)
    monkeypatch.setattr(settings, "BASE_DIR", tmp_path / "backend")
    monkeypatch.chdir(tmp_path)

    assert meta._env_file_path() == tmp_path / "backend" / ".env"


def test_an_existing_root_env_file_is_updated_in_place(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(meta, "_env_file_path", _REAL_ENV_FILE_PATH)
    monkeypatch.setattr(settings, "BASE_DIR", tmp_path / "backend")
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("# mine\nTEMPERATURE=0.5\nOTHER=1\n")

    meta._persist_env_file({"TEMPERATURE": "0.2"})

    assert (tmp_path / ".env").read_text() == "# mine\nTEMPERATURE=0.2\nOTHER=1\n"
