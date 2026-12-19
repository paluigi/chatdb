"""The SQL in the ``chatdb-metadata`` skill must run, because agents copy it verbatim.

Every query in ``references/without-the-cli.md`` is executed against the matching
engine through ChatDB's own locked read-only connection, which also proves the
document's claim that the queries only read.
"""

import re
from pathlib import Path

from chatdb.config import DatabaseSettings
from chatdb.db_target import TargetDatabase

_REFERENCE = Path(__file__).parent.parent / ".agents" / "skills" / "chatdb-metadata" / "references"
_ENGINE_HEADINGS = {"postgres": "PostgreSQL", "mysql": "MySQL", "sqlite": "SQLite"}
_SQL_BLOCK = re.compile(r"```sql\n(.*?)\n```", re.DOTALL)
_GUIDE = "without-the-cli.md"


def _section(number: str) -> str:
    """The text of the ``## <number>.`` section of the guide."""
    parts = re.split(r"^## ", (_REFERENCE / _GUIDE).read_text(), flags=re.MULTILINE)
    return next(part for part in parts[1:] if part.startswith(number))


def _engine_queries(number: str, engine: str) -> list[str]:
    """The ```sql blocks of one engine's ```###``` part of a section."""
    parts = re.split(r"^### ", _section(number), flags=re.MULTILINE)
    return _SQL_BLOCK.findall(next(part for part in parts[1:] if part.startswith(engine)))


def _every_name(target: TargetDatabase) -> set[str]:
    catalog = target.introspect()
    return {
        f"{name}.{column.name}"
        for name, table in catalog.tables.items()
        for column in table.columns
    }


def test_introspection_queries_run_read_only_and_match_what_chatdb_sees(server):
    dialect, settings = server
    target = TargetDatabase(settings)
    tables, columns, *constraint_queries = _engine_queries("1.", _ENGINE_HEADINGS[dialect])

    _, rows = target.execute(tables)
    assert {row["table_name"] for row in rows} == set(target.introspect().tables)
    kinds = {row["kind"] for row in rows}
    assert kinds == ({"table", "view"} if dialect == "postgres" else {"BASE TABLE", "VIEW"})

    # The documented column query lists one table; customers is the one carrying a comment.
    _, rows = target.execute(columns.replace("'orders'", "'customers'"))
    country_code = next(row for row in rows if row["column_name"] == "country_code")
    assert country_code["comment"] == "ISO 3166-1 alpha-2 country code"

    constraint_rows = [row for query in constraint_queries for row in target.execute(query)[1]]
    # MySQL adds backticks and backslash escapes; neither is part of the values.
    definitions = "\n".join(str(value) for row in constraint_rows for value in row.values())
    definitions = definitions.replace("\\", "").replace("`", "")
    assert "'low'" in definitions and "'high'" in definitions  # a value list ...
    assert "total_cents >= 0" in definitions  # ... next to a range, which is not one
    if dialect == "postgres":  # the first query returns the enum labels instead of a CHECK
        enum_rows = target.execute(constraint_queries[0])[1]
        assert [row["value"] for row in enum_rows] == [
            "pending",
            "shipped",
            "delivered",
            "cancelled",
        ]


def test_name_list_query_returns_exactly_what_chatdb_sees(server):
    dialect, settings = server
    target = TargetDatabase(settings)
    (query,) = _engine_queries("2.", _ENGINE_HEADINGS[dialect])

    _, rows = target.execute(query)

    assert {row["name"] for row in rows} == _every_name(target)


def test_view_definition_query_returns_the_stored_definition(server):
    dialect, settings = server
    target = TargetDatabase(settings)
    (query,) = _engine_queries("3.", _ENGINE_HEADINGS[dialect])

    _, rows = target.execute(query)

    definition = " ".join(str(value) for row in rows for value in row.values())
    assert "'shipped'" in definition and "'delivered'" in definition


def test_sqlite_queries_run_read_only_and_match_what_chatdb_sees(target_db_path, tmp_path):
    settings = DatabaseSettings(database_url=f"sqlite:///{target_db_path}", metadata_dir=tmp_path)
    target = TargetDatabase(settings)

    (objects,) = _engine_queries("1.", "SQLite")
    _, rows = target.execute(objects)
    assert {row["name"] for row in rows} == set(target.introspect().tables)
    assert "CHECK" in next(row["sql"] for row in rows if row["name"] == "orders")
    for pragma in ('PRAGMA table_info("orders")', 'PRAGMA foreign_key_list("orders")'):
        assert target.execute(pragma)[1]

    (names,) = _engine_queries("2.", "SQLite")
    _, rows = target.execute(names)
    assert {row["name"] for row in rows} == _every_name(target)

    (views,) = _engine_queries("3.", "SQLite")
    _, rows = target.execute(views)
    assert [row["sql"] for row in rows] == [
        "CREATE VIEW shipped_orders AS SELECT * FROM orders WHERE status = 'shipped'"
    ]


def test_sampling_queries_run(server):
    """Section 5 is written for PostgreSQL/SQLite; MySQL needs backticks for every name."""
    dialect, settings = server
    target = TargetDatabase(settings)
    (block,) = _SQL_BLOCK.findall(_section("5."))
    quoting = str.maketrans({'"': "`"}) if dialect == "mysql" else {}
    count, distinct = (
        query.strip().translate(quoting) for query in block.split(";") if query.strip()
    )

    # Two rows is far below the documented threshold of 200: the table must not be sampled.
    assert int(next(iter(target.execute(count)[1][0].values()))) == 2
    values = [row["status"] for row in target.execute(distinct)[1]]
    assert sorted(values) == ["pending", "shipped"]
