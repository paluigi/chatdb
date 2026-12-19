"""Deterministic read-only SQL validation and row-limit enforcement.

Everything the LLM produces must pass through :func:`validate_and_bound_sql`
before it is allowed anywhere near the target database. The guarantees are
purely syntactic (AST inspection), independent of the LLM's intentions:

1. Exactly one statement.
2. Root must be a SELECT (optionally wrapped in parentheses) or a set
   operation of SELECTs (UNION / INTERSECT / EXCEPT).
3. No forbidden node anywhere in the AST (writes, DDL, session commands...).
4. The outer query always carries a literal ``LIMIT <= max_rows``.
"""

import re

import sqlglot
from sqlglot import exp


class GuardrailViolationError(ValueError):
    """Raised when SQL fails read-only or structure validation."""


# Spec section 5.2 forbidden node list. ``Truncate`` is ``TruncateTable`` in
# sqlglot; classes are resolved dynamically so renamed/missing nodes in future
# sqlglot versions degrade gracefully instead of crashing validation.
_FORBIDDEN_NODE_NAMES = (
    "Insert",
    "Update",
    "Delete",
    "Drop",
    "Alter",
    "TruncateTable",
    "Create",
    "Command",
    "Grant",
    "Revoke",
    "Into",
    "Copy",
    "LoadData",
    "Merge",
    "Replace",
    "Set",
    "Pragma",
    "Attach",
    "Detach",
)
FORBIDDEN_NODES: tuple[type[exp.Expression], ...] = tuple(
    cls for name in _FORBIDDEN_NODE_NAMES if isinstance(cls := getattr(exp, name, None), type)
)

_FENCE_RE = re.compile(r"```[a-zA-Z]*\s*(.*?)\s*```", re.DOTALL)


def strip_markdown_fences(raw: str) -> str:
    """Remove accidental ````` ```sql ... ``` ````` wrappers from LLM output."""
    if "```" in raw:
        match = _FENCE_RE.search(raw)
        if match:
            return match.group(1).strip()
        return raw.replace("```", "").strip()
    return raw.strip()


def _iter_nodes(expression: exp.Expression):
    """Yield AST nodes, normalizing sqlglot versions that yield (node, parent, key)."""
    for item in expression.walk():
        yield item[0] if isinstance(item, tuple) else item


def _reject_multiple_statements(sql: str, dialect: str) -> exp.Expression:
    statements = [s for s in sqlglot.parse(sql, read=dialect) if s is not None]
    if not statements:
        raise GuardrailViolationError("No SQL statement found in model output.")
    if len(statements) != 1:
        raise GuardrailViolationError(
            f"Expected exactly one SQL statement, got {len(statements)} "
            "(multi-statement queries are not allowed)."
        )
    return statements[0]


def _as_bare_query(root: exp.Expression) -> exp.Select | exp.Union:
    """Validate the root node type; unwrap redundant parenthesization."""
    if isinstance(root, exp.Subquery):
        root = root.this
    if not isinstance(root, (exp.Select, exp.Union)):
        raise GuardrailViolationError(
            f"Only read-only SELECT queries are allowed, got {type(root).__name__}."
        )
    return root


def _enforce_limit(query: exp.Select | exp.Union, max_rows: int) -> exp.Select | exp.Union:
    """Inject a LIMIT if missing; clamp literal limits above ``max_rows``.

    Non-literal (e.g. parameterized) limits are always overwritten.
    """
    limit_node = query.args.get("limit")
    if isinstance(limit_node, exp.Limit):
        value = limit_node.expression
        if isinstance(value, exp.Literal) and value.is_int and int(value.this) <= max_rows:
            return query  # user-supplied limit already within bounds
    return query.limit(max_rows)  # missing, too large, or non-literal


def validate_and_bound_sql(raw_sql: str, dialect: str, max_rows: int) -> str:
    """Validate ``raw_sql`` as a single read-only query and return it bounded.

    Returns the pretty-printed, validated SQL (with enforced ``LIMIT``) in the
    target dialect — the exact statement that will be executed and displayed.

    Raises:
        GuardrailViolationError: on any write/DDL/command construct, multiple
            statements, unparseable output, or missing SQL.
    """
    sql = strip_markdown_fences(raw_sql)
    try:
        root = _reject_multiple_statements(sql, dialect)
    except sqlglot.errors.ParseError as error:
        raise GuardrailViolationError(f"Could not parse SQL: {error}") from error

    query = _as_bare_query(root)

    for node in _iter_nodes(query):
        if isinstance(node, FORBIDDEN_NODES):
            raise GuardrailViolationError(
                f"Forbidden SQL construct {type(node).__name__}: {node.sql(dialect=dialect)!r}. "
                "Only read-only SELECT queries are allowed."
            )

    bounded = _enforce_limit(query, max_rows)
    return bounded.sql(dialect=dialect, pretty=True)
