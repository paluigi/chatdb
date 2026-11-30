#!/usr/bin/env python3
"""Validate a ChatDB metadata directory without ChatDB, a database or any dependency.

For the path where the ``chatdb.metadata_cli`` commands cannot be run (see
``references/without-the-cli.md``): standard library only.

    python3 validate_metadata.py /path/to/metadata [--schema schema.txt]

Checks what needs no database: file names, CSV headers and quoting, placeholder
text, the shape of ``golden_examples.md``, and files that do not belong there.
With ``--schema`` — one ``table`` or ``table.column`` per line, copied from your
catalog queries — it also reports rows naming something outside the schema.

Exit code 0 when there are no errors, 1 otherwise. It cannot do what ``check``
does with a database: run the golden examples, or compare with the live schema.
Run ``check`` once where ChatDB is installed.
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
from pathlib import Path

TABLES_HEADER = ("table_name", "description", "synonyms")
COLUMNS_HEADER = (
    "table_name",
    "column_name",
    "description",
    "business_rules",
    "example_values",
)
GOLDEN_FILE = "golden_examples.md"
# The same patterns ChatDB's loader and checker use. tests/test_skill_script.py keeps
# them in step with the package.
GOLDEN_BLOCK = re.compile(r"###\s*(.+?)\s*```sql\s*(.+?)\s*```", re.DOTALL)
GOLDEN_HEADING = re.compile(r"^#{3,}(?!#)", re.MULTILINE)
PLACEHOLDER_CELL = re.compile(
    r"^(todo|tbd|fixme|\?+|n/?a|none|null|unknown|placeholder|-+|—+|\.+)$", re.IGNORECASE
)
PLACEHOLDER_TEXT = re.compile(
    r"(?<![A-Za-z])(TODO|TBD|FIXME)(?![a-z])"
    r"|<[A-Za-z][^<>]{0,60}>"
    r"|\?{3,}"
    r"|\b(to be (defined|confirmed|decided|added|completed|determined)"
    r"|ask (the )?(owner|dba|data owner|someone)"
    r"|not yet (known|defined))\b"
)
NOT_A_QUERY = re.compile(
    r"^\s*(insert|update|delete|drop|alter|truncate|create|grant|revoke|replace|merge"
    r"|call|copy|set|pragma|attach|detach|vacuum|analyze)\b",
    re.IGNORECASE,
)
WORKING_NOTES = ("question", "review", "todo", "readme", "scratch", "draft", "checklist", "answer")
DOCS_SOFT_LIMIT = 12_000


class Schema:
    """What ChatDB can see, as listed in the --schema file."""

    def __init__(self, lines: list[str] | None = None) -> None:
        self.tables: set[str] = set()
        self.columns: set[tuple[str, str]] = set()
        for line in lines or []:
            name = line.split("#", 1)[0].strip()
            if name:
                self.tables.add(name.split(".", 1)[0])
                if "." in name:
                    self.columns.add((name.split(".", 1)[0], name.split(".", 1)[1]))

    def knows_table(self, table: str) -> bool:
        return not self.tables or table in self.tables

    def knows_column(self, table: str, column: str) -> bool:
        return not self.columns or (table, column) in self.columns


class Report:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def error(self, location: str, message: str) -> None:
        self.errors.append(f"{location}  {message}")

    def warning(self, location: str, message: str) -> None:
        self.warnings.append(f"{location}  {message}")


def read_text(path: Path, report: Report) -> str | None:
    try:
        return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as error:
        report.error(path.name, f"cannot be read ({error})")
        return None


def check_csv(
    path: Path,
    header: tuple[str, ...],
    keys: tuple[str, ...],
    placeholder_fields: tuple[str, ...],
    schema: Schema,
    report: Report,
) -> list[dict[str, str]]:
    """Validate one of the two CSVs and return its rows (empty if the file is absent)."""
    if not path.is_file():
        return []
    try:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle, strict=True)
            fieldnames = reader.fieldnames or []
            rows = [(reader.line_num, row) for row in reader]
    except csv.Error as error:
        # For a quote that is never closed the reader stops one line early.
        line = reader.line_num + (1 if "unexpected end of data" in str(error) else 0)
        report.error(path.name, f"is not valid CSV near line {line} ({error})")
        return []
    except UnicodeDecodeError:
        report.error(path.name, "is not UTF-8 encoded; re-save it as UTF-8")
        return []

    missing = [name for name in header if name not in fieldnames]
    if missing:
        # Nothing below can be read meaningfully until the header is right.
        report.error(
            path.name,
            f"is missing the column(s) {', '.join(map(repr, missing))}. The header must be "
            f"comma-separated with exactly these names: {', '.join(header)}",
        )
        return []
    extra = [name for name in fieldnames if name not in header]
    if extra:
        report.warning(path.name, f"column(s) {', '.join(map(repr, extra))} are ignored by ChatDB")

    seen: set[tuple[str, ...]] = set()
    for line, row in rows:
        location = f"{path.name}:{line}"
        if None in row:
            report.warning(
                location,
                "has more values than the header has columns: an unquoted comma shifts "
                "everything after it one column to the left",
            )
        values = {name: (row.get(name) or "").strip() for name in header}
        key = tuple(values[name] for name in keys)
        if not all(key):
            report.error(location, f"has no {' or '.join(keys)}; ChatDB skips it")
            continue
        if key in seen:
            report.warning(location, f"{'.'.join(key)!r} is described more than once")
        seen.add(key)
        if not schema.knows_table(key[0]):
            report.error(location, f"unknown table {key[0]!r}; ChatDB ignores the row")
        elif len(key) == 2 and not schema.knows_column(*key):
            report.error(location, f"unknown column {'.'.join(key)!r}; ChatDB ignores the row")
        for name in placeholder_fields:
            match = PLACEHOLDER_CELL.fullmatch(values[name]) or PLACEHOLDER_TEXT.search(
                values[name]
            )
            if match:
                report.error(
                    location,
                    f"{name} looks like a placeholder ({match.group(0).strip()!r}). ChatDB "
                    "sends it to the LLM as a fact: leave the cell empty until the owner answers",
                )
    return [row for _, row in rows]


def check_golden(path: Path, schema: Schema, report: Report) -> int:
    """Validate golden_examples.md; return the number of examples it yields."""
    if not path.is_file():
        return 0
    text = read_text(path, report)
    if text is None:
        return 0
    blocks = GOLDEN_BLOCK.findall(text)
    headings = len(GOLDEN_HEADING.findall(text))
    if headings != len(blocks):
        report.error(
            path.name,
            f"{headings} `###` headings but {len(blocks)} examples parsed. Every heading needs "
            "a ```sql block of its own directly after it",
        )
    for question, sql in blocks:
        label = f"{path.name}  golden example {question[:60]!r}"
        statement = sql.strip().rstrip(";").strip()
        if NOT_A_QUERY.match(statement) or re.search(r";\s*\S", statement):
            report.error(label, "is not a single read-only query; ChatDB's guardrail rejects it")
        if schema.tables and not any(table in sql for table in schema.tables):
            report.warning(label, "names no table of the schema, so ChatDB never attaches it")
    return len(blocks)


def check_docs(directory: Path, report: Report) -> int:
    """Warn about documentation files that are not what they seem; return their total size."""
    total = 0
    for path in sorted(directory.glob("*.md")):
        if path.name == GOLDEN_FILE:
            continue
        text = read_text(path, report)
        if text is None:
            continue
        total += len(text)
        if marker := re.search(r"\b(TODO|TBD|FIXME)\b", text):
            report.warning(path.name, f"still contains the marker {marker.group(0)!r}")
        if any(token in path.name.lower() for token in WORKING_NOTES):
            report.warning(
                path.name,
                "looks like working notes; every other .md file here is sent to the LLM "
                "verbatim on every question",
            )
    if total > DOCS_SOFT_LIMIT:
        report.warning(
            "business documentation",
            f"{total:,} characters are appended to every single question; trim or split by topic",
        )
    for path in sorted(directory.rglob("*.md")):
        if path.parent != directory:
            report.warning(
                path.relative_to(directory).as_posix(),
                "is not loaded: ChatDB reads only files directly inside METADATA_DIR",
            )
    return total


def validate(directory: Path, schema: Schema) -> tuple[Report, str]:
    report = Report()
    if not directory.is_dir():
        report.error(str(directory), "is not a directory")
        return report, ""
    tables = check_csv(
        directory / "tables.csv",
        TABLES_HEADER,
        ("table_name",),
        ("description", "synonyms"),
        schema,
        report,
    )
    columns = check_csv(
        directory / "columns.csv",
        COLUMNS_HEADER,
        ("table_name", "column_name"),
        ("description", "business_rules"),
        schema,
        report,
    )
    golden = check_golden(directory / GOLDEN_FILE, schema, report)
    docs = check_docs(directory, report)
    open_tables = sum(1 for row in tables if not (row.get("description") or "").strip())
    open_columns = sum(1 for row in columns if not (row.get("description") or "").strip())
    summary = (
        f"{len(tables)} table row(s), {len(columns)} column row(s); "
        f"{open_tables} table(s) and {open_columns} column(s) without a description; "
        f"{golden} golden example(s); {docs:,} characters of documentation"
    )
    return report, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate a ChatDB metadata directory.")
    parser.add_argument("metadata_dir", type=Path, help="the METADATA_DIR to validate")
    parser.add_argument(
        "--schema",
        type=Path,
        metavar="FILE",
        help="one `table` or `table.column` per line, copied from your catalog queries",
    )
    args = parser.parse_args(argv)

    try:
        schema = Schema(
            args.schema.read_text(encoding="utf-8-sig").splitlines() if args.schema else None
        )
    except OSError as error:
        print(f"error: cannot read the schema list ({error})", file=sys.stderr)
        return 2
    report, summary = validate(args.metadata_dir, schema)

    for line in report.errors:
        print(f"ERROR   {line}")
    for line in report.warnings:
        print(f"WARNING {line}")
    verdict = "FAILED" if report.errors else "OK"
    print(
        f"\n{verdict}: {len(report.errors)} error(s), {len(report.warnings)} warning(s); {summary}"
    )
    if not schema.tables:
        print("Names were not compared with the schema: no --schema file was given.")
    return 1 if report.errors else 0


if __name__ == "__main__":
    sys.exit(main())
