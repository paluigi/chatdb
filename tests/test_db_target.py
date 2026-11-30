"""TargetDatabase introspection, execution and read-only lock tests."""

import datetime as dt
import decimal
from pathlib import Path

import pytest
from sqlalchemy.exc import SQLAlchemyError

from chatdb.config import Settings
from chatdb.db_target import TargetDatabase, normalize_cell

_UNSET_LLM = {
    "llm_base_url": "http://unused",
    "llm_api_key": "unused",
    "llm_model": "unused",
}


def test_introspection_extracts_columns_and_foreign_keys(make_settings):
    target = TargetDatabase(make_settings())
    catalog = target.introspect()

    assert set(catalog.tables) == {
        "categories",
        "order_tags",
        "orders",
        "products",
        "shipped_orders",
    }
    products = catalog.tables["products"]
    assert [c.name for c in products.columns] == ["id", "category_id", "name", "price"]
    assert products.columns[0].primary_key is True
    assert products.columns[2].nullable is False
    assert products.foreign_keys[0].referred_table == "categories"

    assert catalog.related_tables("products") == {"categories", "orders"}


def test_introspection_detects_composite_primary_keys_and_views(make_settings):
    catalog = TargetDatabase(make_settings()).introspect()

    tags = catalog.tables["order_tags"]
    assert [c.name for c in tags.columns if c.primary_key] == ["order_id", "tag_id"]

    view = catalog.tables["shipped_orders"]
    assert view.is_view is True
    assert not any(c.primary_key for c in view.columns)


def test_execute_returns_columns_and_normalized_rows(make_settings):
    target = TargetDatabase(make_settings())
    columns, rows = target.execute("SELECT name, price FROM products ORDER BY id")

    assert columns == ["name", "price"]
    assert rows[0] == {"name": "Small widget", "price": 9.99}


def test_read_only_session_lock_blocks_writes(make_settings):
    target = TargetDatabase(make_settings())

    with pytest.raises(SQLAlchemyError):
        target.execute("UPDATE products SET price = 0 WHERE id = 1")

    with pytest.raises(SQLAlchemyError):
        target.execute("DROP TABLE products")

    # Reads still work after rejected writes.
    _, rows = target.execute("SELECT COUNT(*) AS n FROM products")
    assert rows == [{"n": 3}]


def test_normalize_cell():
    assert normalize_cell(None) is None
    assert normalize_cell(5) == 5
    assert normalize_cell(decimal.Decimal("1.5")) == 1.5
    assert normalize_cell(dt.date(2025, 3, 5)) == "2025-03-05"
    assert normalize_cell(dt.datetime(2025, 3, 5, 10, 30)) == "2025-03-05T10:30:00"
    assert normalize_cell(b"\x00\x01") == "b'\\x00\\x01'"


# --- connection setup -------------------------------------------------------
# Regression guard for the PostgreSQL lock: psycopg wraps the setup statements in
# an implicit transaction, and the server discards session settings when that
# transaction is rolled back. The setup therefore has to be committed.

_URLS = {
    "postgres": "postgresql+psycopg://user:pass@db.example/app",
    "mysql": "mysql+pymysql://user:pass@db.example/app",
    "sqlite": "sqlite:///{db}/probe.db",
}
_EXPECTED_SETUP = {
    "postgres": [
        "SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY",
        "SET statement_timeout = 30000",
    ],
    "mysql": ["SET SESSION TRANSACTION READ ONLY", "SET SESSION MAX_EXECUTION_TIME = 30000"],
    "sqlite": ["PRAGMA query_only = ON"],
}


class _FakeCursor:
    def __init__(self, connection: "_FakeDbapiConnection") -> None:
        self._connection = connection
        self.closed = False

    def execute(self, statement: str) -> None:
        self._connection.executed.append(statement)
        if statement in self._connection.failing:
            raise RuntimeError(f"server rejected {statement!r}")

    def close(self) -> None:
        self.closed = True


class _FakeDbapiConnection:
    """DBAPI connection standing in for a driver that opens a transaction on first use."""

    def __init__(self, *failing: str) -> None:
        self.executed: list[str] = []
        self.committed = False
        self.cursors: list[_FakeCursor] = []
        self.failing = set(failing)

    def cursor(self) -> _FakeCursor:
        cursor = _FakeCursor(self)
        self.cursors.append(cursor)
        return cursor

    def commit(self) -> None:
        self.committed = True


def _target_for(tmp_path: Path, dialect: str) -> TargetDatabase:
    settings = Settings(database_url=_URLS[dialect].format(db=tmp_path), **_UNSET_LLM)
    return TargetDatabase(settings)  # the engine is created lazily; nothing connects


@pytest.mark.parametrize("dialect", list(_URLS))
def test_connection_setup_is_committed_so_the_lock_outlives_rollback(tmp_path, dialect):
    target = _target_for(tmp_path, dialect)
    connection = _FakeDbapiConnection()

    target._lock_connection(connection, None)

    assert connection.executed == _EXPECTED_SETUP[dialect]
    assert connection.committed is True
    assert connection.cursors[0].closed is True


def test_connection_setup_does_not_commit_after_a_failed_statement(tmp_path):
    target = _target_for(tmp_path, "postgres")
    connection = _FakeDbapiConnection("SET statement_timeout = 30000")

    with pytest.raises(RuntimeError, match="server rejected"):
        target._lock_connection(connection, None)

    assert connection.committed is False
    assert connection.cursors[0].closed is True
