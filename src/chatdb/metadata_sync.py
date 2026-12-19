"""Create or extend ``tables.csv`` / ``columns.csv`` from the live schema.

Only what the database states about itself is written: table and column names,
comments stored in the database, and declared value lists (enum types and
``CHECK (column IN (...))`` constraints). What the tables and columns *mean*,
what else they are called, and the rules for using them are left empty, because
the database cannot know them: they are for the owner to supply. Rows that
already exist are never modified.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import sqlglot
from sqlalchemy import column as sql_column
from sqlalchemy import func, literal_column, select
from sqlalchemy import table as sql_table
from sqlalchemy.exc import SQLAlchemyError
from sqlglot import exp
from sqlglot.errors import ParseError

from .config import DatabaseSettings
from .db_target import ColumnInfo, SchemaCatalog, TargetDatabase
from .metadata_files import COLUMNS_FILE, COLUMNS_HEADER, TABLES_FILE, TABLES_HEADER, CuratedCsv

# Column types holding documents, blobs or lists: never useful as examples, costly to read.
_UNSAMPLABLE_TYPES = ("BLOB", "BINARY", "BYTEA", "JSON", "XML", "ARRAY")
_VALUE_MAX_CHARS = 100

DeclaredValues = dict[tuple[str, str], list[str]]  # (table, column) -> every allowed value


@dataclass(frozen=True)
class SyncOptions:
    sample_values: bool = False
    sample_max_values: int = 10
    sample_min_rows: int = 200
    sample_rows: int = 10000
    exclude: frozenset[str] = frozenset()  # "TABLE" or "TABLE.COLUMN", case-insensitive
    dry_run: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "exclude",
            frozenset(item.strip().upper() for item in self.exclude if item.strip()),
        )


@dataclass
class SyncReport:
    dialect: str
    metadata_dir: Path
    table_count: int
    column_count: int
    tables_file_created: bool
    columns_file_created: bool
    sample_values: bool = False
    tables_added: list[str] = field(default_factory=list)
    columns_added: list[tuple[str, str]] = field(default_factory=list)
    table_comments: int = 0
    column_comments: int = 0
    declared_lists: int = 0
    sampled: list[tuple[str, str]] = field(default_factory=list)
    small_tables_skipped: int = 0
    tables_undescribed: int = 0
    columns_undescribed: int = 0
    dry_run: bool = False


def _unwrap(node: exp.Expression) -> exp.Expression:
    """Strip the parentheses, casts and charset introducers servers add to CHECK text."""
    while True:
        if isinstance(node, exp.Introducer):  # MySQL: _utf8mb4'low' keeps its value in `expression`
            node = node.expression
        elif isinstance(node, (exp.Paren, exp.Cast)):
            node = node.this
        else:
            return node


def values_allowed_by_check(check_sql: str, dialect: str) -> tuple[str, list[str]] | None:
    """``(column, values)`` when the constraint is exactly ``column IN ('a', 'b', ...)``.

    Each server renders that same constraint differently, so the expression is
    parsed rather than pattern-matched:

        PostgreSQL  priority::text = ANY (ARRAY['low'::character varying, ...]::text[])
        MySQL       (`priority` in (_utf8mb4'low',_utf8mb4'high'))
        SQLite      status IN ('pending', 'shipped')

    Anything more complex (ranges, several columns, subqueries) returns ``None``.
    """
    try:
        where = sqlglot.parse_one(f"SELECT 1 WHERE {check_sql}", read=dialect).find(exp.Where)
    except ParseError:
        return None
    if where is None:
        return None

    node = _unwrap(where.this)
    if isinstance(node, exp.In):
        column, items = _unwrap(node.this), node.expressions
    elif isinstance(node, exp.EQ) and isinstance(_unwrap(node.expression), exp.Any):
        array = _unwrap(_unwrap(node.expression).this)
        if not isinstance(array, exp.Array):
            return None
        column, items = _unwrap(node.this), array.expressions
    else:
        return None

    literals = [_unwrap(item) for item in items]
    if not isinstance(column, exp.Column) or not literals:
        return None
    if not all(isinstance(item, exp.Literal) for item in literals):
        return None
    return column.name, [str(item.this) for item in literals]


def _sort_key(text: str) -> tuple[int, float | str]:
    try:
        return (0, float(text))
    except ValueError:
        return (1, text.casefold())


class ValueSampler:
    """Fills ``example_values`` from the rows themselves.

    Reading row data is a deliberate choice made by the owner, never a default:
    values written here are sent to the LLM with every question. The sampler is
    also conservative on its own account. It looks at a bounded slice of each
    table, skips tables too small for a cardinality test to mean anything (in a
    six-row table every column is "low cardinality"), and records a column only
    when it holds a handful of short values.
    """

    def __init__(self, target: TargetDatabase, options: SyncOptions, declared: DeclaredValues):
        self._target = target
        self._options = options
        self._declared = declared

    def is_candidate(self, table: str, column: ColumnInfo) -> bool:
        if table.upper() in self._options.exclude:
            return False
        if f"{table}.{column.name}".upper() in self._options.exclude:
            return False
        if column.enum_values or (table, column.name) in self._declared:
            return False  # the database already declares every allowed value
        return not any(token in column.type.upper() for token in _UNSAMPLABLE_TYPES)

    def is_large_enough(self, table: str) -> bool:
        statement = select(func.count().label("n")).select_from(
            select(literal_column("1"))
            .select_from(sql_table(table))
            .limit(self._options.sample_min_rows + 1)
            .subquery()
        )
        return self._scalar(statement) >= self._options.sample_min_rows

    def distinct_values(self, table: str, column_name: str) -> list[str] | None:
        """Short, low-cardinality values of a column, or ``None`` when they would not help."""
        column = sql_column(column_name)
        statement = (
            select(func.distinct(column).label("value"))
            .select_from(
                select(column)
                .select_from(sql_table(table))
                .limit(self._options.sample_rows)
                .subquery()
            )
            .limit(self._options.sample_max_values + 1)
        )
        values = [
            str(row["value"])
            for row in self._target.execute(statement)[1]
            if row["value"] is not None
        ]
        if not values or len(values) > self._options.sample_max_values:
            return None
        if any(len(value) > _VALUE_MAX_CHARS for value in values):
            return None
        return sorted(values, key=_sort_key)

    def _scalar(self, statement) -> int:
        rows = self._target.execute(statement)[1]
        return int(next(iter(rows[0].values()))) if rows else 0


class MetadataSynchronizer:
    """Writes a row per table and per column, carrying over what the database states."""

    def __init__(self, settings: DatabaseSettings, target: TargetDatabase) -> None:
        self._target = target
        self._dialect = settings.dialect
        self._metadata_dir = settings.metadata_dir
        self._tables = CuratedCsv(settings.metadata_dir / TABLES_FILE, TABLES_HEADER)
        self._columns = CuratedCsv(settings.metadata_dir / COLUMNS_FILE, COLUMNS_HEADER)

    def sync(self, options: SyncOptions) -> SyncReport:
        tables_file_existed, columns_file_existed = self._tables.exists(), self._columns.exists()
        catalog = self._target.introspect()
        declared = self._declared_values(catalog, self._target.check_constraints())

        existing_tables = {row.values["table_name"] for row in self._tables.read()}
        existing_columns = {
            (row.values["table_name"], row.values["column_name"]) for row in self._columns.read()
        }
        new_tables = [
            (name, table) for name, table in catalog.tables.items() if name not in existing_tables
        ]
        new_columns = [
            (name, column)
            for name, table in catalog.tables.items()
            for column in table.columns
            if (name, column.name) not in existing_columns
        ]
        sampled, small_tables_skipped = self._sample(new_columns, declared, options)

        table_rows = [
            {"table_name": name, "description": table.comment, "synonyms": ""}
            for name, table in new_tables
        ]
        column_rows = [
            {
                "table_name": name,
                "column_name": column.name,
                "description": column.comment,
                "business_rules": "",
                "example_values": sampled.get(
                    (name, column.name), "|".join(declared.get((name, column.name), []))
                ),
            }
            for name, column in new_columns
        ]
        if not options.dry_run:
            self._tables.append(table_rows)
            self._columns.append(column_rows)

        report = SyncReport(
            dialect=self._dialect,
            metadata_dir=self._metadata_dir,
            table_count=len(catalog.tables),
            column_count=sum(len(table.columns) for table in catalog.tables.values()),
            tables_file_created=not tables_file_existed,
            columns_file_created=not columns_file_existed,
            sample_values=options.sample_values,
            tables_added=[name for name, _ in new_tables],
            columns_added=[(name, column.name) for name, column in new_columns],
            dry_run=options.dry_run,
        )
        report.table_comments = sum(bool(table.comment) for _, table in new_tables)
        report.column_comments = sum(bool(column.comment) for _, column in new_columns)
        report.tables_undescribed = len(new_tables) - report.table_comments
        report.columns_undescribed = len(new_columns) - report.column_comments
        report.declared_lists = sum(
            bool(declared.get((name, column.name))) for name, column in new_columns
        )
        report.sampled = sorted(sampled)
        report.small_tables_skipped = small_tables_skipped
        return report

    def _sample(
        self,
        new_columns: Sequence[tuple[str, ColumnInfo]],
        declared: DeclaredValues,
        options: SyncOptions,
    ) -> tuple[dict[tuple[str, str], str], int]:
        """``(sampled values, number of tables skipped as too small to sample)``."""
        if not options.sample_values or not new_columns:
            return {}, 0
        sampler = ValueSampler(self._target, options, declared)
        candidates: dict[str, list[ColumnInfo]] = {}
        for name, column in new_columns:
            if sampler.is_candidate(name, column):
                candidates.setdefault(name, []).append(column)

        sampled: dict[tuple[str, str], str] = {}
        small_tables = 0
        for name, columns in candidates.items():
            try:
                if not sampler.is_large_enough(name):
                    small_tables += 1
                    continue
                for column in columns:
                    values = sampler.distinct_values(name, column.name)
                    if values is not None:
                        sampled[(name, column.name)] = "|".join(values)
            except SQLAlchemyError:
                continue  # the server refused to read from it: leave the cell empty
        return sampled, small_tables

    def _declared_values(
        self, catalog: SchemaCatalog, checks: dict[str, list[str]]
    ) -> DeclaredValues:
        """Every value a column may hold, where the schema declares the full list."""
        # Base tables only: a view can hold just part of what its column types allow,
        # so for a view the definition says which values occur, not the type.
        declared: DeclaredValues = {
            (name, column.name): list(column.enum_values)
            for name, table in catalog.tables.items()
            if not table.is_view
            for column in table.columns
            if column.enum_values
        }
        known = {
            (name, column.name)
            for name, table in catalog.tables.items()
            for column in table.columns
        }
        for table, expressions in checks.items():
            for expression in expressions:
                allowed = values_allowed_by_check(expression, self._dialect)
                if allowed is None:
                    continue
                key = (table, allowed[0])
                if key in known and key not in declared:
                    declared[key] = allowed[1]
        return declared
