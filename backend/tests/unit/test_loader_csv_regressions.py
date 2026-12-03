"""Regression tests for CSV row accounting and user-visible parse warnings."""

from pathlib import Path

from src.core.ingest.loader import DatasetLoader


def test_load_warns_when_ragged_csv_records_are_skipped(tmp_path: Path) -> None:
    path = tmp_path / "ragged.csv"
    path.write_text("a,b\n1,2\n3,4,5\n6,7\n", encoding="utf-8")

    result = DatasetLoader.load(path)

    assert len(result.df) == 2
    assert any("1" in warning and "malformed" in warning.lower() for warning in result.warnings)


def test_csv_sampling_counts_records_not_physical_lines(tmp_path: Path) -> None:
    path = tmp_path / "multiline.csv"
    # Bytes, not text: Windows text mode would write CRLF, which the loader rightly keeps.
    path.write_bytes(b'a,b\n1,"first line\nsecond line"\n\n2,plain\n\n3,last\n')

    result = DatasetLoader.load(path, max_rows=3)

    assert result.profile.truncated is False
    assert result.profile.original_rows == 3
    assert result.df["a"].tolist() == [1, 2, 3]
    assert result.df["b"].tolist() == ["first line\nsecond line", "plain", "last"]
