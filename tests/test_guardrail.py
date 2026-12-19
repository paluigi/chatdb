"""Guardrail unit tests mandated by spec section 7.2."""

import pytest
from sqlglot import exp, parse_one

from chatdb.guardrail import GuardrailViolationError, validate_and_bound_sql

MAX_ROWS = 5000


def bounded_limit(sql: str, dialect: str = "sqlite") -> int:
    """Re-parse validated SQL and return its outer literal LIMIT value."""
    limit = parse_one(sql, read=dialect).args.get("limit")
    assert limit is not None, f"no LIMIT in: {sql}"
    return int(limit.expression.this)


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM orders",
        "UPDATE orders SET status = 'x'",
        "INSERT INTO orders (id) VALUES (1)",
        "DROP TABLE orders",
        "ALTER TABLE orders ADD COLUMN note TEXT",
        "TRUNCATE TABLE orders",
        "CREATE TABLE t (id INT)",
        "GRANT SELECT ON orders TO somebody",
        "PRAGMA query_only = OFF",
        "REPLACE INTO orders (id) VALUES (1)",
        "SELECT * INTO new_table FROM orders",
    ],
)
def test_write_and_ddl_statements_rejected(sql):
    with pytest.raises(GuardrailViolationError):
        validate_and_bound_sql(sql, "sqlite", MAX_ROWS)


@pytest.mark.parametrize("dialect", ["sqlite", "postgres", "mysql"])
def test_multi_statement_chaining_rejected(dialect):
    with pytest.raises(GuardrailViolationError, match="exactly one"):
        validate_and_bound_sql("SELECT * FROM orders; DROP TABLE orders", dialect, MAX_ROWS)


def test_two_benign_statements_also_rejected():
    with pytest.raises(GuardrailViolationError, match="exactly one"):
        validate_and_bound_sql("SELECT 1; SELECT 2", "sqlite", MAX_ROWS)


def test_empty_and_unparseable_rejected():
    with pytest.raises(GuardrailViolationError):
        validate_and_bound_sql("", "sqlite", MAX_ROWS)
    with pytest.raises(GuardrailViolationError):
        validate_and_bound_sql("this is not sql at all ###", "sqlite", MAX_ROWS)


def test_cte_query_passes():
    sql = validate_and_bound_sql(
        "WITH recent AS (SELECT * FROM orders WHERE year = 2025) SELECT * FROM recent",
        "sqlite",
        MAX_ROWS,
    )
    assert bounded_limit(sql) == MAX_ROWS


def test_missing_limit_injected():
    sql = validate_and_bound_sql("SELECT * FROM orders", "sqlite", MAX_ROWS)
    assert bounded_limit(sql) == MAX_ROWS


def test_oversized_limit_clamped():
    sql = validate_and_bound_sql("SELECT * FROM orders LIMIT 999999", "sqlite", MAX_ROWS)
    assert bounded_limit(sql) == MAX_ROWS


def test_small_limit_preserved():
    sql = validate_and_bound_sql("SELECT * FROM orders LIMIT 10", "sqlite", MAX_ROWS)
    assert bounded_limit(sql) == 10


def test_parameterized_limit_overwritten():
    sql = validate_and_bound_sql("SELECT * FROM orders LIMIT ?", "sqlite", MAX_ROWS)
    assert bounded_limit(sql) == MAX_ROWS


def test_markdown_fences_stripped():
    sql = validate_and_bound_sql("```sql\nSELECT * FROM orders\n```", "sqlite", MAX_ROWS)
    assert bounded_limit(sql) == MAX_ROWS


def test_union_passes_and_bounded():
    sql = validate_and_bound_sql(
        "SELECT id FROM orders UNION SELECT id FROM customers", "sqlite", MAX_ROWS
    )
    assert bounded_limit(sql) == MAX_ROWS


def test_parenthesized_select_passes():
    sql = validate_and_bound_sql("(SELECT * FROM orders)", "sqlite", MAX_ROWS)
    assert bounded_limit(sql) == MAX_ROWS


def test_output_is_pretty_and_parseable():
    sql = validate_and_bound_sql("SELECT a, b FROM orders WHERE a > 1", "postgres", MAX_ROWS)
    assert "\n" in sql  # pretty-printed
    assert isinstance(parse_one(sql, read="postgres"), exp.Select)


def test_forbidden_node_inside_subquery_rejected():
    with pytest.raises(GuardrailViolationError):
        validate_and_bound_sql(
            "SELECT * FROM orders WHERE id IN (SELECT id FROM orders); DELETE FROM orders",
            "sqlite",
            MAX_ROWS,
        )
