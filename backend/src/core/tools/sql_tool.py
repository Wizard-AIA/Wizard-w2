"""Federated read-only SQL execution over session tables (DuckDB/SQLite) and connectors."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

import pandas as pd

from src.core.connectors.registry import build as build_connector
from src.core.connectors.store import connection_store
from src.core.data_mode import should_redact
from src.core.tools.catalog import CatalogEngine
from src.utils.logging import logger


if TYPE_CHECKING:
    from src.core.session import Session


_LINE_COMMENT = re.compile(r"--[^\n]*")
_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_STRING_LITERAL = re.compile(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"")
_FORBIDDEN_SQL_KEYWORDS = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|TRUNCATE|ATTACH|DETACH|COPY|CALL|MERGE|GRANT|REVOKE|VACUUM|PRAGMA|EXEC|EXECUTE)\b",
    re.IGNORECASE,
)
_ALLOWED_START = re.compile(r"^\s*(SELECT|WITH|EXPLAIN)\b", re.IGNORECASE)
_LIMIT_CLAUSE = re.compile(r"\bLIMIT\s+\d+\b", re.IGNORECASE)


class ReadOnlySQLError(ValueError):
    """Raised when a query is not a single read-only SELECT/WITH/EXPLAIN statement."""


@dataclass
class SQLQueryResult:
    columns: list[str]
    rows: list[dict[str, Any]]
    row_count: int
    truncated: bool
    source: str
    table_key: str | None = None
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def validate_read_only_sql(query: str) -> str:
    """Validates and normalizes a single read-only SQL statement."""
    cleaned = (query or "").strip().rstrip(";").strip()
    if not cleaned:
        raise ReadOnlySQLError("SQL query cannot be empty.")

    stripped = _BLOCK_COMMENT.sub(" ", _LINE_COMMENT.sub(" ", cleaned))
    # Reject stacked statements outside quoted literals.
    unquoted = _STRING_LITERAL.sub("''", stripped)
    if ";" in unquoted:
        raise ReadOnlySQLError("Multiple SQL statements are not permitted.")
    if not _ALLOWED_START.match(unquoted):
        raise ReadOnlySQLError("Only read-only SELECT, WITH, or EXPLAIN queries are permitted.")
    match = _FORBIDDEN_SQL_KEYWORDS.search(unquoted)
    if match:
        raise ReadOnlySQLError(f"SQL keyword '{match.group(1).upper()}' is not permitted in read-only queries.")
    return cleaned


def _bounded_query(query: str, limit: int) -> str:
    if limit <= 0 or _LIMIT_CLAUSE.search(query) or query.lstrip().upper().startswith("EXPLAIN"):
        return query
    return f"SELECT * FROM ({query}) AS _wizard_q LIMIT {int(limit)}"


def _execute_local_tables(tables: dict[str, pd.DataFrame], query: str, limit: int) -> tuple[pd.DataFrame, str]:
    bounded = _bounded_query(query, limit + 1)
    try:
        import duckdb  # type: ignore[import-not-found]

        con = duckdb.connect(database=":memory:")
        try:
            for name, frame in tables.items():
                con.register(name, frame)
            if "df" not in tables and tables:
                con.register("df", next(iter(tables.values())))
            result_df = con.execute(bounded).fetchdf()
            return result_df, "duckdb"
        finally:
            con.close()
    except ImportError:
        pass

    con = sqlite3.connect(":memory:")
    try:
        for name, frame in tables.items():
            frame.to_sql(name, con, index=False, if_exists="replace")
        if "df" not in tables and tables:
            next(iter(tables.values())).to_sql("df", con, index=False, if_exists="replace")
        result_df = pd.read_sql_query(bounded, con)
        return result_df, "sqlite"
    finally:
        con.close()


def run_read_only_sql(
    *,
    session: Session,
    query: str,
    connection_id: str | None = None,
    limit: int = 1000,
    save_as: str | None = None,
) -> SQLQueryResult:
    """Runs a validated read-only SQL query against a connector or local session tables."""
    validated = validate_read_only_sql(query)
    safe_limit = max(1, min(int(limit), 50_000))

    if connection_id:
        spec = connection_store.get(connection_id)
        if spec is None:
            raise ValueError(f"Unknown connection id: {connection_id!r}")
        if session.data_mode == "local-only" and spec.reaches_network():
            raise PermissionError(f"Connection '{spec.name}' reaches network and is blocked in local-only mode.")
        if session.permissions.ruling_for("db_connect") == "deny" and not session.permissions.granted(
            "db_connect", spec.name
        ):
            raise PermissionError(f"Connection access denied for '{spec.name}'.")

        secret = connection_store.secret(spec.id)
        connector = build_connector(spec, secret)
        try:
            bounded = _bounded_query(validated, safe_limit + 1)
            df = connector.fetch(bounded, {})
            source = f"connection:{spec.name}"
        finally:
            connector.close()
    else:
        if not session.tables:
            raise ValueError("No tables loaded in this session.")
        df, engine_name = _execute_local_tables(session.tables, validated, safe_limit)
        source = f"local:{engine_name}"

    truncated = len(df) > safe_limit
    if truncated:
        df = df.iloc[:safe_limit].copy()

    table_key: str | None = None
    if save_as:
        clean_name = re.sub(r"[^a-zA-Z0-9_.-]+", "_", save_as).strip("_") or "sql_result"
        session.add_dataset(
            name=clean_name,
            df=df,
            catalog=CatalogEngine.analyze(df),
            source_format=source,
        )
        table_key = next((k for k, v in session.datasets.items() if v.df is df), None)

    redact = should_redact(session.data_mode, session.data_policy, session.models.manager_provider or "ollama")
    cols = [str(c) for c in df.columns]
    rows = [] if redact else df.head(20).to_dict(orient="records")
    summary = f"SQL ({source}) returned {len(df)} row(s) x {len(cols)} column(s): {', '.join(cols[:12])}" + (
        " [truncated]" if truncated else ""
    )
    logger.info("Executed read-only SQL", source=source, rows=len(df), cols=len(cols), truncated=truncated)
    return SQLQueryResult(
        columns=cols,
        rows=rows,
        row_count=len(df),
        truncated=truncated,
        source=source,
        table_key=table_key,
        summary=summary,
    )
