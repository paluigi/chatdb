"""Integration tests against real PostgreSQL and MySQL servers (opt-in).

Point ``CHATDB_TEST_POSTGRES_URL`` and/or ``CHATDB_TEST_MYSQL_URL`` at scratch
databases; a small probe schema is created there (see ``fixtures/servers``).
Without the variables the tests are skipped, so the default run stays hermetic.
"""

import re

import pytest
from sqlalchemy.exc import SQLAlchemyError

from chatdb.db_target import TargetDatabase
from chatdb.guardrail import validate_and_bound_sql

# "... cannot execute DELETE in a read-only transaction" (PostgreSQL)
# "(1792, 'Cannot execute statement in a READ ONLY transaction.')" (MySQL)
_READ_ONLY_TRANSACTION = re.compile(r"read[- ]only transaction", re.IGNORECASE)


def _session_is_read_only(dialect: str, target: TargetDatabase) -> list[str]:
    probe = {
        "postgres": "SHOW transaction_read_only",
        "mysql": "SELECT @@session.transaction_read_only AS read_only",
    }[dialect]
    return [str(value) for row in target.execute(probe)[1] for value in row.values()]


def test_session_is_read_only_on_first_use_and_on_pool_reuse(server):
    dialect, settings = server
    target = TargetDatabase(settings)

    # Each execute() checks a connection out of the pool and back in again.
    for _ in range(3):
        assert _session_is_read_only(dialect, target) in (["on"], ["1"])


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM orders",
        "UPDATE orders SET total_cents = 0",
        "INSERT INTO orders (customer_id, status, priority, total_cents) "
        "VALUES (1, 'pending', 'low', 1)",
        "DROP TABLE orders",
        "CREATE TABLE evil (id INT)",
    ],
)
def test_server_rejects_writes_and_leaves_data_untouched(server, statement):
    _, settings = server
    target = TargetDatabase(settings)
    before = target.execute("SELECT COUNT(*) AS n FROM orders")[1]

    with pytest.raises(SQLAlchemyError, match=_READ_ONLY_TRANSACTION):
        target.execute(statement)

    assert target.execute("SELECT COUNT(*) AS n FROM orders")[1] == before


def test_primary_keys_comments_and_views_are_reflected(server):
    dialect, settings = server
    catalog = TargetDatabase(settings).introspect()

    orders = catalog.tables["orders"]
    assert [c.name for c in orders.columns if c.primary_key] == ["id"]
    assert orders.comment == "One row per customer order header"
    assert orders.is_view is False

    country_code = next(c for c in catalog.tables["customers"].columns if c.name == "country_code")
    assert country_code.comment == "ISO 3166-1 alpha-2 country code"

    assert catalog.tables["shipped_orders"].is_view is True
    assert "MixedCase" in catalog.tables and "mixedcase" not in catalog.tables

    if dialect == "postgres":
        # ChatDB reflects the connection's default schema only.
        assert "invoices" not in catalog.tables


def test_validated_query_runs_in_the_server_dialect(server):
    dialect, settings = server
    target = TargetDatabase(settings)

    sql = validate_and_bound_sql(
        "SELECT status, COUNT(*) AS n FROM orders GROUP BY status", dialect, 5000
    )
    columns, rows = target.execute(sql)

    assert columns == ["status", "n"]
    assert sorted(row["status"] for row in rows) == ["pending", "shipped"]
