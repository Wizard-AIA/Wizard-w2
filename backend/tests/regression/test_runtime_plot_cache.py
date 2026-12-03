"""Every new session rebuilt matplotlib's font list on its first code run.

The runtime's cache directory is private to the session, so it started empty and the
first `import matplotlib.pyplot` scanned every font: about ten seconds on macOS,
added to the first question of every chat.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest

from src.core.security.sandbox import SpawnPlan
from src.core.tools import host_runtime
from src.core.tools.host_runtime import HostSession, _seed_plot_cache


matplotlib = pytest.importorskip("matplotlib")
pytest.importorskip("matplotlib.font_manager")  # makes sure the backend's own list exists


def _font_lists(directory: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in directory.glob("fontlist-*.json")}


def test_the_runtime_cache_starts_with_the_backends_font_list(tmp_path: Path) -> None:
    _seed_plot_cache(str(tmp_path / "cache"))

    expected = _font_lists(Path(matplotlib.get_cachedir()))
    assert expected
    assert _font_lists(tmp_path / "cache") == expected


def test_a_list_the_runtime_already_has_is_left_alone(tmp_path: Path) -> None:
    name = next(iter(_font_lists(Path(matplotlib.get_cachedir()))))
    (tmp_path / name).write_bytes(b"kept")

    _seed_plot_cache(str(tmp_path))

    assert (tmp_path / name).read_bytes() == b"kept"


def test_a_link_planted_by_model_code_is_never_written_through(tmp_path: Path) -> None:
    """The cache is writable from inside the sandbox; the backend writing it is not confined."""
    outside = tmp_path / "outside"
    outside.mkdir()
    name = next(iter(_font_lists(Path(matplotlib.get_cachedir()))))
    linked_dir = tmp_path / "linked-cache"
    linked_file = tmp_path / "cache"
    linked_file.mkdir()
    try:
        linked_dir.symlink_to(outside, target_is_directory=True)
        (linked_file / name).symlink_to(outside / "planted.json")
    except OSError:
        pytest.skip("this host does not allow creating symlinks")

    _seed_plot_cache(str(linked_dir))
    _seed_plot_cache(str(linked_file))

    assert list(outside.iterdir()) == []


def test_starting_a_runtime_seeds_its_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = tmp_path / ".cache"
    monkeypatch.setattr(
        host_runtime,
        "plan_spawn",
        lambda policy, argv, workspace: SpawnPlan(argv=argv, env={"MPLCONFIGDIR": str(cache)}, mechanism="none"),
    )
    # The default suite spawns nothing; the real child is covered in tests/sandbox.
    monkeypatch.setattr(host_runtime.subprocess, "Popen", lambda *args, **kwargs: SimpleNamespace(pid=0))
    monkeypatch.setattr(HostSession, "_wait_ready", lambda self: True)

    HostSession("plot-cache", tmp_path).start()

    assert _font_lists(cache) == _font_lists(Path(matplotlib.get_cachedir()))
