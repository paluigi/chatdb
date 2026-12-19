"""MetadataService: file ingestion, context assembly, two-stage routing."""

import asyncio
from pathlib import Path

import pytest

from chatdb.config import DatabaseSettings
from chatdb.db_target import ColumnInfo, ForeignKey, SchemaCatalog, TableSchema
from chatdb.metadata import MetadataReadError, MetadataService, MetadataState

_COLUMNS = {
    "orders": [
        ("id", "INTEGER", True),
        ("status", "TEXT", False),
        ("product_id", "INTEGER", False),
    ],
    "products": [("id", "INTEGER", True), ("price", "REAL", False)],
    "categories": [("id", "INTEGER", True), ("name", "TEXT", False)],
}


def make_catalog(table_names: list[str]) -> SchemaCatalog:
    catalog = SchemaCatalog()
    for name in table_names:
        default = [("id", "INTEGER", True), ("name", "TEXT", False)]
        catalog.tables[name] = TableSchema(
            name=name,
            columns=[
                ColumnInfo(name=column, type=type_, nullable=not pk, default=None, primary_key=pk)
                for column, type_, pk in _COLUMNS.get(name, default)
            ],
            foreign_keys=[ForeignKey("id", "dim_0", "id")] if name.startswith("fact_") else [],
        )
    return catalog


def write_metadata_files(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "tables.csv").write_text(
        "table_name,description,synonyms\n"
        "orders,One row per customer order,purchases\n"
        "products,Catalog of sellable items,sku\n"
    )
    (directory / "columns.csv").write_text(
        "table_name,column_name,description,business_rules,example_values\n"
        "orders,status,Fulfillment state,Only these values count as sold: shipped,shipped|pending\n"
        "products,price,Net unit price in EUR,VAT excluded,9.99\n"
    )
    (directory / "business_rules.md").write_text(
        "# Business rules\n\nRevenue = sum(price * quantity) and only shipped orders count.\n"
    )
    (directory / "golden_examples.md").write_text(
        "### Revenue per category\n"
        "```sql\n"
        "SELECT c.name, SUM(p.price * o.quantity) AS revenue\n"
        "FROM orders o JOIN products p ON p.id = o.product_id "
        "JOIN categories c ON c.id = p.category_id GROUP BY c.name\n"
        "```\n"
    )


def make_service(tmp_path: Path, table_names: list[str]) -> MetadataService:
    write_metadata_files(tmp_path / "metadata")
    catalog = make_catalog(table_names)
    service = MetadataService(_settings(tmp_path), catalog_provider=lambda: catalog)
    service.reload()
    return service


def _settings(tmp_path: Path) -> DatabaseSettings:
    return DatabaseSettings(database_url="sqlite:///:memory:", metadata_dir=tmp_path / "metadata")


def test_small_schema_context_assembles_everything(tmp_path):
    service = make_service(tmp_path, ["categories", "orders", "products"])
    context = asyncio.run(service.build_context("revenue by category", [], None))

    assert "TABLE orders" in context
    assert "Description: One row per customer order" in context
    assert "Synonyms: purchases" in context
    assert "Only these values count as sold: shipped" in context  # columns.csv annotation
    assert "examples: shipped|pending" in context
    assert "Revenue = sum(price * quantity)" in context  # business_rules.md
    assert "SELECT c.name, SUM(p.price * o.quantity)" in context  # golden example SQL


def test_routing_prunes_large_schema(tmp_path):
    tables = [f"fact_{i}" for i in range(10)] + [f"dim_{i}" for i in range(8)]
    service = make_service(tmp_path, tables)
    assert service.table_count == 18  # above routing threshold

    async def complete(prompt: str) -> str:
        assert "Table directory" in prompt
        return '["fact_0", "fact_1"]'

    context = asyncio.run(service.build_context("sales in fact_0", [], complete))
    assert "TABLE fact_0" in context
    assert "TABLE fact_1" in context
    assert "TABLE dim_0" in context  # FK-connected table pulled in automatically
    assert "TABLE dim_1" not in context
    assert "TABLE fact_9" not in context


def test_routing_garbage_response_falls_back_to_all_tables(tmp_path):
    tables = [f"t{i}" for i in range(20)]
    service = make_service(tmp_path, tables)

    async def complete(prompt: str) -> str:
        return "I cannot answer that."

    context = asyncio.run(service.build_context("anything", [], complete))
    assert context.count("TABLE t") == 20


def test_reload_picks_up_edited_files(tmp_path):
    service = make_service(tmp_path, ["orders"])
    (tmp_path / "metadata" / "tables.csv").write_text(
        "table_name,description,synonyms\norders,Edited description,\n"
    )
    service.reload()
    assert "Edited description" in service.compact_directory()


# --- the files are edited by hand: loading has to be forgiving ---------------------


def _load(tmp_path: Path, files: dict[str, str | bytes]) -> MetadataState:
    directory = tmp_path / "metadata"
    directory.mkdir(exist_ok=True)
    for name, content in files.items():
        path = directory / name
        path.write_bytes(content if isinstance(content, bytes) else content.encode())

    service = MetadataService(_settings(tmp_path), catalog_provider=SchemaCatalog)
    service.reload()
    return service.state


def test_short_rows_and_absent_columns_read_as_empty_instead_of_breaking_the_load(tmp_path):
    # Regression: one hand-edited row with too few fields used to fail the whole reload.
    state = _load(
        tmp_path,
        {
            "tables.csv": "table_name,description,synonyms\norders,Orders\nproducts,,items\n",
            "columns.csv": (
                "table_name,column_name,description,business_rules,example_values\n"
                "orders,status,Fulfillment state\n"
            ),
        },
    )

    assert state.tables_csv["orders"].description == "Orders"
    assert state.tables_csv["orders"].synonyms == ""
    assert state.tables_csv["products"].synonyms == "items"
    assert state.columns_csv[("orders", "status")].description == "Fulfillment state"
    assert state.columns_csv[("orders", "status")].business_rules == ""


def test_a_file_without_the_optional_columns_still_loads(tmp_path):
    state = _load(tmp_path, {"tables.csv": "table_name,description\norders,Orders\n"})

    assert state.tables_csv["orders"].description == "Orders"
    assert state.tables_csv["orders"].synonyms == ""


def test_unreadable_file_is_named_in_the_error(tmp_path):
    with pytest.raises(MetadataReadError, match=r"rules\.md cannot be read"):
        _load(
            tmp_path,
            {
                "rules.md": "caf\xe9".encode("latin-1"),
                "tables.csv": "table_name,description,synonyms\norders,Orders,\n",
            },
        )


def test_byte_order_mark_left_by_windows_editors_is_ignored(tmp_path):
    state = _load(tmp_path, {"rules.md": b"\xef\xbb\xbf# Rules\r\nRevenue excludes VAT.\r\n"})

    assert state.markdown_docs == [("rules.md", "# Rules\nRevenue excludes VAT.\n")]
