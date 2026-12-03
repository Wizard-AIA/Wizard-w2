"""Adaptive data understanding -- PLAN.md Layer 2.

Built on `CatalogEngine`'s per-column profile and `StatisticalToolkit`'s correlation primitive;
this module adds table-level structure those don't: grain, join-key consistency across tables,
temporal coverage and target leakage. Each detector is a single pass over already-profiled
columns, so `understand()` costs no LLM round trip and is safe to run before the first prompt of
a turn -- see `orchestrator._ensure_understanding`, its only caller.

Adaptive, not wholesale: join-key checks only run with more than one table loaded; leakage and
temporal checks only run when a target or time column is actually given, since guessing one from
column names would be exactly the kind of fabricated certainty PLAN.md rules out.
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from src.core.tools.catalog import CatalogEngine
from src.core.tools.stats import StatisticalToolkit


#: Column-name fragments that make a column a grain candidate when no column is fully unique.
_IDENTIFIER_HINTS = ("id", "uuid", "guid", "key", "code")

#: Analytical types for which a correlation-with-target scan is worth its cost.
LEAKAGE_TYPES = frozenset({"predictive", "model_based", "hypothesis_test", "inferential"})

#: Analytical types for which temporal coverage is worth reporting.
TEMPORAL_TYPES = frozenset({"forecasting", "longitudinal", "cohort"})


def candidate_identifiers(df: pd.DataFrame) -> list[str]:
    """Columns whose values are unique and non-null across every row -- primary-key candidates."""
    rows = len(df)
    if rows == 0:
        return []
    candidates = []
    for column in df.columns:
        try:
            if df[column].notna().all() and df[column].nunique(dropna=False) == rows:
                candidates.append(str(column))
        except TypeError:
            continue
    return candidates


def infer_grain(df: pd.DataFrame) -> dict[str, Any]:
    """What one row represents, and whether the table actually delivers it.

    A frame with no fully-unique column but a name-hinted identifier that repeats is "mixed
    grain" -- the table's own naming claims a per-id record but rows for the same id recur, which
    silently changes what a `groupby` or a `sum` over it means.
    """
    identifiers = candidate_identifiers(df)
    if identifiers:
        return {"grain": "single_column", "columns": identifiers, "mixed": False}

    hinted = [str(c) for c in df.columns if any(hint in str(c).lower() for hint in _IDENTIFIER_HINTS)]
    duplicated = {column: int(df[column].duplicated().sum()) for column in hinted if df[column].duplicated().any()}
    if duplicated:
        return {"grain": "mixed", "columns": list(duplicated), "duplicate_counts": duplicated, "mixed": True}

    unique_rows = int(df.drop_duplicates().shape[0])
    return {"grain": "row" if unique_rows == len(df) else "mixed", "columns": [], "mixed": unique_rows != len(df)}


def exact_duplicates(tables: dict[str, pd.DataFrame]) -> list[dict[str, Any]]:
    """Tables holding rows that repeat in every column.

    Counted for every loaded table, not just the active one: a repeat in any
    table of a join multiplies the totals taken from the others.
    """
    found: list[dict[str, Any]] = []
    for name, frame in tables.items():
        try:
            count = int(frame.duplicated().sum())
        except TypeError:  # a column of lists or dicts cannot be compared
            continue
        if count:
            found.append({"table": str(name), "rows": count})
    return found


def cardinality_profile(df: pd.DataFrame, catalog: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """Per-column uniqueness, reusing the catalog's already-computed unique counts."""
    catalog = catalog or CatalogEngine.analyze(df)
    rows = catalog.get("global_quality", {}).get("rows") or len(df) or 1
    profile: dict[str, dict[str, Any]] = {}
    for column, info in catalog.get("columns", {}).items():
        unique = info.get("quality", {}).get("unique_values", -1)
        ratio = round(unique / rows, 4) if unique >= 0 else None
        profile[column] = {
            "unique_values": unique,
            "unique_ratio": ratio,
            "high_cardinality": bool(ratio is not None and ratio > 0.9 and rows > 20),
        }
    return profile


def _looks_numeric(value: str) -> bool:
    try:
        float(value)
        return True
    except (TypeError, ValueError):
        return False


#: A number written for people: a currency symbol, thousands separators or a percent sign.
_FORMATTED_NUMBER = (
    r"^\s*\(?\s*-?\s*(?:[$€£¥₹]\s*-?\d[\d,]*(?:\.\d+)?|\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?\s*%)\s*\)?\s*$"
)


def type_anomalies(df: pd.DataFrame) -> list[dict[str, Any]]:
    """Text columns holding numbers a plain conversion would lose.

    Either some values look numeric and some do not, or some are formatted
    numbers, which ``to_numeric(errors="coerce")`` turns into missing values
    without a word. A formatted example is reported as its shape, with every
    digit replaced, so no value leaves the data.
    """
    anomalies: list[dict[str, Any]] = []
    for column in df.columns:
        if not (pd.api.types.is_object_dtype(df[column]) or pd.api.types.is_string_dtype(df[column])):
            continue
        values = df[column].dropna().astype(str)
        if values.empty:
            continue
        ratio = float(values.map(_looks_numeric).mean())
        formatted = values[values.str.match(_FORMATTED_NUMBER)]
        if not (0 < ratio < 1 or len(formatted)):
            continue
        entry: dict[str, Any] = {
            "column": str(column),
            "numeric_like_ratio": round(ratio, 4),
            "reason": "some values look numeric and some do not",
        }
        if len(formatted):
            shapes = formatted.head(1_000).str.replace(r"\d", "9", regex=True)
            entry["formatted_ratio"] = round(len(formatted) / len(values), 4)
            entry["formatted_shape"] = str(shapes.mode().iloc[0])
            entry["reason"] = "numbers are stored as formatted text"
        anomalies.append(entry)
    return anomalies


def _anomalies_by_table(df: pd.DataFrame, tables: dict[str, pd.DataFrame]) -> list[dict[str, Any]]:
    """Type problems in every loaded table: the question is often about one that is not active."""
    if len(tables) < 2:
        return type_anomalies(df)
    return [{**entry, "table": str(name)} for name, frame in tables.items() for entry in type_anomalies(frame)]


def candidate_join_keys(tables: dict[str, pd.DataFrame]) -> list[dict[str, str]]:
    """Column pairs across two loaded tables plausible as a join key -- same name on both sides."""
    names = list(tables)
    pairs: list[dict[str, str]] = []
    for i, left_name in enumerate(names):
        for right_name in names[i + 1 :]:
            shared = set(map(str, tables[left_name].columns)) & set(map(str, tables[right_name].columns))
            pairs.extend(
                {"left_table": left_name, "right_table": right_name, "left_column": column, "right_column": column}
                for column in shared
            )
    return pairs


def _normalised_keys(series: pd.Series) -> set[str]:
    """Values as bare digit strings -- "01", "1" and 1 all become "1" -- for spotting a join key
    that only *looks* mismatched because of formatting rather than because it refers to
    different entities.
    """
    stripped = series.dropna().astype(str).str.strip().str.lstrip("0")
    return {value or "0" for value in stripped}


def referential_consistency(left: pd.DataFrame, left_key: str, right: pd.DataFrame, right_key: str) -> dict[str, Any]:
    """Whether two tables' key columns actually line up.

    Catches a dirty join key before a generated merge silently drops rows or explodes them: a raw
    match rate near zero that jumps once values are normalised means the same entities are
    present on both sides, just formatted differently (int vs. zero-padded string, for example).
    """
    left_values = left[left_key].dropna()
    right_values_set = set(right[right_key].dropna())
    raw_overlap = sum(1 for value in left_values if value in right_values_set)
    raw_match_rate = raw_overlap / len(left_values) if len(left_values) else 0.0

    normalised_overlap = len(_normalised_keys(left_values) & _normalised_keys(right[right_key]))
    normalised_match_rate = normalised_overlap / len(left_values) if len(left_values) else 0.0

    dtype_mismatch = str(left[left_key].dtype) != str(right[right_key].dtype)
    dirty = normalised_match_rate > raw_match_rate + 0.2

    return {
        "left_key": left_key,
        "right_key": right_key,
        "raw_match_rate": round(raw_match_rate, 4),
        "normalised_match_rate": round(normalised_match_rate, 4),
        "dtype_mismatch": dtype_mismatch,
        "dirty": dirty,
        "orphaned_left": int(len(left_values) - raw_overlap),
    }


def check_join_keys(tables: dict[str, pd.DataFrame]) -> list[dict[str, Any]]:
    """Referential consistency for every plausible join key shared across the loaded tables."""
    findings = []
    for pair in candidate_join_keys(tables):
        left, right = tables[pair["left_table"]], tables[pair["right_table"]]
        findings.append({**pair, **referential_consistency(left, pair["left_column"], right, pair["right_column"])})
    return findings


def temporal_coverage(df: pd.DataFrame, column: str) -> dict[str, Any]:
    """Date range and density of a time column -- gaps here silently bias a trend or forecast."""
    # utc=True: a column mixing zoned and plain dates raises without it.
    series = pd.to_datetime(df[column], errors="coerce", format="mixed", utc=True).dt.tz_localize(None).dropna()
    if series.empty:
        return {"column": column, "rows": 0}
    return {
        "column": column,
        "rows": int(len(series)),
        "start": series.min().isoformat(),
        "end": series.max().isoformat(),
        "span_days": int((series.max() - series.min()).days),
        "distinct_days": int(series.dt.floor("D").nunique()),
    }


def leakage_indicators(df: pd.DataFrame, target: str, threshold: float = 0.98) -> list[dict[str, Any]]:
    """Features almost perfectly correlated with the target -- often the target itself, restated
    or lightly transformed, rather than a real predictor.
    """
    if target not in df.columns:
        return []
    return [
        {
            "feature": entry["feature"],
            "correlation": entry["correlation"],
            "reason": "near-perfect correlation with the target",
        }
        for entry in StatisticalToolkit.correlation_analysis(df, target)
        if abs(entry["correlation"]) >= threshold
    ]


def resolve_time_column(catalog: dict[str, Any] | None) -> str | None:
    """The one column CatalogEngine already profiled as temporal -- returns `None` when there are
    zero or several, since picking one candidate over another would be exactly the fabricated
    certainty this module's docstring rules out."""
    candidates = [
        name for name, info in ((catalog or {}).get("columns") or {}).items() if info.get("semantic_type") == "temporal"
    ]
    return candidates[0] if len(candidates) == 1 else None


def cache_key(
    table_hashes: tuple[tuple[str, str], ...],
    *,
    target: str | None,
    time_column: str | None,
    analytical_type: str | None,
) -> str:
    """A stable key for one `understand()` call -- Phase 14: caching this across turns is safe
    exactly because `understand()` is a pure function of these inputs. Every loaded table's
    content hash is part of the key, so any dataset change invalidates it for free; the objective
    inputs are included too, so a different target or time column on the same data never collides.
    """
    tables_part = "|".join(f"{name}:{content_hash}" for name, content_hash in sorted(table_hashes))
    return f"{tables_part}::{target or ''}::{time_column or ''}::{analytical_type or ''}"


def understand(
    df: pd.DataFrame,
    *,
    tables: dict[str, pd.DataFrame] | None = None,
    target: str | None = None,
    time_column: str | None = None,
    analytical_type: str | None = None,
    catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The single entry point: always-cheap structural facts, plus objective-driven checks.

    Grain, cardinality and type anomalies run every time -- a single pass over columns already
    profiled by `CatalogEngine`. Join-key checks run whenever more than one table is loaded, since
    that is a structural fact independent of what was asked. Leakage and temporal checks run only
    when a target or time column is actually supplied, and only when `analytical_type` (when
    given) says they are relevant -- never guessed from column names.
    """
    catalog = catalog or CatalogEngine.analyze(df)
    result: dict[str, Any] = {
        "grain": infer_grain(df),
        "exact_duplicates": exact_duplicates(tables or {"df": df}),
        "cardinality": cardinality_profile(df, catalog),
        "type_anomalies": _anomalies_by_table(df, tables or {}),
        "join_keys": [],
        "leakage": [],
        "temporal": None,
    }

    if tables and len(tables) > 1:
        result["join_keys"] = check_join_keys(tables)

    if target and target in df.columns and (analytical_type is None or analytical_type in LEAKAGE_TYPES):
        result["leakage"] = leakage_indicators(df, target)

    if time_column and time_column in df.columns and (analytical_type is None or analytical_type in TEMPORAL_TYPES):
        result["temporal"] = temporal_coverage(df, time_column)

    return result


def render(profile: dict[str, Any]) -> str:
    """Human-readable lines for only the findings worth a person's attention.

    Mirrors `prompts._quality_warnings`: silence when nothing is wrong, rather than restating
    "everything is fine" on top of the schema table already shown.
    """
    lines: list[str] = []

    grain = profile.get("grain") or {}
    if grain.get("mixed") and grain.get("columns"):
        columns = ", ".join(grain["columns"])
        lines.append(f"- Mixed grain: `{columns}` looks like an identifier but repeats across rows.")

    for entry in profile.get("exact_duplicates") or []:
        lines.append(
            f"- Exact duplicates: `{entry['table']}` repeats {entry['rows']:,} row(s) in every column. Drop them "
            "(`drop_duplicates()`) before counting, summing or joining, unless each repeat is a separate real event."
        )

    for entry in profile.get("join_keys") or []:
        if entry.get("dirty"):
            reason = "dtype mismatch" if entry.get("dtype_mismatch") else "formatting mismatch"
            lines.append(
                f"- Dirty join key: `{entry['left_table']}.{entry['left_column']}` vs "
                f"`{entry['right_table']}.{entry['right_column']}` -- raw match rate "
                f"{entry['raw_match_rate']:.0%}, {entry['normalised_match_rate']:.0%} once normalised ({reason})."
            )

    for entry in profile.get("leakage") or []:
        lines.append(
            f"- Possible target leakage: `{entry['feature']}` correlates {entry['correlation']} with the target."
        )

    for entry in profile.get("type_anomalies") or []:
        column = f"{entry['table']}.{entry['column']}" if entry.get("table") else entry["column"]
        if entry.get("formatted_ratio"):
            lines.append(
                f"- `{column}` is text, and {entry['formatted_ratio']:.0%} of it is formatted numbers "
                f"like `{entry['formatted_shape']}`. `pd.to_numeric(errors='coerce')` alone makes those missing: "
                "remove currency symbols, thousands separators and `%` before converting. Do it for every row "
                "with `.astype(str)`; a `dtype == object` check can be False for a text column."
            )
            continue
        lines.append(
            f"- `{column}` mixes numeric-looking and non-numeric values "
            f"({entry['numeric_like_ratio']:.0%} numeric-like)."
        )

    if not lines:
        return ""
    return "\n".join(["Data understanding:", *lines])
