"""Federated read-only SQL execution over session tables (DuckDB/SQLite) and connectors."""

from __future__ import annotations

import re
import sqlite3
import threading
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

import pandas as pd

from src.config import settings
from src.core.connectors.registry import build as build_connector
from src.core.connectors.store import connection_store
from src.core.data_mode import session_requires_redaction, should_redact
from src.core.tools.catalog import CatalogEngine
from src.utils.logging import logger


if TYPE_CHECKING:
    from src.core.session import Session


_LINE_COMMENT = re.compile(r"--[^\n]*")
_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_STRING_LITERAL = re.compile(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"")
_FORBIDDEN_SQL_KEYWORDS = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|TRUNCATE|ATTACH|DETACH|COPY|CALL|MERGE|GRANT|REVOKE|VACUUM|PRAGMA|EXEC|EXECUTE|INSTALL|LOAD|EXPORT|IMPORT|SET|RESET|USE)\b",
    re.IGNORECASE,
)
_FORBIDDEN_SQL_FUNCTIONS = re.compile(
    r"\b(read_csv|read_csv_auto|read_parquet|read_json|read_json_auto|read_text|read_blob|http_get|http_post|glob|getenv|sqlite_attach|sqlite_scan|postgres_attach|duckdb_secrets|current_setting)\s*\(",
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
    fn_match = _FORBIDDEN_SQL_FUNCTIONS.search(unquoted)
    if fn_match:
        raise ReadOnlySQLError(f"SQL function '{fn_match.group(1)}' is not permitted in read-only queries.")

    try:
        import sqlglot  # type: ignore[import-not-found]
        from sqlglot import exp  # type: ignore[import-not-found]

        parsed = sqlglot.parse(cleaned, read="duckdb")
        if len(parsed) != 1 or parsed[0] is None:
            raise ReadOnlySQLError("Exactly one read-only SQL statement is permitted.")
        allowed_roots = (exp.Select, exp.Union, exp.Except, exp.Intersect, exp.Subquery)
        forbidden_nodes = (exp.Insert, exp.Update, exp.Delete, exp.Create, exp.Drop, exp.Alter, exp.Command)
        if not isinstance(parsed[0], allowed_roots):
            raise ReadOnlySQLError("Only read-only SELECT/CTE queries are permitted.")
        if any(parsed[0].find_all(*forbidden_nodes)):
            raise ReadOnlySQLError("Nested write or command expressions are not permitted.")
    except ImportError:
        # sqlglot is an optional dependency; regex, keyword, and authorizer checks still enforce read-only SQL.
        logger.debug("sqlglot not installed; relying on regex and authorizer SQL validation.")

    return cleaned


def _bounded_query(query: str, limit: int) -> str:
    if limit <= 0 or _LIMIT_CLAUSE.search(query) or query.lstrip().upper().startswith("EXPLAIN"):
        return query
    return f"SELECT * FROM ({query}) AS _wizard_q LIMIT {int(limit)}"


def _sqlite_read_only_authorizer(action: int, *_args: Any) -> int:
    allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}
    recursive_action = getattr(sqlite3, "SQLITE_RECURSIVE", None)
    if recursive_action is not None:
        allowed.add(recursive_action)
    return sqlite3.SQLITE_OK if action in allowed else sqlite3.SQLITE_DENY


def _execute_local_tables(
    tables: dict[str, pd.DataFrame],
    query: str,
    limit: int,
    *,
    timeout_s: float = 15.0,
) -> tuple[pd.DataFrame, str]:
    bounded = _bounded_query(query, limit + 1)
    try:
        import duckdb  # type: ignore[import-not-found]

        con = duckdb.connect(database=":memory:")
        timer: threading.Timer | None = None
        try:
            for name, frame in tables.items():
                con.register(name, frame)
            if "df" not in tables and tables:
                con.register("df", next(iter(tables.values())))
            con.execute("SET enable_external_access = false")
            con.execute("SET allow_unsigned_extensions = false")
            con.execute("SET autoinstall_known_extensions = false")
            con.execute("SET lock_configuration = true")
            if timeout_s > 0:
                timer = threading.Timer(timeout_s, con.interrupt)
                timer.daemon = True
                timer.start()
            result_df = con.execute(bounded).fetchdf()
            return result_df, "duckdb"
        finally:
            if timer is not None:
                timer.cancel()
            con.close()
    except ImportError:
        # DuckDB is optional; fall back to the authorizer-restricted in-memory SQLite connection below.
        logger.debug("duckdb not installed; falling back to restricted sqlite SQL execution.")

    con = sqlite3.connect(":memory:")
    timer = threading.Timer(timeout_s, con.interrupt) if timeout_s > 0 else None
    try:
        for name, frame in tables.items():
            frame.to_sql(name, con, index=False, if_exists="replace")
        if "df" not in tables and tables:
            next(iter(tables.values())).to_sql("df", con, index=False, if_exists="replace")
        con.set_authorizer(_sqlite_read_only_authorizer)
        if timer is not None:
            timer.daemon = True
            timer.start()
        result_df = pd.read_sql_query(bounded, con)
        return result_df, "sqlite"
    finally:
        if timer is not None:
            timer.cancel()
        con.close()


def run_read_only_sql(
    *,
    session: Session,
    query: str,
    connection_id: str | None = None,
    limit: int = 1000,
    save_as: str | None = None,
    include_preview_rows: bool = False,
) -> SQLQueryResult:
    """Runs validated read-only SQL; preview rows are opt-in for user-facing callers."""
    validated = validate_read_only_sql(query)
    safe_limit = max(1, min(int(limit), 50_000))

    if connection_id:
        spec = connection_store.get(connection_id)
        if spec is None:
            raise ValueError(f"Unknown connection id: {connection_id!r}")
        if session.data_mode == "local-only" and spec.reaches_network():
            raise PermissionError(f"Connection '{spec.name}' reaches network and is blocked in local-only mode.")
        ruling = session.permissions.ruling_for("db_connect")
        explicit_grant = session.permissions.granted("db_connect", spec.id) or session.permissions.granted(
            "db_connect", spec.name
        )
        if ruling == "deny" or (ruling == "ask" and not explicit_grant):
            raise PermissionError(f"Explicit db_connect authorization is required for '{spec.name}'.")

        secret = connection_store.secret_for(spec)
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

    provider = session.models.manager_provider
    redact = session_requires_redaction(session, provider)
    if connection_id:
        # Rows from a connection belong to no loaded dataset, so the session's
        # own policy applies whatever the loaded files are set to.
        redact = redact or should_redact(session.data_mode, session.data_policy, settings.resolve_provider(provider))
    cols = [str(c) for c in df.columns]
    rows = df.head(20).to_dict(orient="records") if include_preview_rows or not redact else []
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
