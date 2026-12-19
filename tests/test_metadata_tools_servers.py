"""Metadata tools against real PostgreSQL / MySQL servers (opt-in, see ``server``)."""

from chatdb.db_target import TargetDatabase
from chatdb.metadata import MetadataService
from chatdb.metadata_check import MetadataChecker
from chatdb.metadata_cli import main
from chatdb.metadata_files import (
    COLUMNS_FILE,
    COLUMNS_HEADER,
    TABLES_FILE,
    TABLES_HEADER,
    CuratedCsv,
)
from chatdb.metadata_sync import MetadataSynchronizer, SyncOptions

_STATUSES = "pending|shipped|delivered|cancelled"


def _fresh(server, tmp_path):
    """The same server, an empty metadata directory."""
    dialect, settings = server
    return dialect, settings.model_copy(update={"metadata_dir": tmp_path / "metadata"})


def _synced(server, tmp_path):
    """The same server, a metadata directory holding a freshly generated skeleton."""
    dialect, settings = _fresh(server, tmp_path)
    target = TargetDatabase(settings)
    MetadataSynchronizer(settings, target).sync(SyncOptions())
    return dialect, settings, target


def _values(settings, filename: str, header: tuple[str, ...]) -> list[dict[str, str]]:
    return [row.values for row in CuratedCsv(settings.metadata_dir / filename, header).read()]


def _cells(settings) -> dict[tuple[str, str], dict[str, str]]:
    return {
        (row["table_name"], row["column_name"]): row
        for row in _values(settings, COLUMNS_FILE, COLUMNS_HEADER)
    }


def test_sync_copies_what_the_server_states_and_nothing_else(server, tmp_path):
    dialect, settings, _ = _synced(server, tmp_path)

    tables = {row["table_name"]: row for row in _values(settings, TABLES_FILE, TABLES_HEADER)}
    cells = _cells(settings)

    assert tables["customers"]["description"] == "Registered customer accounts."
    assert tables["orders"]["description"] == "One row per customer order header"
    assert cells[("customers", "country_code")]["description"] == "ISO 3166-1 alpha-2 country code"
    # PostgreSQL declares it as an enum type, MySQL as a CHECK constraint.
    assert cells[("orders", "status")]["example_values"] == _STATUSES
    assert cells[("orders", "priority")]["example_values"] == "low|high"
    # A range check is not a value list.
    assert cells[("orders", "total_cents")]["example_values"] == ""
    # On PostgreSQL the view column has the same enum type, but the view's definition
    # lets only two of the four labels occur: the type's list would misstate it.
    assert cells[("shipped_orders", "status")]["example_values"] == ""
    assert cells[("order_items", "quantity")]["example_values"] == ""
    # Nothing the server does not state is filled in.
    assert {key for key, cell in cells.items() if cell["description"]} == {
        ("customers", "country_code")
    }
    assert all(row["synonyms"] == "" for row in tables.values())
    assert all(cell["business_rules"] == "" for cell in cells.values())
    assert {name for name, row in tables.items() if row["description"]} == {"customers", "orders"}


def test_check_accepts_a_fresh_skeleton(server, tmp_path):
    dialect, settings, target = _synced(server, tmp_path)

    report = MetadataChecker(settings, target).check()

    assert report.errors == [] and report.warnings == []
    assert (report.described_tables, report.described_columns) == (2, 1)


def test_set_round_trips_mixed_case_identifiers_through_the_loader(server, tmp_path):
    dialect, settings, target = _synced(server, tmp_path)

    CuratedCsv(settings.metadata_dir / COLUMNS_FILE, COLUMNS_HEADER).set_value(
        {"table_name": "MixedCase", "column_name": "SomeCol"},
        {"description": "Free-text note, with a comma"},
    )

    service = MetadataService(settings, target.introspect)
    service.reload()
    assert (
        service.state.columns_csv[("MixedCase", "SomeCol")].description
        == "Free-text note, with a comma"
    )
    assert MetadataChecker(settings, target).check().errors == []


def test_cli_sync_then_check_on_a_real_server(server, tmp_path, capsys):
    dialect, settings = _fresh(server, tmp_path)
    location = [
        "--database-url",
        settings.database_url,
        "--metadata-dir",
        str(settings.metadata_dir),
    ]

    assert main(["sync", *location]) == 0
    assert main(["check", *location, "--brief"]) == 0

    out = capsys.readouterr().out
    assert f"ChatDB metadata sync — {dialect}" in out
    assert "OK: 0 error(s)" in out
