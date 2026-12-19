"""Target database gateway: read-only session locks, schema introspection, execution."""

import datetime as dt
import decimal
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.engine.reflection import Inspector
from sqlalchemy.sql import Executable

from .config import DatabaseSettings

QUERY_TIMEOUT_SECONDS = 30

# Dialect-specific session locks applied on every new pooled connection, before
# any user query runs. This is the database-level backstop behind the AST guardrail.
_READ_ONLY_STATEMENTS: dict[str, tuple[str, ...]] = {
    "postgres": ("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY",),
    "mysql": ("SET SESSION TRANSACTION READ ONLY",),
    "sqlite": ("PRAGMA query_only = ON",),
}
_TIMEOUT_STATEMENTS: dict[str, str | None] = {
    "postgres": f"SET statement_timeout = {QUERY_TIMEOUT_SECONDS * 1000}",
    "mysql": f"SET SESSION MAX_EXECUTION_TIME = {QUERY_TIMEOUT_SECONDS * 1000}",
    "sqlite": None,  # enforced per-statement via a progress handler
}


@dataclass
class ColumnInfo:
    name: str
    type: str
    nullable: bool
    default: str | None
    primary_key: bool
    comment: str = ""  # comment stored in the database, verbatim
    enum_values: tuple[str, ...] = ()  # labels of an enum type, in declared order


@dataclass
class ForeignKey:
    constrained_column: str
    referred_table: str
    referred_column: str


@dataclass
class TableSchema:
    name: str
    columns: list[ColumnInfo] = field(default_factory=list)
    foreign_keys: list[ForeignKey] = field(default_factory=list)
    comment: str = ""  # comment stored in the database, verbatim
    is_view: bool = False


@dataclass
class SchemaCatalog:
    """Introspected schema: table name -> full definition."""

    tables: dict[str, TableSchema] = field(default_factory=dict)

    def related_tables(self, table_name: str) -> set[str]:
        """Tables directly connected to ``table_name`` via foreign keys."""
        related: set[str] = set()
        for table in self.tables.values():
            for fk in table.foreign_keys:
                pair = {table.name, fk.referred_table}
                if table_name in pair:
                    related |= pair
        related.discard(table_name)
        return related


def normalize_cell(value: Any) -> Any:
    """Coerce a DB cell into something JSON-cacheable, template-safe and Excel-friendly."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    return str(value)


class TargetDatabase:
    """Read-only gateway to the database being queried."""

    def __init__(self, settings: DatabaseSettings) -> None:
        self._dialect = settings.dialect
        self._engine: Engine = create_engine(settings.database_url, pool_pre_ping=True)
        event.listens_for(self._engine, "connect")(self._lock_connection)

    def _lock_connection(self, dbapi_connection: Any, _record: Any) -> None:
        statements = [*_READ_ONLY_STATEMENTS[self._dialect]]
        if timeout_sql := _TIMEOUT_STATEMENTS[self._dialect]:
            statements.append(timeout_sql)
        cursor = dbapi_connection.cursor()
        try:
            for statement in statements:
                cursor.execute(statement)
            # psycopg opens an implicit transaction around the statements above, and
            # a session setting made inside a transaction is discarded when it is
            # rolled back. Commit so the lock survives the pool's reset-on-return.
            dbapi_connection.commit()
        finally:
            cursor.close()

    @property
    def dialect(self) -> str:
        return self._dialect

    def introspect(self) -> SchemaCatalog:
        """Extract tables, columns and foreign keys via SQLAlchemy introspection."""
        inspector = inspect(self._engine)
        catalog = SchemaCatalog()
        table_names = inspector.get_table_names()
        view_names = set(inspector.get_view_names())
        for name in sorted(table_names + list(view_names)):
            # Primary keys come from the constraint, not from get_columns(): only the
            # SQLite dialect happens to add a "primary_key" flag to the column dicts.
            primary_key = (
                set()
                if name in view_names
                else set(inspector.get_pk_constraint(name)["constrained_columns"])
            )
            columns = [
                ColumnInfo(
                    name=col["name"],
                    type=str(col["type"]),
                    nullable=bool(col.get("nullable", True)),
                    default=str(col["default"]) if col.get("default") is not None else None,
                    primary_key=col["name"] in primary_key,
                    comment=(col.get("comment") or "").strip(),
                    enum_values=tuple(getattr(col["type"], "enums", None) or ()),
                )
                for col in inspector.get_columns(name)
            ]
            foreign_keys = [
                ForeignKey(
                    constrained_column=constrained,
                    referred_table=fk["referred_table"],
                    referred_column=referred,
                )
                for fk in inspector.get_foreign_keys(name)
                for constrained, referred in zip(
                    fk.get("constrained_columns") or [],
                    fk.get("referred_columns") or [],
                    strict=False,
                )
            ]
            catalog.tables[name] = TableSchema(
                name=name,
                columns=columns,
                foreign_keys=foreign_keys,
                comment=self._table_comment(inspector, name, is_view=name in view_names),
                is_view=name in view_names,
            )
        return catalog

    @staticmethod
    def _table_comment(inspector: Inspector, name: str, *, is_view: bool) -> str:
        """Comment stored on a base table (MySQL reports the literal "VIEW" for views)."""
        if is_view or not inspector.dialect.supports_comments:
            return ""
        return (inspector.get_table_comment(name).get("text") or "").strip()

    def check_constraints(self) -> dict[str, list[str]]:
        """Raw CHECK expressions per base table; empty where the server does not expose them."""
        inspector = inspect(self._engine)
        return {
            name: expressions
            for name in sorted(inspector.get_table_names())
            if (
                expressions := [check["sqltext"] for check in inspector.get_check_constraints(name)]
            )
        }

    def execute(self, sql: str | Executable) -> tuple[list[str], list[dict[str, Any]]]:
        """Run a validated query, returning ``(column names, rows as dicts)``.

        ``sql`` is either SQL text or a SQLAlchemy statement (which handles
        identifier quoting per dialect). Rows are normalized (dates ISO-formatted,
        Decimals to float) so they can be cached as JSON and rendered/exported.
        """
        statement = text(sql) if isinstance(sql, str) else sql
        with self._engine.connect() as connection:
            deadline = time.monotonic() + QUERY_TIMEOUT_SECONDS
            release_timeout = self._apply_sqlite_deadline(connection, deadline)
            try:
                result = connection.execute(statement)
                columns = list(result.keys())
                rows = [
                    {key: normalize_cell(value) for key, value in row.items()}
                    for row in result.mappings()
                ]
            finally:
                release_timeout()
        return columns, rows

    def _apply_sqlite_deadline(self, connection: Any, deadline: float) -> Callable[[], None]:
        """Install a progress handler aborting long-running SQLite queries."""
        if self._dialect != "sqlite":
            return lambda: None
        raw_connection = connection.connection

        def _check_deadline() -> int:
            return 1 if time.monotonic() > deadline else 0  # non-zero aborts the query

        raw_connection.set_progress_handler(_check_deadline, 100_000)
        return lambda: raw_connection.set_progress_handler(None, 0)

    def dispose(self) -> None:
        self._engine.dispose()
