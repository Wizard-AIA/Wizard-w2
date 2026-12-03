"""Every new session rebuilt matplotlib's font list on its first code run.

The runtime's cache directory is private to the session, so it started empty and the
first `import matplotlib.pyplot` scanned every font: about ten seconds on macOS,
added to the first question of every chat.

The first fix had the backend write into that directory. Model code can write there
too, and on Windows a planted link or junction redirected the backend's write.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest

from src.core.security.sandbox import SpawnPlan
from src.core.tools import host_runtime
from src.core.tools.daemon import render_daemon
from src.core.tools.host_runtime import HostSession, _stage_plot_cache


matplotlib = pytest.importorskip("matplotlib")
pytest.importorskip("matplotlib.font_manager")  # makes sure the backend's own list exists


def _font_lists(directory: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in directory.glob("fontlist-*.json")}


def _backend_lists() -> dict[str, bytes]:
    lists = _font_lists(Path(matplotlib.get_cachedir()))
    assert lists
    return lists


def _daemon(font_lists: Path) -> dict:
    namespace: dict = {"__name__": "daemon_under_test"}
    exec(compile(render_daemon(font_lists=str(font_lists)), "<daemon>", "exec"), namespace)
    return namespace


def test_the_runtime_copies_the_staged_list_into_its_own_cache(tmp_path: Path, monkeypatch) -> None:
    staged = tmp_path / "staged"
    staged.mkdir()
    _stage_plot_cache(staged)
    monkeypatch.setenv("MPLCONFIGDIR", str(tmp_path / "cache"))

    _daemon(staged)["seed_plot_cache"]()

    assert _font_lists(staged) == _backend_lists()
    assert _font_lists(tmp_path / "cache") == _backend_lists()


def test_a_list_the_runtime_already_has_is_left_alone(tmp_path: Path, monkeypatch) -> None:
    staged = tmp_path / "staged"
    staged.mkdir()
    _stage_plot_cache(staged)
    name = next(iter(_backend_lists()))
    (tmp_path / name).write_bytes(b"kept")
    monkeypatch.setenv("MPLCONFIGDIR", str(tmp_path))

    _daemon(staged)["seed_plot_cache"]()

    assert (tmp_path / name).read_bytes() == b"kept"


def test_the_backend_never_writes_the_model_writable_cache(tmp_path: Path, monkeypatch) -> None:
    cache = tmp_path / ".cache"
    seen: dict = {}
    monkeypatch.setattr(
        host_runtime,
        "plan_spawn",
        lambda policy, argv, workspace: SpawnPlan(argv=argv, env={"MPLCONFIGDIR": str(cache)}, mechanism="none"),
    )
    # The default suite spawns nothing; the real child is covered in tests/sandbox.
    monkeypatch.setattr(host_runtime.subprocess, "Popen", lambda *args, **kwargs: SimpleNamespace(pid=0))
    monkeypatch.setattr(
        HostSession,
        "_wait_ready",
        lambda self: bool(seen.update(lists=_font_lists(self._artifact_dir), folder=self._artifact_dir)) or True,
    )

    HostSession("plot-cache", tmp_path).start()

    assert not cache.exists()
    assert seen["lists"] == _backend_lists()
    assert tmp_path not in seen["folder"].parents
