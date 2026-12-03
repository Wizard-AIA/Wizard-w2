from __future__ import annotations

from pathlib import Path

from src.core.security.code_guard import CodeGuard


def test_guard_blocks_writes_through_symlink_and_symlink_creation(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    link = workspace / "escape.csv"
    link.symlink_to(outside / "escape.csv")

    through_existing_link = CodeGuard.scan(
        f"open({str(link)!r}, 'w')",
        extra_roots=(str(workspace),),
    )
    assert not through_existing_link.ok
    assert through_existing_link.paths == [str(link)]

    symlink_creation = CodeGuard.scan(
        f"import posix\nposix.symlink({str(outside)!r}, {str(workspace / 'link')!r})",
        extra_roots=(str(workspace),),
    )
    assert not symlink_creation.ok
    assert "posix" in symlink_creation.reason
