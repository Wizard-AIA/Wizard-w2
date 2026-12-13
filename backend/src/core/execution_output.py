"""What of a run's output a schema-only model destination may see.

Summaries go, rows do not. Layout cannot tell a grouped total from a table of
rows, so the output is compared with the loaded data instead:

* a line holding two cells of one data row, one of them unique, is a row;
* five or more unique cells of one column are a column dump;
* values of identifier, contact, person-name and free-text columns are masked;
* an error keeps its type, line number and any column or code name it mentions.

A small lookup table that another table points at many times over (two
workshops behind hundreds of work orders: `workshop_id`, `workshop_name`)
labels groups rather than records, so its rows pass. A masked value can be given a numbered placeholder instead, which
``restore_placeholders`` swaps back on this machine before the user reads it.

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
#: A lookup table is this small, and referenced at least this often per row.
_LOOKUP_ROWS = 30
_LOOKUP_COLUMNS = 6
_LOOKUP_REFERENCES = 10

_PERSONAL = re.compile(
    r"(?:^|_)(e_?mail|phone|mobile|address|street|ssn|social_security|passport|iban|password|secret|token|"
    r"notes?|comments?|free_?text|message|memo|review_text|feedback)(?:$|_)"
)
_PERSON_NAME = re.compile(
    r"^(name|surname|(full|first|last|customer|client|patient|employee|user|contact|member|student)_?name)$"
)
_IDENTIFIER = re.compile(r"(?:^|_)(id|uuid|guid)$")
#: A table about people is never a lookup table, however small.
_PEOPLE = re.compile(
    r"(?:^|_)(person|people|customer|client|patient|employee|staff|user|contact|member|student|teacher|doctor|"
    r"manager|owner|agent|rep|seller|salesperson|driver|tenant|guest|passenger|donor|applicant|borrower|"
    r"subject|participant|respondent|subscriber|holder|resident|household|account|child|parent|visitor|case)"
    r"s?(?:$|_)"
)
_PLACEHOLDER = re.compile(r"<value_(\d+)>", re.IGNORECASE)
#: The longest a placeholder gets, so a stream holds back no more than this.
_PLACEHOLDER_LENGTH = len("<value_999999>")
_EMAIL = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
# The digit runs are atomic: giving a digit back would leave a digit next, which the
# closing lookahead always rejects, so backtracking cannot change a result, only cost time.
_NUMBER = re.compile(r"(?<![\w.])-?(?:\d{1,3}(?:,\d{3})+|(?>\d+))(?>\.\d+)?(?![\w.])")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?")
_SPLIT = re.compile(r"\s{2,}|[\t|\[\]{}()=;]|,\s|:\s")
# ``\s*`` ahead of ``[^,\n]+`` let both claim the same blanks (quadratic on a run of them);
# the only blanks worth skipping between the colon and the name are ones that end in a newline.
# The name is capped at 1 000 characters: every "Name:" in a long run of them would otherwise scan
# on to the end of the line (quadratic), and no real series name is that long.
_ROW_SERIES = re.compile(r"\bName:(?:\s*\n)?[^,\n]{1,1000},\s*(?:Length:\s*\d+,\s*)?dtype:\s*object")
#: ``describe()`` rows and labelled statistics are summaries even when a
#: statistic happens to equal a cell.
_STATISTIC = re.compile(r"^\s*(count|unique|top|freq|mean|std|min|max|25%|50%|75%|median|sum|total)\b", re.IGNORECASE)
# Leading blanks stop at the line break: ``^\s*`` ran on across blank lines from every line
# start, so a long run of newlines cost seconds.
_EXCEPTION = re.compile(r"^[^\S\n]*(?:[\w.]+\.)?(\w*(?:Error|Exception|Warning|Interrupt))\b:?\s*(.*)$", re.MULTILINE)


def _normalise(column: object) -> str:
    snake = re.sub(r"(?<=[a-z])(?=[A-Z])", "_", str(column))
    return re.sub(r"[\s\-]+", "_", snake).lower()


def _labels(name: object) -> list[str]:
    """Each level of a column label: a MultiIndex column is a tuple of them."""
    return [_normalise(part) for part in (name if isinstance(name, tuple) else (name,))]


def _is_sensitive(name: object, series: pd.Series) -> bool:
    if any(
        _PERSONAL.search(label) or _PERSON_NAME.match(label) or _IDENTIFIER.search(label) for label in _labels(name)
    ):
        return True
    if pd.api.types.is_numeric_dtype(series) or pd.api.types.is_datetime64_any_dtype(series):
        return False
    # Mostly-distinct text is an identifier or prose whatever it is called.
    sample = series.head(5_000).dropna()
    return len(sample) > 20 and sample.astype(str).nunique() > len(sample) * 0.5


def _lookups(frames: list[pd.DataFrame]) -> dict[int, str]:
    """Which frames are lookup tables, and the key column each is referenced by."""
    found: dict[int, str] = {}
    for f, frame in enumerate(frames):
        if not 0 < len(frame) <= _LOOKUP_ROWS or frame.shape[1] > _LOOKUP_COLUMNS or not frame.columns.is_unique:
            continue
        labels = [label for name in frame.columns for label in _labels(name)]
        if any(_PERSONAL.search(label) or _PERSON_NAME.match(label) or _PEOPLE.search(label) for label in labels):
            continue
        # A number or a date describes one record; reference data is text.
        text = [
            name
            for name in frame.columns
            if not pd.api.types.is_numeric_dtype(frame[name]) and not pd.api.types.is_datetime64_any_dtype(frame[name])
        ]
        for name in frame.columns:
            key = frame[name]
            # The table has to name the thing its key counts: `workshop_id`
            # beside `workshop` or `workshop_name`. A bare `id` names nothing.
            thing = re.fullmatch(r"(.+)_(?:id|uuid|guid|code|key)", _normalise(name))
            if not thing or key.isna().any() or not key.is_unique:
                continue
            namings = {thing[1], *(f"{thing[1]}_{suffix}" for suffix in ("name", "label", "title", "type"))}
            if not namings & {_normalise(other) for other in text if other != name}:
                continue
            if any(other != name and other not in text for other in frame.columns):
                continue
            if any(_is_sensitive(other, frame[other]) for other in frame.columns if other != name):
                continue
            for g, other_frame in enumerate(frames):
                if g == f or len(other_frame) < _LOOKUP_REFERENCES * len(frame) or name not in other_frame.columns:
                    continue
                references = other_frame.iloc[:, list(other_frame.columns).index(name)]
                if references.isin(key).mean() >= 0.9:
                    found[f] = str(name)
            if f in found:
                break
    return found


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


def _row_lines(lines: list[str], matches: _Matches, frames: list[pd.DataFrame], lookups: dict[int, str]) -> set[int]:
    dropped: set[int] = set()
    dumped: dict[tuple[int, int], dict[str, set[int]]] = {}
    labelled: dict[tuple[int, int], list[int]] = {}
    for number, line in enumerate(lines):
        cells = matches.per_line[number]
        for f, frame in enumerate(frames):
            if f in lookups:
                continue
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
            if f in lookups:
                continue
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


def _sensitive_hits(frames: list[pd.DataFrame], matches: _Matches, source: str, lookups: dict[int, str]) -> set[str]:
    """Values of sensitive columns that appear in ``source``, however they are laid out."""
    flat = " ".join(source.split()).lower()
    everything: set[str] = set().union(*matches.per_line) if matches.per_line else set()
    hits: set[str] = set()
    for f, frame in enumerate(frames):
        for c, name in enumerate(frame.columns):
            series = frame.iloc[:, c]
            # A lookup key names a group wherever it appears.
            if str(name) in lookups.values() or not _is_sensitive(name, series):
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


#: Messages worth explaining: what the library said, and what to tell the model.
#: Only these constant sentences leave; nothing from the message itself does.
_HINTS = tuple(
    (re.compile(pattern), hint)
    for pattern, hint in (
        (r"could not convert string to float", "a column holds non-numeric text; clean it before converting"),
        (r"Mixed timezones", "pass utc=True to pd.to_datetime, then .dt.tz_localize(None)"),
        (
            r"doesn't match format|does not match format|unconverted data remains|Unknown (?:datetime )?string format",
            "dates are in mixed formats; use pd.to_datetime(..., format='mixed', errors='coerce', utc=True)",
        ),
        (
            r"truth value of an? (?:Series|DataFrame|array)",
            "a Series was used as True/False; use .any(), .all(), & or |",
        ),
        (r"Can only use \.(?:str|dt|cat) accessor", "a .str, .dt or .cat accessor was used on the wrong dtype"),
        (r"unsupported operand type|not supported between instances of", "text and numbers were mixed; convert first"),
        (r"No numeric types to aggregate|agg function failed|Cannot perform reduction", "aggregated a text column"),
        (r"Invalid frequency|no longer supported for offsets", "use the frequency aliases 'ME', 'QE' and 'YE'"),
        (r"merge on .+ and .+ columns", "the merge keys have different dtypes"),
        (r"duplicate labels", "the index has duplicate labels; reset_index() first"),
        (r"Length mismatch|Length of values", "two lengths do not match"),
        (
            r"repl must be a string or callable",
            "str.replace needs a string replacement, not NaN or None; use .replace({'N/A': None}) or pd.to_numeric(errors='coerce')",
        ),
        (r"No such file or directory", "no such file; use the preloaded `df` and `tables[...]`"),
        (r"exceeded the memory limit", "out of memory; work on fewer rows or in chunks"),
        (
            r"describe\(\) got an unexpected keyword argument 'numeric_only'",
            "DataFrame.describe() does not take numeric_only in pandas 3; filter first with df.select_dtypes(include='number').describe()",
        ),
        (
            r"to_html\(\) (?:got an unexpected keyword|takes \d+)",
            "use keyword arguments on DataFrame.to_html(index=False) or fig.write_html(path)",
        ),
    )
)


#: Errors this application words itself, about the program rather than the data.
_OWN_ERROR = re.compile(
    r"(?:Error executing code:\s*)?"
    r"(?:CodeGuard refused this generated code: .*|Syntax Error: .*|The model did not return any code\."
    r"|Execution exceeded the \d+s time limit\.)",
    re.DOTALL,
)


#: Python's wording for a wrong call: it names the function and a parameter, never a cell.
_BAD_CALL = re.compile(
    r"[\w.<>]++\(\) (?:got an unexpected keyword argument|got multiple values for argument) '(\w+)'"
    r"|[\w.<>]++\(\) missing \d+ required (?:positional|keyword-only) arguments?: [\w', ]++(?=\.|\n?\Z)"
    r"|[\w.<>]++\(\) takes (?:\d+ to \d+|\d+) positional arguments? but \d+ (?:was|were) given"
)


def _is_value(text: str, frames: list[pd.DataFrame]) -> bool:
    return any(frame.iloc[:, c].astype(str).eq(text).any() for frame in frames for c in range(frame.shape[1]))


def _safe_error(source: str, frames: list[pd.DataFrame]) -> str:
    if _OWN_ERROR.fullmatch(source.strip()):
        # Withholding "`os` is not permitted" made the model import it again.
        return mask_values(source, frames)
    found = _EXCEPTION.findall(source)
    kind, message = found[-1] if found else ("ExecutionError", "")
    details: list[str] = []
    # The deepest frame is usually inside a library; the model can only fix its own line.
    own = re.findall(r'File "<string>", line (\d+)', source)
    numbers = own or re.findall(r"\bline (\d+)", source)
    if numbers:
        details.append(f"line {numbers[-1]}" + (" of the code" if own else ""))
    details.extend(hint for pattern, hint in _HINTS if pattern.search(message))
    # A missing column or an undefined name is about the code, not the data.
    key = re.fullmatch(r"['\"]([^'\"\n]{1,80})['\"]", message.strip())
    if kind == "KeyError" and key:
        if not _is_value(key[1], frames):
            details.append(f"missing key '{key[1]}'")
    elif kind == "NameError" and (undefined := re.search(r"name '(\w+)' is not defined", message)):
        details.append(f"name '{undefined[1]}' is not defined")
    elif kind == "TypeError" and (call := _BAD_CALL.match(message.strip())):
        # A parameter spelled from a cell (``f(**{value: 1})``) stays withheld.
        arg = call[1] if call.lastindex else None
        if not (arg and _is_value(arg, frames)):
            details.append(call[0])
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


def _mask(source: str, values: set[str], placeholders: dict[str, str] | None) -> str:
    """``source`` with each of ``values`` and every email address masked."""

    def replacement(match: re.Match[str]) -> str:
        if placeholders is None:
            return MASK
        return placeholders.setdefault(match[0], f"<value_{len(placeholders) + 1}>")

    for value in sorted(values, key=len, reverse=True):
        pattern = r"(?<![\w.])" + r"\s+".join(map(re.escape, value.split())) + r"(?!\w|\.\d)"
        source = re.sub(pattern, replacement, source, flags=re.IGNORECASE)
    return _EMAIL.sub(replacement, source)


def model_safe_execution_output(
    text: str | None,
    frames: Iterable[pd.DataFrame] = (),
    *,
    error: bool = False,
    placeholders: dict[str, str] | None = None,
) -> str:
    """``text`` as a schema-only model destination may see it.

    With ``placeholders``, a masked value becomes ``<value_N>`` and the mapping
    records it. Share one mapping across the parts of a prompt so a value keeps
    its number.
    """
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
    lookups = _lookups(loaded)
    dropped = _row_lines(lines, matches, loaded, lookups)
    kept = "\n".join(line for number, line in enumerate(lines) if number not in dropped)
    kept = _mask(kept, _sensitive_hits(loaded, matches, kept, lookups), placeholders)

    if not kept.strip():
        return WITHHELD
    if dropped:
        kept += f"\n[{len(dropped)} row-level line(s) withheld under schema-only policy.]"
    return kept


def mask_values(
    text: str | None,
    frames: Iterable[pd.DataFrame] = (),
    *,
    placeholders: dict[str, str] | None = None,
) -> str:
    """``text`` with sensitive values masked and every line kept, for code."""
    source = text or ""
    if not source.strip():
        return source
    loaded = [frame for frame in frames if isinstance(frame, pd.DataFrame)]
    matches = _Matches(loaded, source.splitlines())
    return _mask(source, _sensitive_hits(loaded, matches, source, _lookups(loaded)), placeholders)


def restore_placeholders(text: str, placeholders: dict[str, str]) -> str:
    """The values back in place of their placeholders. Local only."""
    values = {token: value for value, token in placeholders.items()}
    return _PLACEHOLDER.sub(lambda match: values.get(match[0].lower(), match[0]), text)


class PlaceholderStream:
    """``restore_placeholders`` over text that arrives in pieces.

    A model can number tokens it was never given, usually for figures that were
    not computed. Those read ``n/a`` and are counted in ``unknown``.
    """

    def __init__(self, placeholders: dict[str, str]) -> None:
        self.placeholders = placeholders
        self.unknown: set[str] = set()
        self._held = ""

    def feed(self, text: str) -> str:
        if not self.placeholders:
            return text
        text = self._held + text
        self._held = ""
        opening = text.rfind("<")
        # An unclosed "<" near the end may be a placeholder cut in half.
        if opening >= 0 and ">" not in text[opening:] and len(text) - opening < _PLACEHOLDER_LENGTH:
            text, self._held = text[:opening], text[opening:]
        return self._restore(text)

    def flush(self) -> str:
        held, self._held = self._held, ""
        return self._restore(held)

    def _restore(self, text: str) -> str:
        def unknown(match: re.Match[str]) -> str:
            self.unknown.add(match[0].lower())
            return "n/a"

        if not self.placeholders:
            return text
        known = {token.lower() for token in self.placeholders.values()}
        checked = _PLACEHOLDER.sub(lambda m: m[0] if m[0].lower() in known else unknown(m), text)
        return restore_placeholders(checked, self.placeholders)


__all__ = [
    "MASK",
    "WITHHELD",
    "PlaceholderStream",
    "mask_values",
    "model_safe_execution_output",
    "restore_placeholders",
]
