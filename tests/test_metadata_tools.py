"""Metadata tools: ``sync`` (skeleton from the schema), ``check``, ``set``."""

import contextlib
import csv
import sqlite3
from pathlib import Path

import pytest

from chatdb.db_target import TargetDatabase
from chatdb.metadata import MetadataService, MetadataState
from chatdb.metadata_check import CheckReport, Finding, MetadataChecker
from chatdb.metadata_cli import main
from chatdb.metadata_files import (
    COLUMNS_FILE,
    COLUMNS_HEADER,
    GOLDEN_MARKDOWN_FILE,
    TABLES_FILE,
    TABLES_HEADER,
    CuratedCsv,
    MetadataFormatError,
)
from chatdb.metadata_sync import (
    MetadataSynchronizer,
    SyncOptions,
    SyncReport,
    values_allowed_by_check,
)

_TABLES = ["categories", "order_tags", "orders", "products", "shipped_orders"]
_COLUMNS = [
    ("categories", "id"),
    ("categories", "name"),
    ("order_tags", "order_id"),
    ("order_tags", "tag_id"),
    ("order_tags", "note"),
    ("orders", "id"),
    ("orders", "product_id"),
    ("orders", "quantity"),
    ("orders", "ordered_at"),
    ("orders", "status"),
    ("products", "id"),
    ("products", "category_id"),
    ("products", "name"),
    ("products", "price"),
    ("shipped_orders", "id"),
    ("shipped_orders", "product_id"),
    ("shipped_orders", "quantity"),
    ("shipped_orders", "ordered_at"),
    ("shipped_orders", "status"),
]
_SAMPLING = {"sample_values": True, "sample_min_rows": 2, "sample_max_values": 3}


def _rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def _cells(settings) -> dict[tuple[str, str], dict[str, str]]:
    rows = _rows(settings.metadata_dir / COLUMNS_FILE)
    return {(row["table_name"], row["column_name"]): row for row in rows}


def _sync(settings, **options) -> SyncReport:
    return MetadataSynchronizer(settings, TargetDatabase(settings)).sync(SyncOptions(**options))


def _check(settings, **options) -> CheckReport:
    return MetadataChecker(settings, TargetDatabase(settings)).check(**options)


def _text(findings: list[Finding]) -> str:
    return "\n".join(f"{finding.location} {finding.message}" for finding in findings)


def _loaded(settings) -> MetadataState:
    """What ChatDB itself loads from the same directory."""
    service = MetadataService(settings, TargetDatabase(settings).introspect)
    service.reload()
    return service.state


def _alter_database(settings, statements: str) -> None:
    path = settings.database_url.removeprefix("sqlite:///")
    with contextlib.closing(sqlite3.connect(path)) as connection, connection:
        connection.executescript(statements)


# --- sync: what gets written, and what deliberately does not ----------------------


def test_sync_writes_one_row_per_table_and_column_and_invents_nothing(make_db_settings):
    settings = make_db_settings()

    report = _sync(settings)

    assert report.tables_added == _TABLES
    assert report.columns_added == _COLUMNS
    tables = _rows(settings.metadata_dir / TABLES_FILE)
    columns = _rows(settings.metadata_dir / COLUMNS_FILE)
    assert list(tables[0]) == list(TABLES_HEADER)
    assert list(columns[0]) == list(COLUMNS_HEADER)
    assert [(row["table_name"], row["description"], row["synonyms"]) for row in tables] == [
        (name, "", "") for name in _TABLES
    ]
    # SQLite stores no comments, so the only cell the database can fill is the
    # value list that the CHECK constraint on orders.status declares.
    assert all(row["description"] == "" for row in columns)
    assert all(row["business_rules"] == "" for row in columns)
    assert [
        (key, row["example_values"])
        for key, row in _cells(settings).items()
        if row["example_values"]
    ] == [(("orders", "status"), "pending|shipped")]
    assert report.table_comments == report.column_comments == 0
    assert report.columns_undescribed == len(_COLUMNS)


def test_sync_dry_run_writes_nothing(make_db_settings):
    settings = make_db_settings()

    report = _sync(settings, dry_run=True)

    assert report.tables_added == _TABLES and report.columns_added == _COLUMNS
    assert not settings.metadata_dir.exists()


def test_sync_is_idempotent_and_never_touches_curated_rows(make_db_settings):
    settings = make_db_settings()
    synchronizer = MetadataSynchronizer(settings, TargetDatabase(settings))
    synchronizer.sync(SyncOptions())
    CuratedCsv(settings.metadata_dir / COLUMNS_FILE, COLUMNS_HEADER).set_value(
        {"table_name": "orders", "column_name": "status"}, {"description": "Fulfillment state"}
    )
    curated = (settings.metadata_dir / COLUMNS_FILE).read_bytes()
    tables_before = (settings.metadata_dir / TABLES_FILE).read_bytes()

    second = synchronizer.sync(SyncOptions())

    assert second.tables_added == [] and second.columns_added == []
    assert (settings.metadata_dir / COLUMNS_FILE).read_bytes() == curated
    assert (settings.metadata_dir / TABLES_FILE).read_bytes() == tables_before


def test_sync_only_appends_rows_for_tables_and_columns_that_are_new(make_db_settings):
    settings = make_db_settings()
    synchronizer = MetadataSynchronizer(settings, TargetDatabase(settings))
    synchronizer.sync(SyncOptions())
    curated = (settings.metadata_dir / COLUMNS_FILE).read_bytes()
    _alter_database(
        settings,
        "CREATE TABLE returns (id INTEGER PRIMARY KEY, reason TEXT);"
        "ALTER TABLE products ADD COLUMN supplier TEXT;",
    )

    report = synchronizer.sync(SyncOptions())

    assert report.tables_added == ["returns"]
    assert report.columns_added == [
        ("products", "supplier"),
        ("returns", "id"),
        ("returns", "reason"),
    ]
    assert (settings.metadata_dir / COLUMNS_FILE).read_bytes().startswith(curated)


def test_sync_appends_in_the_files_own_column_order_and_line_endings(make_db_settings):
    settings = make_db_settings()
    tables_file = settings.metadata_dir / TABLES_FILE
    tables_file.parent.mkdir()
    original = b"description,table_name,synonyms,notes\r\nOrders hub,orders,,mine\r\n"
    tables_file.write_bytes(original)

    report = _sync(settings)

    assert report.tables_added == [name for name in _TABLES if name != "orders"]
    appended = tables_file.read_bytes()[len(original) :].decode()
    assert appended.startswith(",categories,,\r\n")
    assert appended.endswith("\r\n") and "\n" not in appended.replace("\r\n", "")
    assert _loaded(settings).tables_csv["orders"].description == "Orders hub"


def test_sync_adds_the_missing_line_break_before_appending(make_db_settings):
    settings = make_db_settings()
    tables_file = settings.metadata_dir / TABLES_FILE
    tables_file.parent.mkdir()
    tables_file.write_bytes(b"table_name,description,synonyms\norders,Orders,")

    _sync(settings)

    assert tables_file.read_bytes().startswith(
        b"table_name,description,synonyms\norders,Orders,\ncategories,,\n"
    )


def test_sync_refuses_to_extend_a_file_chatdb_cannot_read(make_db_settings):
    settings = make_db_settings()
    tables_file = settings.metadata_dir / TABLES_FILE
    tables_file.parent.mkdir()
    tables_file.write_text("table;description\norders;Orders\n")  # saved with semicolons

    with pytest.raises(MetadataFormatError, match="'table_name'"):
        _sync(settings)

    assert tables_file.read_text() == "table;description\norders;Orders\n"
    assert not (settings.metadata_dir / COLUMNS_FILE).exists()


# --- sync: values read from the rows (opt-in) ------------------------------------


def test_sync_reads_no_row_data_unless_asked(make_db_settings):
    settings = make_db_settings()

    report = _sync(settings)

    assert report.sampled == []
    assert _cells(settings)[("orders", "quantity")]["example_values"] == ""


def test_sync_samples_short_low_cardinality_values_when_asked(make_db_settings):
    settings = make_db_settings()

    report = _sync(settings, **_SAMPLING)
    cells = _cells(settings)

    assert cells[("orders", "quantity")]["example_values"] == "1|2|3"  # sorted as numbers
    assert cells[("categories", "name")]["example_values"] == "Gadgets|Widgets"
    assert cells[("products", "price")]["example_values"] == "9.99|19.99|49.9"
    # A list the schema declares is complete; it is never replaced by a sample.
    assert cells[("orders", "status")]["example_values"] == "pending|shipped"
    assert ("orders", "status") not in report.sampled


def test_sync_skips_columns_with_too_many_distinct_values(make_db_settings):
    settings = make_db_settings()

    report = _sync(settings, sample_values=True, sample_min_rows=2, sample_max_values=2)

    assert _cells(settings)[("orders", "quantity")]["example_values"] == ""  # three values
    assert ("orders", "quantity") not in report.sampled


def test_sync_does_not_sample_tables_too_small_to_judge(make_db_settings):
    settings = make_db_settings()

    report = _sync(settings, sample_values=True)  # default: skip tables under 200 rows

    assert report.sampled == []
    assert report.small_tables_skipped == len(_TABLES)


def test_sync_honours_the_owners_exclusions(make_db_settings):
    settings = make_db_settings()

    report = _sync(settings, **_SAMPLING, exclude={"orders.quantity", "CATEGORIES"})

    assert ("orders", "quantity") not in report.sampled
    assert ("categories", "name") not in report.sampled
    assert ("products", "price") in report.sampled


@pytest.mark.parametrize(
    ("dialect", "check_sql", "expected"),
    [
        ("sqlite", "status IN ('pending', 'shipped')", ("status", ["pending", "shipped"])),
        ("sqlite", "(\"status\" in ('pending', 'shipped'))", ("status", ["pending", "shipped"])),
        ("sqlite", "kind IN (1, 2, 10)", ("kind", ["1", "2", "10"])),
        (
            "postgres",
            "priority::text = ANY (ARRAY['low'::character varying, "
            "'high'::character varying]::text[])",
            ("priority", ["low", "high"]),
        ),
        ("mysql", "(`priority` in (_utf8mb4'low',_utf8mb4'high'))", ("priority", ["low", "high"])),
        ("sqlite", "quantity > 0", None),
        ("postgres", "total_cents >= 0", None),
        ("sqlite", "status IN ('a', 'b') AND priority IN ('x')", None),
        ("sqlite", "status IN (SELECT code FROM statuses)", None),
        ("sqlite", "status IN (lower(upper('a')), 'b')", None),
        ("sqlite", "this is not (sql", None),
    ],
)
def test_only_a_plain_single_column_in_list_counts_as_a_declared_value_list(
    dialect, check_sql, expected
):
    assert values_allowed_by_check(check_sql, dialect) == expected


# --- check -------------------------------------------------------------------------


def test_check_on_a_fresh_skeleton_lists_what_only_the_owner_can_supply(make_db_settings):
    settings = make_db_settings()
    _sync(settings)

    report = _check(settings)

    assert report.errors == [] and report.warnings == []
    assert report.open_tables == _TABLES
    assert {
        table: [c.column for c in columns] for table, columns in report.open_columns.items()
    } == {table: [column for t, column in _COLUMNS if t == table] for table in _TABLES}
    assert report.described_tables == 0 and report.described_columns == 0


def test_check_lists_only_undescribed_columns_and_shows_what_is_already_known(make_db_settings):
    settings = make_db_settings()
    _sync(settings)
    curated = CuratedCsv(settings.metadata_dir / COLUMNS_FILE, COLUMNS_HEADER)
    curated.set_value(
        {"table_name": "orders", "column_name": "status"}, {"description": "Fulfillment state"}
    )
    curated.set_value(
        {"table_name": "orders", "column_name": "quantity"},
        {"business_rules": "Always at least 1"},
    )

    report = _check(settings)

    assert "orders" in report.open_columns  # the table itself is still undescribed
    assert [c.column for c in report.open_columns["orders"]] == [
        "id",
        "product_id",
        "quantity",
        "ordered_at",
    ]
    quantity = next(c for c in report.open_columns["orders"] if c.column == "quantity")
    assert (quantity.business_rules, quantity.example_values) == ("Always at least 1", "")
    assert report.described_columns == 1
    assert report.columns_with_rules == 1 and report.columns_with_values == 1


def test_check_accepts_a_fully_described_catalog(make_db_settings):
    settings = make_db_settings()
    _sync(settings)
    for table in _TABLES:
        CuratedCsv(settings.metadata_dir / TABLES_FILE, TABLES_HEADER).set_value(
            {"table_name": table}, {"description": f"What {table} holds"}
        )
    for table, column in _COLUMNS:
        CuratedCsv(settings.metadata_dir / COLUMNS_FILE, COLUMNS_HEADER).set_value(
            {"table_name": table, "column_name": column}, {"description": f"Meaning of {column}"}
        )

    report = _check(settings)

    assert report.errors == report.warnings == []
    assert report.open_tables == [] and report.open_columns == {}
    assert (report.described_tables, report.described_columns) == (len(_TABLES), len(_COLUMNS))


def test_check_rejects_a_header_chatdb_would_not_recognise(make_db_settings):
    settings = make_db_settings()
    settings.metadata_dir.mkdir()
    (settings.metadata_dir / COLUMNS_FILE).write_text(
        "table_name;column_name;description;business_rules;example_values\n"
        "orders;status;Fulfillment state;;\n"
    )

    report = _check(settings)

    assert [(f.location, f.severity) for f in report.errors] == [(COLUMNS_FILE, "error")]
    assert "'description'" in report.errors[0].message
    assert report.described_columns == 0  # the hand-written description is silently lost


def test_check_points_at_the_leftover_of_a_broken_hand_edit(make_db_settings):
    settings = make_db_settings()
    settings.metadata_dir.mkdir()
    # A line break typed inside an unquoted field: the editor shows one
    # description, the CSV reader sees two rows.
    (settings.metadata_dir / TABLES_FILE).write_text(
        f"{','.join(TABLES_HEADER)}\norders,Orders\nplaced by customers,\n"
    )

    report = _check(settings)

    assert [(f.location, f.severity) for f in report.errors] == [(f"{TABLES_FILE}:3", "error")]
    assert "unknown table 'placed by customers'" in report.errors[0].message


def test_check_rejects_a_quote_left_open(make_db_settings):
    settings = make_db_settings()
    settings.metadata_dir.mkdir()
    (settings.metadata_dir / TABLES_FILE).write_text(
        f"{','.join(TABLES_HEADER)}\norders,\"Fulfillment state"
    )

    errors = _check(settings).errors

    assert [(f.location, f.severity) for f in errors] == [(TABLES_FILE, "error")]
    assert "not valid CSV near line 2 (unexpected end of data)" in errors[0].message


def test_check_names_the_file_that_stops_chatdb_from_loading_any_metadata(make_db_settings):
    settings = make_db_settings()
    settings.metadata_dir.mkdir()
    (settings.metadata_dir / "rules.md").write_bytes("caf\xe9 rules".encode("latin-1"))

    report = _check(settings)

    assert report.loaded is False
    assert [(f.location, f.severity) for f in report.errors] == [("rules.md", "error")]
    assert "cannot be read" in report.errors[0].message
    assert "ChatDB loads no metadata at all" in report.errors[0].message


def test_check_flags_identifiers_chatdb_would_ignore_and_suggests_the_right_one(make_db_settings):
    settings = make_db_settings()
    _sync(settings)
    CuratedCsv(settings.metadata_dir / TABLES_FILE, TABLES_HEADER).append(
        [{"table_name": "Oders", "description": "Orders", "synonyms": ""}]
    )
    CuratedCsv(settings.metadata_dir / COLUMNS_FILE, COLUMNS_HEADER).append(
        [
            {"table_name": "oders", "column_name": "status", "description": "Typo table"},
            {"table_name": "orders", "column_name": "statu", "description": "Typo column"},
            {"table_name": "orders", "column_name": "statu", "description": "Same typo, twice"},
        ]
    )

    errors = _text(_check(settings).errors)

    assert "tables.csv:7 unknown table 'Oders'; did you mean 'orders'?" in errors
    assert "columns.csv:21 unknown table 'oders'; did you mean 'orders'?" in errors
    assert "columns.csv:22 unknown column 'orders.statu'; did you mean 'orders.status'?" in errors
    assert "— 2 row(s) ignored by ChatDB" in errors


def test_check_flags_rows_without_an_identifier(make_db_settings):
    settings = make_db_settings()
    _sync(settings)
    CuratedCsv(settings.metadata_dir / COLUMNS_FILE, COLUMNS_HEADER).append(
        [{"table_name": "", "column_name": "status", "description": "Orphan"}]
    )

    errors = _text(_check(settings).errors)

    assert "has no table_name or column_name; ChatDB skips it" in errors


@pytest.mark.parametrize(
    "cell",
    [
        "TODO",
        "TBD: ask the owner",
        "<describe this column>",
        "???",
        "to be defined",
        "N/A",
        "unknown",
        "-",
    ],
)
def test_check_rejects_placeholder_text_that_would_reach_the_llm_as_fact(make_db_settings, cell):
    settings = make_db_settings()
    _sync(settings)
    CuratedCsv(settings.metadata_dir / COLUMNS_FILE, COLUMNS_HEADER).set_value(
        {"table_name": "orders", "column_name": "status"}, {"description": cell}
    )

    report = _check(settings)

    line = _COLUMNS.index(("orders", "status")) + 2  # header + the rows before it
    assert [(f.location, f.severity) for f in report.errors] == [
        (f"{COLUMNS_FILE}:{line}", "error")
    ]
    assert "placeholder" in report.errors[0].message


def test_check_accepts_real_text_that_merely_resembles_a_placeholder(make_db_settings):
    settings = make_db_settings()
    _sync(settings)
    curated = CuratedCsv(settings.metadata_dir / COLUMNS_FILE, COLUMNS_HEADER)
    curated.set_value(
        {"table_name": "products", "column_name": "name"},
        {"description": "Todo list items we sell"},
    )
    curated.set_value(
        {"table_name": "orders", "column_name": "status"},
        {
            "business_rules": "Price must stay < 100 and stock > 0 to be listed",
            "example_values": "pending|TBD|shipped",
        },
    )

    assert _check(settings).errors == []


def test_check_warns_about_duplicates_and_columns_chatdb_ignores(make_db_settings):
    settings = make_db_settings()
    _sync(settings)
    tables_file = settings.metadata_dir / TABLES_FILE
    tables_file.write_text(
        "table_name,description,synonyms,notes\norders,First,,keep\norders,Second,,mine\n"
    )

    warnings = _text(_check(settings).warnings)

    assert "'orders' is described more than once; ChatDB uses this last row" in warnings
    assert "column(s) 'notes' are ignored by ChatDB" in warnings
    assert _loaded(settings).tables_csv["orders"].description == "Second"


def test_check_warns_about_a_comma_that_was_left_unquoted(make_db_settings):
    settings = make_db_settings()
    _sync(settings)
    columns_file = settings.metadata_dir / COLUMNS_FILE
    with columns_file.open("a", encoding="utf-8") as handle:
        # Six values for five columns: ChatDB reads the description cut short at
        # the comma and shifts the rest of the row one column to the left.
        handle.write("orders,status,Fulfillment state, pending or shipped,,pending|shipped\n")

    warnings = _text(_check(settings).warnings)

    line = len(_COLUMNS) + 2
    assert f"{COLUMNS_FILE}:{line}" in warnings
    assert "1 more value(s) than the header has columns" in warnings


_GOOD_EXAMPLE = (
    "### Orders per status\n```sql\nSELECT status, COUNT(*) AS n FROM orders GROUP BY status\n```\n"
)


def test_check_runs_golden_examples_that_pass_the_guardrail(make_db_settings):
    settings = make_db_settings()
    settings.metadata_dir.mkdir()
    (settings.metadata_dir / GOLDEN_MARKDOWN_FILE).write_text(_GOOD_EXAMPLE)

    report = _check(settings)

    assert report.errors == [] and report.golden_examples == 1


def test_check_rejects_a_golden_example_the_guardrail_rejects(make_db_settings):
    settings = make_db_settings()
    settings.metadata_dir.mkdir()
    (settings.metadata_dir / GOLDEN_MARKDOWN_FILE).write_text(
        _GOOD_EXAMPLE + "### Delete orders\n```sql\nDELETE FROM orders\n```\n"
    )

    errors = _check(settings).errors

    assert len(errors) == 1
    assert errors[0].location == "golden example 'Delete orders'"
    assert "guardrail rejects" in errors[0].message


def test_check_rejects_a_golden_example_that_fails_on_the_database(make_db_settings):
    settings = make_db_settings()
    settings.metadata_dir.mkdir()
    (settings.metadata_dir / GOLDEN_MARKDOWN_FILE).write_text(
        "### Orders\n```sql\nSELECT nonexistent FROM orders\n```\n"
    )

    assert "fails on the database" in _text(_check(settings).errors)
    assert _check(settings, execute_golden=False).errors == []


def test_check_rejects_golden_headings_without_a_sql_block_of_their_own(make_db_settings):
    settings = make_db_settings()
    settings.metadata_dir.mkdir()
    (settings.metadata_dir / GOLDEN_MARKDOWN_FILE).write_text(
        "# Golden examples\n\n### Revenue by category\nSome prose left in between.\n\n"
        "### No SQL here\n\n```sql\nSELECT status FROM orders\n```\n"
    )

    errors = _text(_check(settings).errors)

    assert "2 `###` headings but 1 examples parsed" in errors


def test_check_warns_when_a_golden_example_can_never_be_used(make_db_settings):
    settings = make_db_settings()
    settings.metadata_dir.mkdir()
    (settings.metadata_dir / GOLDEN_MARKDOWN_FILE).write_text(
        "### Nothing\n```sql\nSELECT 1\n```\n"
    )

    warnings = _text(_check(settings).warnings)

    assert "names no table of this schema, so ChatDB never attaches it" in warnings


def test_check_warns_about_files_that_are_not_business_documentation(make_db_settings):
    settings = make_db_settings()
    settings.metadata_dir.mkdir()
    (settings.metadata_dir / "questions.md").write_text("1. What counts as revenue?\n")
    (settings.metadata_dir / "rules.md").write_text("# Rules\n\nTODO: write them\n")
    (settings.metadata_dir / "archive").mkdir()
    (settings.metadata_dir / "archive" / "old.md").write_text("outdated rules\n")

    warnings = _text(_check(settings).warnings)

    assert "questions.md" in warnings and "working notes" in warnings
    assert "rules.md" in warnings and "'TODO'" in warnings
    assert "archive/old.md" in warnings and "is not loaded" in warnings


def test_check_warns_when_documentation_is_sent_with_every_question(make_db_settings):
    settings = make_db_settings()
    settings.metadata_dir.mkdir()
    (settings.metadata_dir / "rules.md").write_text("x" * 12_001)

    warnings = _text(_check(settings).warnings)

    assert "12,001 characters are appended to every single question" in warnings


# --- set: recording the owner's answers ---------------------------------------------


def test_set_creates_the_file_and_the_row_when_missing(tmp_path):
    path = tmp_path / COLUMNS_FILE

    changed = CuratedCsv(path, COLUMNS_HEADER).set_value(
        {"table_name": "orders", "column_name": "status"},
        {"business_rules": "Only 'shipped' counts"},
    )

    assert changed is True
    assert _rows(path) == [
        {
            "table_name": "orders",
            "column_name": "status",
            "description": "",
            "business_rules": "Only 'shipped' counts",
            "example_values": "",
        }
    ]


def test_set_quotes_difficult_values_and_leaves_other_rows_alone(tmp_path):
    path = tmp_path / COLUMNS_FILE
    curated = CuratedCsv(path, COLUMNS_HEADER)
    curated.append([{"table_name": "orders", "column_name": "id", "description": "Identifier"}])
    untouched_line = path.read_bytes().splitlines(keepends=True)[1]
    rules = "Only \"shipped\" counts, never 'pending'.\nCancelled orders are excluded."

    curated.set_value({"table_name": "orders", "column_name": "status"}, {"business_rules": rules})

    lines = path.read_bytes().splitlines(keepends=True)
    assert lines[1] == untouched_line
    assert _rows(path)[1]["business_rules"] == rules


def test_set_reports_when_the_value_is_already_there(tmp_path):
    curated = CuratedCsv(tmp_path / COLUMNS_FILE, COLUMNS_HEADER)
    key = {"table_name": "orders", "column_name": "status"}
    curated.set_value(key, {"description": "Fulfillment state"})

    assert curated.set_value(key, {"description": "Fulfillment state"}) is False


def test_set_keeps_the_files_encoding_marker_and_line_endings(tmp_path):
    path = tmp_path / TABLES_FILE
    path.write_bytes(b"\xef\xbb\xbftable_name,description,synonyms\r\norders,Orders,\r\n")

    CuratedCsv(path, TABLES_HEADER).set_value({"table_name": "orders"}, {"synonyms": "purchases"})

    assert path.read_bytes() == (
        b"\xef\xbb\xbftable_name,description,synonyms\r\norders,Orders,purchases\r\n"
    )


def test_set_refuses_a_field_the_file_does_not_have(tmp_path):
    path = tmp_path / TABLES_FILE
    path.write_text("table_name,description\norders,Orders\n")

    with pytest.raises(MetadataFormatError, match="'synonyms'"):
        CuratedCsv(path, TABLES_HEADER).set_value(
            {"table_name": "orders"}, {"synonyms": "purchases"}
        )


def test_values_written_by_set_reach_chatdb_unchanged(make_db_settings):
    settings = make_db_settings()
    _sync(settings)
    rules = "Only 'shipped' counts as revenue, 'pending' does not.\nCancelled orders are excluded."
    CuratedCsv(settings.metadata_dir / COLUMNS_FILE, COLUMNS_HEADER).set_value(
        {"table_name": "orders", "column_name": "status"}, {"business_rules": rules}
    )

    assert _loaded(settings).columns_csv[("orders", "status")].business_rules == rules


# --- command line -------------------------------------------------------------------


def _run(capsys, *argv: str) -> tuple[int, str]:
    code = main(list(argv))
    return code, capsys.readouterr().out


def test_cli_sync_check_set_round_trip(make_db_settings, capsys):
    settings = make_db_settings()
    location = [
        "--database-url",
        settings.database_url,
        "--metadata-dir",
        str(settings.metadata_dir),
    ]

    code, out = _run(capsys, "sync", *location)

    assert code == 0
    assert f"{TABLES_FILE}: created with {len(_TABLES)} row(s)" in out
    assert f"{COLUMNS_FILE}: created with {len(_COLUMNS)} row(s)" in out
    assert "1 declared value list(s)" in out
    assert f"Left empty for the owner: {len(_COLUMNS)} column description(s)" in out

    code, out = _run(capsys, "check", *location)

    assert code == 0
    assert "OPEN ITEMS" in out and "orders.status   [values: pending|shipped]" in out
    assert (
        f"OK: 0 error(s), 0 warning(s); 0/{len(_TABLES)} tables and 0/{len(_COLUMNS)} columns "
        "described" in out
    )

    code, out = _run(
        capsys,
        "set-column",
        "--metadata-dir",
        str(settings.metadata_dir),
        "--table",
        "orders",
        "--column",
        "status",
        "--description",
        "Fulfillment state",
    )

    assert code == 0 and f"{COLUMNS_FILE}: orders.status description = 'Fulfillment state'" in out

    code, out = _run(capsys, "check", *location, "--brief")

    assert code == 0
    assert (
        f"OPEN ITEMS — {len(_TABLES)} table(s) and {len(_COLUMNS) - 1} column(s) "
        "have no description" in out
    )
    assert code == 0 and "columns without a description" not in out

    code, out = _run(capsys, "sync", *location)

    assert code == 0 and f"{TABLES_FILE}: already covers the schema" in out


def test_cli_exits_with_an_error_code_when_check_finds_errors(make_db_settings, capsys):
    settings = make_db_settings()
    settings.metadata_dir.mkdir()
    (settings.metadata_dir / COLUMNS_FILE).write_text(
        f"{','.join(COLUMNS_HEADER)}\norders,statu,Typo,,\n"
    )

    code, out = _run(
        capsys,
        "check",
        "--database-url",
        settings.database_url,
        "--metadata-dir",
        str(settings.metadata_dir),
    )

    assert code == 1
    assert "FAILED: 1 error(s)" in out and "did you mean 'orders.status'?" in out


def test_cli_reports_a_missing_database_url(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)  # no .env here
    monkeypatch.delenv("DATABASE_URL", raising=False)

    assert main(["sync"]) == 2

    assert "DATABASE_URL" in capsys.readouterr().err


def test_cli_reports_a_file_chatdb_cannot_read(make_db_settings, capsys):
    settings = make_db_settings()
    settings.metadata_dir.mkdir()
    (settings.metadata_dir / TABLES_FILE).write_text("table;description\norders;Orders\n")

    code = main(
        [
            "sync",
            "--database-url",
            settings.database_url,
            "--metadata-dir",
            str(settings.metadata_dir),
        ]
    )

    assert code == 2 and "'table_name'" in capsys.readouterr().err


def test_cli_rejects_non_positive_counts(make_db_settings):
    with pytest.raises(SystemExit):
        main(
            ["sync", "--database-url", make_db_settings().database_url, "--sample-max-values", "0"]
        )


def test_cli_set_options_are_exactly_the_documented_ones(tmp_path, capsys):
    location = ["set-column", "--metadata-dir", str(tmp_path)]

    # `--table` and `--column` are the real options, not abbreviations of other names.
    assert (
        main([*location, "--table", "orders", "--column", "status", "--description", "State"]) == 0
    )

    mistyped = (
        ["--table-name", "orders", "--column", "status", "--description", "x"],
        ["--table", "orders", "--column", "status", "--desc", "x"],
    )
    for arguments in mistyped:
        with pytest.raises(SystemExit):
            main([*location, *arguments])


def test_cli_set_requires_at_least_one_value(tmp_path, capsys):
    code = main(
        [
            "set-table",
            "--metadata-dir",
            str(tmp_path),
            "--table",
            "orders",
        ]
    )

    assert code == 2 and "nothing to set" in capsys.readouterr().err
    assert not (tmp_path / TABLES_FILE).exists()
