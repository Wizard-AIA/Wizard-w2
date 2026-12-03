"""What of a run's output a schema-only model destination may see.

Summaries go, rows do not. Layout cannot tell a grouped total from a table of
rows, so the output is compared with the loaded data instead:

* a line holding two cells of one data row, one of them unique, is a row;
* five or more unique cells of one column are a column dump;
* values of identifier, contact, person-name and free-text columns are masked;
* an error keeps its type, line number and any column or code name it mentions.

Best effort, not anonymisation: values the code transformed or derived are not
recognised, and an aggregate can still imply something about a person.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

import numpy as np
import pandas as pd


WITHHELD = "[Row-level output withheld under schema-only policy.]"
MASK = "<redacted>"

#: Output past this is cut before any model sees it, so it is not scanned either.
_MAX_CHARS = 20_000
#: Distinct values of one sensitive column that are searched for inside sentences.
_MAX_SEARCHED = 50_000
_DUMP = 5

_PERSONAL = re.compile(
    r"(?:^|_)(e_?mail|phone|mobile|address|street|ssn|social_security|passport|iban|password|secret|token|"
    r"notes?|comments?|free_?text|message|memo|review_text|feedback)(?:$|_)"
)
_PERSON_NAME = re.compile(
    r"^(name|surname|(full|first|last|customer|client|patient|employee|user|contact|member|student)_?name)$"
)
_IDENTIFIER = re.compile(r"(?:^|_)(id|uuid|guid)$")
_EMAIL = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
_NUMBER = re.compile(r"(?<![\w.])-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?![\w.])")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?")
_SPLIT = re.compile(r"\s{2,}|[\t|\[\]{}()=;]|,\s|:\s")
_ROW_SERIES = re.compile(r"\bName:\s*[^,\n]+,\s*(?:Length:\s*\d+,\s*)?dtype:\s*object")
#: ``describe()`` rows and labelled statistics are summaries even when a
#: statistic happens to equal a cell.
_STATISTIC = re.compile(r"^\s*(count|unique|top|freq|mean|std|min|max|25%|50%|75%|median|sum|total)\b", re.IGNORECASE)
_EXCEPTION = re.compile(r"^\s*(?:[\w.]+\.)?(\w*(?:Error|Exception|Warning|Interrupt))\b:?\s*(.*)$", re.MULTILINE)


def _normalise(column: object) -> str:
    snake = re.sub(r"(?<=[a-z])(?=[A-Z])", "_", str(column))
    return re.sub(r"[\s\-]+", "_", snake).lower()


def _is_sensitive(name: object, series: pd.Series) -> bool:
    label = _normalise(name)
    if _PERSONAL.search(label) or _PERSON_NAME.match(label) or _IDENTIFIER.search(label):
        return True
    if pd.api.types.is_numeric_dtype(series) or pd.api.types.is_datetime64_any_dtype(series):
        return False
    # Mostly-distinct text is an identifier or prose whatever it is called.
    sample = series.head(5_000).dropna()
    return len(sample) > 20 and sample.astype(str).nunique() > len(sample) * 0.5


def _cells(line: str) -> set[str]:
    """Strings in ``line`` that could each be one printed cell."""
    found: set[str] = set()
    for chunk in _SPLIT.split(line):
        words = chunk.split()
        for size in range(1, 5):
            for start in range(len(words) - size + 1):
                found.add(" ".join(words[start : start + size]).strip("'\".,"))
        found.add(chunk.strip().strip("'\".,"))
    found.discard("")
    return found


def _keys(series: pd.Series, cells: set[str]) -> tuple[pd.Series, dict[object, str]]:
    """The column in comparable form, and which cell each comparable value came from."""
    wanted: dict[object, str] = {}
    if pd.api.types.is_bool_dtype(series):
        return series, wanted
    if pd.api.types.is_numeric_dtype(series):
        for cell in cells:
            if _NUMBER.fullmatch(cell):
                wanted[round(float(cell.replace(",", "")), 6)] = cell
        return series.astype("float64").round(6), wanted
    if pd.api.types.is_datetime64_any_dtype(series):
        for cell in cells:
            if _DATE.fullmatch(cell):
                stamp = pd.to_datetime(cell, errors="coerce")
                if not pd.isna(stamp):
                    wanted[stamp] = cell
        return series.dt.tz_localize(None) if getattr(series.dt, "tz", None) else series, wanted
    return series, {cell: cell for cell in cells}


def _identifies(cell: str) -> bool:
    """Whether a unique cell says which row it is. A small count never does."""
    if _NUMBER.fullmatch(cell):
        return abs(float(cell.replace(",", ""))) >= 100 or "." in cell
    return len(cell) >= 3


class _Matches:
    """Where the output's cells occur in the loaded frames."""

    def __init__(self, frames: list[pd.DataFrame], lines: list[str]) -> None:
        self.per_line = [
            _cells(line) | {n.replace(",", "") for n in _NUMBER.findall(line)} | set(_NUMBER.findall(line))
            for line in lines
        ]
        everything: set[str] = set().union(*self.per_line) if self.per_line else set()
        #: (frame, column) -> cell -> row positions, only for cells unique in that column.
        self.unique: dict[tuple[int, int], dict[str, int]] = {}
        #: (frame, column) -> the comparable column and cell lookup, for checking a given row.
        self.columns: dict[tuple[int, int], tuple[np.ndarray, dict[object, str]]] = {}
        for f, frame in enumerate(frames):
            for c in range(frame.shape[1]):
                series = frame.iloc[:, c]
                try:
                    keyed, wanted = _keys(series, everything)
                    if not wanted:
                        continue
                    mask = keyed.isin(list(wanted)).to_numpy(dtype=bool, na_value=False)
                    if not mask.any():
                        continue
                    positions = np.flatnonzero(mask)
                    values = keyed.iloc[positions]
                    once = ~values.duplicated(keep=False).to_numpy()
                    self.columns[f, c] = (keyed.to_numpy(), wanted)
                    self.unique[f, c] = {
                        wanted[value]: int(position)
                        for value, position in zip(values[once], positions[once], strict=True)
                        if value in wanted and _identifies(wanted[value])
                    }
                except (TypeError, ValueError, OverflowError):
                    continue

    def holds(self, frame: int, column: int, row: int, cells: set[str]) -> bool:
        entry = self.columns.get((frame, column))
        if entry is None:
            return False
        values, wanted = entry
        try:
            return wanted.get(values[row]) in cells
        except TypeError:
            return False


def _row_lines(lines: list[str], matches: _Matches, frames: list[pd.DataFrame]) -> set[int]:
    dropped: set[int] = set()
    dumped: dict[tuple[int, int], dict[str, set[int]]] = {}
    labelled: dict[tuple[int, int], list[int]] = {}
    for number, line in enumerate(lines):
        cells = matches.per_line[number]
        for f, frame in enumerate(frames):
            names = {str(column): c for c, column in enumerate(frame.columns)}
            # `{'a': 1, 'b': 2}`: a serialised record, whether or not it is in the data.
            if sum(f"'{name}':" in line or f'"{name}":' in line for name in names) >= 2:
                dropped.add(number)
            # `column   value`, one per line: one row printed as a Series.
            parts = line.split(None, 1)
            if len(parts) == 2 and parts[0] in names:
                value = parts[1].strip()
                column = names[parts[0]]
                for row_cell, row in matches.unique.get((f, column), {}).items():
                    if row_cell == value:
                        labelled.setdefault((f, row), []).append(number)
        if _STATISTIC.match(line):
            continue
        for (f, c), unique in matches.unique.items():
            for cell in cells & unique.keys():
                dumped.setdefault((f, c), {}).setdefault(cell, set()).add(number)
                row = unique[cell]
                if any(
                    other != c and matches.holds(f, other, row, cells - {cell}) for other in range(frames[f].shape[1])
                ):
                    dropped.add(number)
    for seen in dumped.values():
        if len(seen) >= _DUMP:
            dropped.update(*seen.values())
    # Two labelled cells of a row can be coincidence; naming any identifier of it is not needed for three.
    for numbers in labelled.values():
        if len(numbers) >= 3:
            dropped.update(numbers)
    return dropped


def _sensitive_hits(frames: list[pd.DataFrame], matches: _Matches, source: str) -> set[str]:
    """Values of sensitive columns that appear in ``source``, however they are laid out."""
    flat = " ".join(source.split()).lower()
    everything: set[str] = set().union(*matches.per_line) if matches.per_line else set()
    hits: set[str] = set()
    for f, frame in enumerate(frames):
        for c, name in enumerate(frame.columns):
            series = frame.iloc[:, c]
            if not _is_sensitive(name, series):
                continue
            if pd.api.types.is_numeric_dtype(series):
                entry = matches.columns.get((f, c))
                if entry is not None:
                    values, wanted = entry
                    present = set(wanted).intersection(pd.unique(values[pd.notna(values)]).tolist())
                    # A short number is as likely a count as an identifier.
                    hits.update(wanted[v] for v in present if len(wanted[v].replace(",", "").split(".")[0]) >= 4)
                continue
            entry = matches.columns.get((f, c))
            if entry is not None:
                values, wanted = entry
                hits.update(
                    set(wanted.values()).intersection(everything & set(map(str, pd.unique(values)[:_MAX_SEARCHED])))
                )
            # Prose and names inside a sentence are not a cell of their own.
            for value in pd.unique(series.dropna())[:_MAX_SEARCHED]:
                text = " ".join(str(value).split())
                if len(text) >= 3 and text.lower() in flat:
                    hits.add(text)
    return {hit for hit in hits if len(hit) >= 3}


def _safe_error(source: str, frames: list[pd.DataFrame]) -> str:
    found = _EXCEPTION.findall(source)
    kind, message = found[-1] if found else ("ExecutionError", "")
    details: list[str] = []
    numbers = re.findall(r"\bline (\d+)", source)
    if numbers:
        details.append(f"line {numbers[-1]}")
    # A missing column or an undefined name is about the code, not the data.
    key = re.fullmatch(r"['\"]([^'\"\n]{1,80})['\"]", message.strip())
    if kind == "KeyError" and key:
        if not any(frame.iloc[:, c].astype(str).eq(key[1]).any() for frame in frames for c in range(frame.shape[1])):
            details.append(f"missing key '{key[1]}'")
    elif kind == "NameError" and (undefined := re.search(r"name '(\w+)' is not defined", message)):
        details.append(f"name '{undefined[1]}' is not defined")
    elif kind in {"AttributeError", "ModuleNotFoundError", "ImportError"}:
        attribute = re.search(r"(?:no attribute|No module named|cannot import name) '([\w.]+)'", message)
        if attribute:
            details.append(f"unknown '{attribute[1]}'")
    mentioned = sorted(
        {
            str(column)
            for frame in frames
            for column in frame.columns
            if re.search(rf"(?<!\w){re.escape(str(column))}(?!\w)", message)
        }
    )
    if mentioned:
        details.append("columns mentioned: " + ", ".join(mentioned[:8]))
    suffix = f" ({'; '.join(details)})" if details else ""
    return f"{kind}: message withheld under schema-only policy{suffix}."


def model_safe_execution_output(
    text: str | None,
    frames: Iterable[pd.DataFrame] = (),
    *,
    error: bool = False,
) -> str:
    """``text`` as a schema-only model destination may see it."""
    source = (text or "")[:_MAX_CHARS]
    if not source.strip():
        return source
    loaded = [frame for frame in frames if isinstance(frame, pd.DataFrame)]
    if error or "Traceback (most recent call last):" in source:
        return _safe_error(source, loaded)
    if _ROW_SERIES.search(source):
        return WITHHELD

    lines = source.splitlines()
    matches = _Matches(loaded, lines)
    dropped = _row_lines(lines, matches, loaded)
    kept = "\n".join(line for number, line in enumerate(lines) if number not in dropped)

    for value in sorted(_sensitive_hits(loaded, matches, kept), key=len, reverse=True):
        pattern = r"(?<![\w.])" + r"\s+".join(map(re.escape, value.split())) + r"(?!\w|\.\d)"
        kept = re.sub(pattern, MASK, kept, flags=re.IGNORECASE)
    kept = _EMAIL.sub(MASK, kept)

    if not kept.strip():
        return WITHHELD
    if dropped:
        kept += f"\n[{len(dropped)} row-level line(s) withheld under schema-only policy.]"
    return kept


__all__ = ["MASK", "WITHHELD", "model_safe_execution_output"]
