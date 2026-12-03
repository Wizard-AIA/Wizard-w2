"""Same-UID process accounting, with no subprocess helper."""

from __future__ import annotations

from pathlib import Path

import pytest

from src.core.security.sandbox.child import _apply_process_limit
from src.core.security.sandbox.processes import _linux_uid_threads, current_uid_processes


def _fake_process(root: Path, pid: int, uid: int, threads: int) -> None:
    process = root / str(pid)
    (process / "task").mkdir(parents=True)
    (process / "status").write_text(
        f"Name:\ttest\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\nThreads:\t{threads}\n", encoding="ascii"
    )
    for tid in range(threads):
        (process / "task" / str(pid * 100 + tid)).mkdir()


def test_linux_rlimit_baseline_counts_threads_for_only_the_real_uid(tmp_path: Path) -> None:
    _fake_process(tmp_path, 10, uid=501, threads=4)
    _fake_process(tmp_path, 11, uid=501, threads=3)
    _fake_process(tmp_path, 12, uid=502, threads=8)
    (tmp_path / "not-a-pid").mkdir()

    assert _linux_uid_threads(501, tmp_path) == 7


def test_linux_process_that_exits_during_count_is_ignored(tmp_path: Path) -> None:
    process = tmp_path / "10"
    process.mkdir()
    assert _linux_uid_threads(501, tmp_path) == 0


def test_linux_process_hidden_by_hidepid_is_skipped_not_fatal(tmp_path: Path, monkeypatch) -> None:
    process = tmp_path / "10"
    process.mkdir()
    (process / "status").write_text("Uid:\t501\t501\t501\t501\nThreads:\t1\n", encoding="ascii")
    real_read_text = Path.read_text

    def inaccessible(path: Path, *args, **kwargs):
        if path == process / "status":
            raise PermissionError("hidden proc entry")
        return real_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", inaccessible)
    _fake_process(tmp_path, 11, uid=501, threads=3)

    # `hidepid` refuses other users' entries; failing the whole count would
    # leave the limit off on every such host.
    assert _linux_uid_threads(501, tmp_path) == 3


def test_unsupported_platform_does_not_claim_a_process_baseline() -> None:
    with pytest.raises(OSError, match="unsupported"):
        current_uid_processes(platform="win32")


def test_child_report_names_the_effective_ceiling_and_baseline_detail(monkeypatch) -> None:
    class FakeResource:
        RLIMIT_NPROC = 6
        RLIM_INFINITY = -1

        @staticmethod
        def getrlimit(_resource):
            return 100, 700

        @staticmethod
        def setrlimit(_resource, limits):
            assert limits == (700, 700)

    monkeypatch.setitem(__import__("sys").modules, "resource", FakeResource)
    enforced, detail = _apply_process_limit(741, "same-user baseline 485 + sandbox allowance 256")

    assert enforced is True
    assert detail == (
        "RLIMIT_NPROC ceiling 700 (requested 741, clamped to the hard limit) "
        "(same-user baseline 485 + sandbox allowance 256)"
    )
