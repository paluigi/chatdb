"""The dependency-free validator shipped with the ``chatdb-metadata`` skill.

It is a second implementation of the format rules (it cannot import the package),
so these tests keep it honest: it must run on the standard library alone, agree
with the app's loader where their rules overlap, and accept what the real tools
produce.
"""

import ast
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from chatdb.config import DatabaseSettings
from chatdb.db_target import SchemaCatalog, TargetDatabase
from chatdb.metadata import MetadataService
from chatdb.metadata_files import COLUMNS_HEADER
from chatdb.metadata_sync import MetadataSynchronizer, SyncOptions

_SCRIPT = (
    Path(__file__).parent.parent
    / ".agents"
    / "skills"
    / "chatdb-metadata"
    / "scripts"
    / "validate_metadata.py"
)


def _load():
    spec = importlib.util.spec_from_file_location("validate_metadata", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True  # a skill directory ships files, not caches
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


def _run(*arguments: str) -> subprocess.CompletedProcess[str]:
    # -B: no bytecode beside the script
    return subprocess.run(
        [sys.executable, "-B", str(_SCRIPT), *arguments],
        capture_output=True,
        text=True,
        check=False,
    )


def _schema_file(path: Path, settings: DatabaseSettings) -> Path:
    catalog = TargetDatabase(settings).introspect()
    lines = [name for name in catalog.tables]
    lines += [
        f"{name}.{column.name}"
        for name, table in catalog.tables.items()
        for column in table.columns
    ]
    path.write_text("\n".join(lines) + "\n")
    return path


def test_the_skill_directory_holds_only_what_it_ships():
    scripts = sorted(path.name for path in _SCRIPT.parent.iterdir())
    skill = sorted(
        path.relative_to(_SCRIPT.parent.parent).as_posix()
        for path in _SCRIPT.parent.parent.rglob("*")
        if path.is_file() or "__pycache__" in path.parts
    )

    assert scripts == ["validate_metadata.py"]
    assert skill == [
        "SKILL.md",
        "references/format.md",
        "references/without-the-cli.md",
        "scripts/validate_metadata.py",
    ]


def test_the_script_needs_only_the_standard_library():
    imported = set()
    for node in ast.walk(ast.parse(_SCRIPT.read_text())):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module.split(".")[0])

    assert imported <= set(sys.stdlib_module_names), imported - set(sys.stdlib_module_names)


def test_it_accepts_what_the_real_sync_produces(make_db_settings, tmp_path):
    settings = make_db_settings()
    MetadataSynchronizer(settings, TargetDatabase(settings)).sync(SyncOptions())

    result = _run(
        str(settings.metadata_dir), "--schema", str(_schema_file(tmp_path / "schema.txt", settings))
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK: 0 error(s), 0 warning(s)" in result.stdout
    assert (
        "5 table row(s), 19 column row(s); 5 table(s) and 19 column(s) without a description"
        in result.stdout
    )


def test_it_accepts_the_metadata_shipped_with_chatdb():
    shipped = Path(__file__).parent.parent / "metadata"

    result = _run(str(shipped))

    assert result.returncode == 0, result.stdout + result.stderr
    assert "3 golden example(s)" in result.stdout


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        (
            {"tables.csv": "table;description\norders,Orders\n"},
            ["tables.csv", "is missing the column(s)"],
        ),
        (
            {"tables.csv": 'table_name,description,synonyms\norders,"open quote'},
            ["not valid CSV near line 2"],
        ),
        (
            {"columns.csv": f"{','.join(COLUMNS_HEADER)}\norders,status,TODO: ask the owner,,\n"},
            ["columns.csv:2", "description looks like a placeholder"],
        ),
        (
            {"golden_examples.md": "### A\n```sql\nDELETE FROM orders\n```\n"},
            ["is not a single read-only query"],
        ),
        (
            {"golden_examples.md": "### A\n```sql\nSELECT 1; DROP TABLE orders\n```\n"},
            ["is not a single read-only query"],
        ),
        (
            {"golden_examples.md": "### A\nno block\n### B\n```sql\nSELECT 1\n```\n"},
            ["2 `###` headings but 1 examples parsed"],
        ),
        ({"rules.md": "caf\xe9".encode("latin-1")}, ["rules.md", "cannot be read"]),
    ],
)
def test_it_rejects_what_chatdb_would_misread(tmp_path, files, expected):
    directory = tmp_path / "metadata"
    directory.mkdir()
    for name, content in files.items():
        path = directory / name
        path.write_bytes(content if isinstance(content, bytes) else content.encode())

    result = _run(str(directory))

    assert result.returncode == 1
    assert result.stdout.startswith("ERROR   "), result.stdout
    assert all(part in result.stdout for part in expected), result.stdout


def test_it_warns_about_what_does_not_belong_in_the_directory(tmp_path):
    (tmp_path / "questions.md").write_text("1. What is revenue?\n")
    (tmp_path / "archive").mkdir()
    (tmp_path / "archive" / "old.md").write_text("outdated rules\n")

    result = _run(str(tmp_path))

    assert result.returncode == 0  # a warning never fails the run
    assert "WARNING questions.md" in result.stdout and "working notes" in result.stdout
    assert "WARNING archive/old.md" in result.stdout and "is not loaded" in result.stdout


def test_it_reports_names_outside_the_schema_list(tmp_path):
    directory = tmp_path / "metadata"
    directory.mkdir()
    (directory / "columns.csv").write_text(
        f"{','.join(COLUMNS_HEADER)}\norders,status,,,pending\noders,status,,,\norders,statu,,,\n"
    )
    schema = tmp_path / "schema.txt"
    schema.write_text("# copied from the catalog\norders\norders.status\n")

    result = _run(str(directory), "--schema", str(schema))

    assert result.returncode == 1
    assert "columns.csv:3  unknown table 'oders'" in result.stdout
    assert "columns.csv:4  unknown column 'orders.statu'" in result.stdout
    assert "columns.csv:2" not in result.stdout  # the row that names a real column is fine


@pytest.mark.parametrize(
    "text",
    [
        "### Q1\n```sql\nSELECT status FROM orders\n```\n",
        "### Q1\n```SQL\nSELECT 1\n```\n",
        "#### Q1\n```sql\nSELECT 1\n```\n",
        "### Q1\nSome notes.\n```sql\nSELECT 1\n```\n",
        "### Q1\n```sql\nSELECT 1\n```\n### Q2 has no block\n### Q3\n```sql\nSELECT 3\n```\n",
        "### Q1\n```sql\nSELECT 1;\n```\nReturns one.\n",
    ],
)
def test_it_splits_golden_examples_exactly_like_the_loader(tmp_path, text):
    (tmp_path / "golden_examples.md").write_text(text)
    settings = DatabaseSettings(database_url="sqlite://", metadata_dir=tmp_path)
    service = MetadataService(settings, SchemaCatalog)
    service.reload()

    parsed = _load().GOLDEN_BLOCK.findall(text)

    assert [(question, sql) for question, sql in parsed] == [
        (example.question, example.sql) for example in service.state.golden_examples
    ]
