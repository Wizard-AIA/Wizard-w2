"""Unit + negative tests for multi-format ingestion."""

from __future__ import annotations

import io
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from src.core.ingest.loader import (
    DatasetLoader,
    EmptyDatasetError,
    UnsupportedFormatError,
    categorize_low_cardinality,
    downcast_numeric,
    json_safe_records,
    normalize_currency_columns,
    normalize_date_columns,
    normalize_number_columns,
    safe_write_feather,
    sanitize_columns,
    write_as_named,
)


# --------------------------------------------------------------------------- #
# Column sanitisation
# --------------------------------------------------------------------------- #
def test_sanitize_produces_code_safe_names() -> None:
    # Trailing separators are trimmed, so "tip %" collapses to "tip".
    columns, renamed = sanitize_columns(["Total Bill", "tip %", "day-of-week"])
    assert columns == ["Total_Bill", "tip", "day_of_week"]
    assert renamed["Total Bill"] == "Total_Bill"
    assert all(name.isidentifier() for name in columns)


def test_sanitize_deduplicates_collisions() -> None:
    """Regression: punctuation stripping used to map distinct names onto one.

    `a-b` and `a.b` both reduced to `ab`, producing a frame with duplicate
    column labels that later broke Feather writes and made selection ambiguous.
    """
    columns, _ = sanitize_columns(["a-b", "a.b", "a b"])
    assert len(set(columns)) == 3, f"expected unique names, got {columns}"


def test_sanitize_handles_many_collisions() -> None:
    columns, _ = sanitize_columns(["x!", "x@", "x#", "x$"])
    assert len(set(columns)) == 4


def test_sanitize_replaces_empty_and_numeric_leading_names() -> None:
    columns, _ = sanitize_columns(["", "  ", "2024", "!!!"])
    assert all(name.isidentifier() for name in columns)
    assert len(set(columns)) == 4


def test_sanitize_reports_only_changed_names() -> None:
    columns, renamed = sanitize_columns(["clean", "not clean"])
    assert columns[0] == "clean"
    assert "clean" not in renamed
    assert "not clean" in renamed


# --------------------------------------------------------------------------- #
# Format support
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("name", ["a.csv", "a.tsv", "a.xlsx", "a.json", "a.parquet", "a.feather", "A.CSV"])
def test_supported_extensions(name: str) -> None:
    assert DatasetLoader.is_supported(name)


@pytest.mark.parametrize("name", ["a.exe", "a.pdf", "a", "a.csv.exe", "a.docx"])
def test_unsupported_extensions(name: str) -> None:
    assert not DatasetLoader.is_supported(name)


def test_load_csv(tmp_path: Path, simple_df: pd.DataFrame) -> None:
    path = tmp_path / "data.csv"
    simple_df.to_csv(path, index=False)

    result = DatasetLoader.load(path)
    assert len(result.df) == 5
    assert result.source_format == "csv"
    assert list(result.df.columns) == ["A", "B", "C"]


def test_load_applies_safe_deterministic_type_cleanup(tmp_path: Path) -> None:
    path = tmp_path / "sales.csv"
    path.write_text(
        'quantity,order_date,revenue\n"1,250",13/11/2026,"$1,250.50"\n42,2026-11-14,unknown\n',
        encoding="utf-8",
    )

    result = DatasetLoader.load(path)
    assert result.df["quantity"].tolist() == [1250, 42]
    assert result.df["order_date"].dt.strftime("%Y-%m-%d").tolist() == ["2026-11-13", "2026-11-14"]
    assert result.df["revenue"].tolist() == ["$1,250.50", "unknown"]


def test_load_semicolon_delimited(tmp_path: Path) -> None:
    path = tmp_path / "data.csv"
    path.write_text("a;b;c\n1;2;3\n4;5;6\n", encoding="utf-8")

    result = DatasetLoader.load(path)
    assert list(result.df.columns) == ["a", "b", "c"]
    assert len(result.df) == 2


def test_load_tab_delimited(tmp_path: Path) -> None:
    path = tmp_path / "data.tsv"
    path.write_text("a\tb\n1\t2\n3\t4\n", encoding="utf-8")

    result = DatasetLoader.load(path)
    assert list(result.df.columns) == ["a", "b"]


def test_load_parquet(tmp_path: Path, simple_df: pd.DataFrame) -> None:
    path = tmp_path / "data.parquet"
    simple_df.to_parquet(path)

    result = DatasetLoader.load(path)
    assert len(result.df) == 5
    assert result.source_format == "parquet"


def test_load_json_array(tmp_path: Path) -> None:
    path = tmp_path / "data.json"
    path.write_text(json.dumps([{"a": 1, "b": 2}, {"a": 3, "b": 4}]), encoding="utf-8")

    result = DatasetLoader.load(path)
    assert len(result.df) == 2


def test_load_json_object_with_records_key(tmp_path: Path) -> None:
    path = tmp_path / "data.json"
    path.write_text(json.dumps({"meta": "x", "records": [{"a": 1}, {"a": 2}]}), encoding="utf-8")

    result = DatasetLoader.load(path)
    assert len(result.df) == 2


def test_load_json_nested_payload_is_normalised(tmp_path: Path) -> None:
    """A payload pandas cannot read directly falls through to json_normalize."""
    path = tmp_path / "data.json"
    path.write_text(
        json.dumps({"status": "ok", "count": 2, "rows": [{"a": 1, "b": {"c": 2}}, {"a": 3, "b": {"c": 4}}]}),
        encoding="utf-8",
    )

    result = DatasetLoader.load(path)
    assert len(result.df) >= 1


def test_load_ndjson(tmp_path: Path) -> None:
    path = tmp_path / "data.ndjson"
    path.write_text('{"a": 1}\n{"a": 2}\n', encoding="utf-8")

    result = DatasetLoader.load(path)
    assert len(result.df) == 2


def test_large_file_is_sampled_and_reported(tmp_path: Path) -> None:
    path = tmp_path / "big.csv"
    pd.DataFrame({"a": range(5000)}).to_csv(path, index=False)

    result = DatasetLoader.load(path, max_rows=500)
    assert result.profile.truncated
    assert len(result.df) <= 500
    assert result.profile.original_rows == 5000
    assert any("sample" in warning.lower() for warning in result.warnings)


def test_fully_empty_columns_are_dropped(tmp_path: Path) -> None:
    path = tmp_path / "data.csv"
    pd.DataFrame({"a": [1, 2], "blank": [None, None]}).to_csv(path, index=False)

    result = DatasetLoader.load(path)
    assert "blank" not in result.df.columns
    assert result.profile.dropped_columns == ["blank"]


# --------------------------------------------------------------------------- #
# Negative paths
# --------------------------------------------------------------------------- #
def test_unsupported_format_raises(tmp_path: Path) -> None:
    path = tmp_path / "data.pdf"
    path.write_bytes(b"%PDF-1.4")

    with pytest.raises(UnsupportedFormatError):
        DatasetLoader.load(path)


def test_header_only_file_raises_empty(tmp_path: Path) -> None:
    path = tmp_path / "data.csv"
    path.write_text("a,b,c\n", encoding="utf-8")

    with pytest.raises(EmptyDatasetError):
        DatasetLoader.load(path)


def test_completely_empty_file_raises(tmp_path: Path) -> None:
    path = tmp_path / "data.csv"
    path.write_text("", encoding="utf-8")

    with pytest.raises((EmptyDatasetError, Exception)):
        DatasetLoader.load(path)


def test_spool_rejects_oversized_upload(tmp_path: Path) -> None:
    stream = io.BytesIO(b"x" * 5000)
    destination = tmp_path / "out.bin"

    with pytest.raises(ValueError, match="too large"):
        DatasetLoader.spool_to_disk(stream, destination, max_bytes=1000)

    # A rejected upload must not leave a partial file behind.
    assert not destination.exists()


def test_spool_writes_within_limit(tmp_path: Path) -> None:
    payload = b"col\n1\n2\n"
    written = DatasetLoader.spool_to_disk(io.BytesIO(payload), tmp_path / "ok.csv", max_bytes=10_000)
    assert written == len(payload)
    assert (tmp_path / "ok.csv").read_bytes() == payload


def test_ragged_rows_do_not_abort_the_load(tmp_path: Path) -> None:
    path = tmp_path / "data.csv"
    path.write_text("a,b\n1,2\n3,4,5,6\n7,8\n", encoding="utf-8")

    result = DatasetLoader.load(path)
    assert len(result.df) >= 2


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def test_downcast_reduces_memory() -> None:
    df = pd.DataFrame({"small": np.array([1, 2, 3], dtype="int64")})
    before = df.memory_usage(deep=True).sum()
    after = downcast_numeric(df.copy()).memory_usage(deep=True).sum()
    assert after <= before


def test_downcast_does_not_lose_float_precision() -> None:
    # float32 cannot represent this exactly; downcasting it would silently
    # corrupt the value, which is worse than the memory it would save.
    lossy_value = 123456789.123456789
    df = pd.DataFrame({"measurement": [lossy_value, 2.5, 3.5]})
    result = downcast_numeric(df.copy())
    assert result["measurement"].dtype == np.float64
    assert result["measurement"].iloc[0] == lossy_value


def test_downcast_skips_currency_named_columns() -> None:
    df = pd.DataFrame({"total_price": np.array([1.5, 2.5, 3.5], dtype="float64")})
    result = downcast_numeric(df.copy())
    assert result["total_price"].dtype == np.float64


def test_normalize_currency_values_preserves_amounts() -> None:
    df = pd.DataFrame({"revenue": ["$125.50", "1,250.75", "(10.00)", ""]})
    result = normalize_currency_columns(df.copy())
    assert result["revenue"].iloc[:3].tolist() == [125.5, 1250.75, -10.0]
    assert pd.isna(result["revenue"].iloc[3])


def test_currency_normalization_keeps_column_when_any_value_is_unparseable() -> None:
    values = ["$125.50", "$126.50", "$127.50", "$128.50", "unknown"]
    df = pd.DataFrame({"revenue": values})
    result = normalize_currency_columns(df.copy())
    assert result["revenue"].tolist() == values


def test_number_normalization_parses_grouped_numbers_and_keeps_invalid_values() -> None:
    df = pd.DataFrame({"quantity": ["1,250", "42"]})
    converted = normalize_number_columns(df.copy())
    assert converted["quantity"].tolist() == [1250, 42]

    mixed = pd.DataFrame({"quantity": ["1,250", "unknown"]})
    preserved = normalize_number_columns(mixed.copy())
    assert preserved["quantity"].tolist() == ["1,250", "unknown"]


def test_number_normalization_preserves_leading_zero_identifiers() -> None:
    df = pd.DataFrame({"postal_code": ["00123", "00456"]})
    result = normalize_number_columns(df.copy())
    assert result["postal_code"].tolist() == ["00123", "00456"]


def test_date_normalization_uses_column_evidence_for_mixed_formats() -> None:
    df = pd.DataFrame({"order_date": ["2026-11-01", "13/11/2026", "01/12/2026"]})
    result = normalize_date_columns(df.copy())
    assert result["order_date"].dt.strftime("%Y-%m-%d").tolist() == [
        "2026-11-01",
        "2026-11-13",
        "2026-12-01",
    ]


def test_utc_stamps_are_read_beside_plain_and_slash_dates() -> None:
    """One column of all three stayed text, and every live model hit "Mixed timezones"."""
    df = pd.DataFrame({"order_date": ["2026-01-01", "13/01/2026", "2026-03-05T10:20:30Z", None]})

    result = normalize_date_columns(df.copy())

    assert result["order_date"].dt.strftime("%Y-%m-%d %H:%M").tolist()[:3] == [
        "2026-01-01 00:00",
        "2026-01-13 00:00",
        "2026-03-05 10:20",
    ]


def test_a_non_utc_offset_is_left_as_written() -> None:
    df = pd.DataFrame({"order_date": ["2026-01-01", "2026-03-05T10:20:30+05:30"]})

    assert normalize_date_columns(df.copy())["order_date"].tolist() == df["order_date"].tolist()


def test_date_normalization_does_not_guess_ambiguous_slash_order() -> None:
    df = pd.DataFrame({"order_date": ["01/11/2026", "02/11/2026"]})
    result = normalize_date_columns(df.copy())
    assert result["order_date"].tolist() == ["01/11/2026", "02/11/2026"]


def test_categorize_low_cardinality_converts_repetitive_columns() -> None:
    df = pd.DataFrame({"kind": ["a", "b"] * 1000})
    converted = categorize_low_cardinality(df.copy())
    assert isinstance(converted["kind"].dtype, pd.CategoricalDtype)


def test_categorize_skips_small_frames() -> None:
    df = pd.DataFrame({"kind": ["a", "b"] * 5})
    converted = categorize_low_cardinality(df.copy())
    assert not isinstance(converted["kind"].dtype, pd.CategoricalDtype)
    assert converted["kind"].dtype == df["kind"].dtype


def test_json_safe_records_strips_non_finite_values(missing_values_df: pd.DataFrame) -> None:
    """Regression: NaN/Inf are not valid JSON and returned a 500 from /preview."""
    records = json_safe_records(missing_values_df)
    serialised = json.dumps(records)  # must not raise
    assert "NaN" not in serialised
    assert "Infinity" not in serialised
    assert records[2]["A"] is None


def test_json_safe_records_handles_datetimes() -> None:
    df = pd.DataFrame({"when": pd.to_datetime(["2024-01-01", "2024-01-02"])})
    records = json_safe_records(df)
    json.dumps(records)
    assert isinstance(records[0]["when"], str)


def test_json_safe_records_on_empty_frame() -> None:
    assert json_safe_records(pd.DataFrame()) == []


def test_safe_write_feather_coerces_mixed_columns(tmp_path: Path) -> None:
    df = pd.DataFrame({"mixed": [1, "two", {"three": 3}]})
    preserved = safe_write_feather(df, tmp_path / "out.feather")
    assert preserved is False
    assert (tmp_path / "out.feather").exists()


def test_safe_write_feather_preserves_clean_frames(tmp_path: Path, simple_df: pd.DataFrame) -> None:
    assert safe_write_feather(simple_df, tmp_path / "out.feather") is True


@pytest.mark.parametrize("sentinel", ["9999-12-31", "0001-01-01"])
def test_a_sentinel_date_neither_crashes_nor_changes(sentinel: str) -> None:
    # Parsed where pandas can hold the year, left as text where it cannot.
    out = normalize_date_columns(pd.DataFrame({"end_date": [sentinel, "2026-01-01"]}))

    assert str(out["end_date"].iloc[0]).split(" ")[0].lstrip("0") == sentinel.lstrip("0")


@pytest.mark.parametrize("values", [["01/02/2026", "03/04/2026"], ["31/01/2026", "01/31/2026"]])
def test_slash_dates_without_one_consistent_order_are_not_guessed(values: list[str]) -> None:
    out = normalize_date_columns(pd.DataFrame({"end_date": values}))

    assert out["end_date"].tolist() == values


def test_blank_dates_stay_missing_in_a_parsed_column() -> None:
    out = normalize_date_columns(pd.DataFrame({"end_date": ["31/01/2026", "", None]}))

    assert out["end_date"].iloc[0] == pd.Timestamp("2026-01-31")
    assert out["end_date"].iloc[1:].isna().all()


def test_signed_currency_in_any_order_is_a_number() -> None:
    out = normalize_currency_columns(pd.DataFrame({"amount": ["$-5", "-$7", "($3)", "$1,200.50"]}))

    assert out["amount"].tolist() == [-5.0, -7.0, -3.0, 1200.5]


@pytest.mark.parametrize("identifier", ["00420", "+14155550100", "12345678901234567890"])
def test_identifier_like_digits_are_not_turned_into_numbers(identifier: str) -> None:
    out = normalize_number_columns(pd.DataFrame({"code": [identifier, "7"]}))

    assert out["code"].tolist() == [identifier, "7"]


@pytest.mark.parametrize(
    ("name", "reader"),
    [
        ("t.csv", pd.read_csv),
        ("t.tsv", lambda path: pd.read_csv(path, sep="\t")),
        ("t.parquet", pd.read_parquet),
        ("t.feather", pd.read_feather),
        ("t.xlsx", pd.read_excel),
        ("t.xls", pd.read_excel),
        ("t.json", pd.read_json),
        ("t.jsonl", lambda path: pd.read_json(path, lines=True)),
        ("sales", pd.read_csv),
    ],
)
def test_a_dataset_written_by_name_opens_as_that_format(tmp_path: Path, name: str, reader) -> None:
    """A .parquet upload was saved as CSV text, so generated code could not open it."""
    frame = pd.DataFrame({"region": ["East", "West"], "revenue": [10.5, 20.0]})

    write_as_named(frame, tmp_path / name)

    pd.testing.assert_frame_equal(reader(tmp_path / name), frame, check_dtype=False)


def test_mixed_columns_still_make_a_parquet_file(tmp_path: Path) -> None:
    write_as_named(pd.DataFrame({"mixed": [1, "two"]}), tmp_path / "m.parquet")

    assert pd.read_parquet(tmp_path / "m.parquet")["mixed"].tolist() == ["1", "two"]


def test_a_session_upload_is_readable_under_its_own_name(session) -> None:
    session.add_dataset("tickets.parquet", pd.DataFrame({"cost": [1.5, 2.5]}))

    assert pd.read_parquet(session.workspace / "tickets.parquet")["cost"].tolist() == [1.5, 2.5]
