"""Command-line tools for curating ChatDB metadata.

    uv run python -m chatdb.metadata_cli sync [--sample-values]
    uv run python -m chatdb.metadata_cli check [--brief]
    uv run python -m chatdb.metadata_cli set-column --table orders --column status \\
        --business-rules "Only shipped and delivered orders count as sold"

``DATABASE_URL`` and ``METADATA_DIR`` come from the environment or ``.env``
exactly as for the app; the options below override them. The workflow around
these commands, including what must be left for the owner to supply, is the
``chatdb-metadata`` skill.
"""

import argparse
import sys
import textwrap
from collections.abc import Sequence
from pathlib import Path

from pydantic import ValidationError
from pydantic_settings import SettingsError
from sqlalchemy.exc import SQLAlchemyError

from .config import DatabaseSettings, MetadataDirSettings
from .db_target import TargetDatabase
from .metadata_check import CheckReport, Finding, MetadataChecker
from .metadata_files import (
    COLUMNS_FILE,
    COLUMNS_HEADER,
    TABLES_FILE,
    TABLES_HEADER,
    CuratedCsv,
    MetadataFormatError,
)
from .metadata_sync import MetadataSynchronizer, SyncOptions, SyncReport

_WIDTH = 100
_KEY_OPTIONS = {"table_name": "table", "column_name": "column"}  # CSV column -> command option

# command -> (file, header, columns identifying the row, columns that can be set)
_SET_COMMANDS = {
    "set-table": (TABLES_FILE, TABLES_HEADER, ("table_name",), ("description", "synonyms")),
    "set-column": (
        COLUMNS_FILE,
        COLUMNS_HEADER,
        ("table_name", "column_name"),
        ("description", "business_rules", "example_values"),
    ),
}


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command; the return value is the process exit code."""
    args = _build_parser().parse_args(argv)
    try:
        return int(args.handler(args))
    except ValidationError as error:
        missing = ", ".join(
            field.upper()
            for item in error.errors()
            if item["type"] == "missing"
            for field in item["loc"]
        )
        print(
            f"error: {missing or 'settings'} not set — pass it as an option or set it in the "
            "environment or .env",
            file=sys.stderr,
        )
        return 2
    except (MetadataFormatError, SQLAlchemyError, SettingsError) as error:
        print(f"error: {str(error).strip().splitlines()[0]}", file=sys.stderr)
        return 2


# --- commands ------------------------------------------------------------------


def _run_sync(args: argparse.Namespace) -> int:
    settings = _database_settings(args)
    report = MetadataSynchronizer(settings, TargetDatabase(settings)).sync(
        SyncOptions(
            sample_values=args.sample_values,
            sample_max_values=args.sample_max_values,
            sample_min_rows=args.sample_min_rows,
            sample_rows=args.sample_rows,
            exclude=frozenset(args.exclude),
            dry_run=args.dry_run,
        )
    )
    print(_render_sync(report))
    return 0


def _run_check(args: argparse.Namespace) -> int:
    settings = _database_settings(args)
    report = MetadataChecker(settings, TargetDatabase(settings)).check(
        max_rows=args.max_rows, execute_golden=not args.skip_golden_sql
    )
    print(_render_check(report, brief=args.brief))
    return 1 if report.errors else 0


def _run_set(args: argparse.Namespace) -> int:
    filename, header, key_fields, fields = _SET_COMMANDS[args.command]
    overrides = {"metadata_dir": args.metadata_dir} if args.metadata_dir else {}
    changes = {name: value for name in fields if (value := getattr(args, name)) is not None}
    if not changes:
        options = ", ".join(f"--{name.replace('_', '-')}" for name in fields)
        print(f"error: nothing to set — give at least one of {options}", file=sys.stderr)
        return 2

    key = {name: getattr(args, _KEY_OPTIONS[name]).strip() for name in key_fields}
    label = ".".join(key.values())
    curated = CuratedCsv(MetadataDirSettings(**overrides).metadata_dir / filename, header)
    if curated.set_value(key, changes):
        for name, value in changes.items():
            print(f"{filename}: {label} {name} = {value!r}")
        print("Reload metadata in ChatDB (sidebar button) to apply it; run `check` to validate.")
    else:
        print(f"{filename}: {label} already has exactly those values")
    return 0


# --- settings ------------------------------------------------------------------


def _database_settings(args: argparse.Namespace) -> DatabaseSettings:
    overrides = {
        name: value
        for name, value in (
            ("database_url", getattr(args, "database_url", None)),
            ("metadata_dir", getattr(args, "metadata_dir", None)),
        )
        if value is not None
    }
    return DatabaseSettings(**overrides)


# --- argument parsing ------------------------------------------------------------


def _positive(value: str) -> int:
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"{value!r} is not an integer") from error
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def _add_location(parser: argparse.ArgumentParser, *, needs_database: bool) -> None:
    if needs_database:
        parser.add_argument(
            "--database-url",
            metavar="URL",
            help="target database (default: DATABASE_URL from the environment or .env)",
        )
    parser.add_argument(
        "--metadata-dir",
        metavar="DIR",
        type=Path,
        help=(
            "metadata directory (default: METADATA_DIR from the environment or .env, "
            "else ./metadata)"
        ),
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m chatdb.metadata_cli",
        description="Create, validate and fill in the curated metadata ChatDB reads.",
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    sync = commands.add_parser(
        "sync",
        help="create or extend tables.csv and columns.csv from the live schema",
        description=(
            "Create or extend tables.csv and columns.csv with one row per table and per column. "
            "Only names, comments stored in the database and declared value lists are filled in; "
            "rows that already exist are never modified."
        ),
        # No abbreviated options: a mistyped one must fail, not match something else.
        allow_abbrev=False,
    )
    _add_location(sync, needs_database=True)
    sync.add_argument(
        "--sample-values",
        action="store_true",
        help=(
            "also read distinct values from columns to fill example_values. This reads row data, "
            "and the values are then sent to the LLM: get the owner's agreement first."
        ),
    )
    sync.add_argument(
        "--sample-max-values",
        type=_positive,
        default=10,
        metavar="N",
        help="record a column only when it holds at most N distinct values (default: 10)",
    )
    sync.add_argument(
        "--sample-min-rows",
        type=_positive,
        default=200,
        metavar="N",
        help="skip tables with fewer than N rows (default: 200)",
    )
    sync.add_argument(
        "--sample-rows",
        type=_positive,
        default=10000,
        metavar="N",
        help="examine at most N rows per table (default: 10000)",
    )
    sync.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="TABLE[.COLUMN]",
        help="never sample this table or column (repeatable)",
    )
    sync.add_argument("--dry-run", action="store_true", help="report what would be written")
    sync.set_defaults(handler=_run_sync)

    check = commands.add_parser(
        "check",
        help="validate the metadata against the live schema; list what is still open",
        description=(
            "Load the metadata exactly as the app does and report errors, warnings and the items "
            "only the owner can supply. Exit code 1 when there are errors."
        ),
        allow_abbrev=False,
    )
    _add_location(check, needs_database=True)
    check.add_argument(
        "--brief", action="store_true", help="summarize open items instead of listing them"
    )
    check.add_argument(
        "--max-rows",
        type=_positive,
        default=5000,
        metavar="N",
        help="row cap used when executing golden examples (default: 5000)",
    )
    check.add_argument(
        "--skip-golden-sql",
        action="store_true",
        help="do not execute golden examples against the database",
    )
    check.set_defaults(handler=_run_check)

    for command, (filename, _, key_fields, fields) in _SET_COMMANDS.items():
        setter = commands.add_parser(
            command,
            help=f"write one value into {filename}, exactly as given",
            description=(
                f"Set fields on one row of {filename}. The row is created if it does not exist; "
                "other rows are left as they are. Values are stored verbatim."
            ),
            allow_abbrev=False,
        )
        _add_location(setter, needs_database=False)
        setter.add_argument(
            "--table", required=True, metavar="NAME", help="table name, exactly as stored"
        )
        if "column_name" in key_fields:
            setter.add_argument(
                "--column", required=True, metavar="NAME", help="column name, exactly as stored"
            )
        for name in fields:
            setter.add_argument(f"--{name.replace('_', '-')}", metavar="TEXT", default=None)
        setter.set_defaults(handler=_run_set)

    return parser


# --- reports -----------------------------------------------------------------------


def _count(number: int, noun: str) -> str:
    return f"{number:,} {noun}{'' if number == 1 else 's'}"


def _render_sync(report: SyncReport) -> str:
    lines = [
        f"ChatDB metadata sync — {report.dialect}, {_count(report.table_count, 'table')}, "
        f"{_count(report.column_count, 'column')}",
        f"  metadata directory: {report.metadata_dir}",
        "",
    ]
    files = (
        (TABLES_FILE, report.tables_file_created, len(report.tables_added)),
        (COLUMNS_FILE, report.columns_file_created, len(report.columns_added)),
    )
    for filename, created, added in files:
        if report.dry_run:
            lines.append(
                f"  {filename}: would {'create' if created else 'extend'} with {added} row(s)"
            )
        elif not added:
            lines.append(f"  {filename}: already covers the schema")
        else:
            lines.append(
                f"  {filename}: {'created with' if created else 'extended by'} {added} row(s)"
            )

    lines.append(
        f"  Copied from the database: {report.table_comments} table comment(s), "
        f"{report.column_comments} column comment(s), "
        f"{report.declared_lists} declared value list(s)"
    )
    if report.sample_values:
        listed = ", ".join(f"{table}.{column}" for table, column in report.sampled)
        lines.append(
            f"  Sampled example values for {len(report.sampled)} column(s)"
            + (f": {listed}" if listed else "")
        )
        if report.small_tables_skipped:
            lines.append(
                f"  Not sampled: {report.small_tables_skipped} table(s) too small for a "
                "cardinality test to be safe"
            )
    lines.append(
        f"  Left empty for the owner: {report.columns_undescribed} column description(s), "
        f"{report.tables_undescribed} table description(s), and every synonym and business rule"
    )
    if report.dry_run:
        lines.append("  Dry run: nothing was written.")
    else:
        lines.append("  Run `check` for the full list of what the owner still needs to supply.")
    return "\n".join(lines)


def _render_check(report: CheckReport, *, brief: bool) -> str:
    views = f" ({_count(report.views_total, 'view')})" if report.views_total else ""
    open_total = len(report.open_tables) + report.open_columns_total
    lines = [
        f"ChatDB metadata check — {report.dialect}, {_count(report.tables_total, 'table')}{views}, "
        f"{_count(report.columns_total, 'column')}",
        f"  metadata directory: {report.metadata_dir}",
        "",
    ]
    lines += _section("ERRORS — ChatDB ignores or misreads these entries", report.errors)
    lines += _section("WARNINGS — work, but are probably not what was intended", report.warnings)

    if not report.loaded:
        lines.append("OPEN ITEMS — unknown: the metadata could not be loaded")
    elif brief:
        lines.append(
            f"OPEN ITEMS — {len(report.open_tables)} table(s) and {report.open_columns_total} "
            "column(s) have no description (drop --brief to list them)"
        )
    else:
        lines.append(f"OPEN ITEMS — the database cannot supply these; ask the owner ({open_total})")
        if report.open_tables:
            lines.append(
                textwrap.fill(
                    ", ".join(report.open_tables),
                    width=_WIDTH,
                    initial_indent=(
                        f"  Tables without a description ({len(report.open_tables)} of "
                        f"{report.tables_total}): "
                    ),
                    subsequent_indent="    ",
                )
            )
        if report.open_columns:
            lines.append(
                f"  Columns without a description ({report.open_columns_total} of "
                f"{report.columns_total}):"
            )
            for table, columns in report.open_columns.items():
                for column in columns:
                    known = []
                    if column.business_rules:
                        known.append("has rules")
                    if column.example_values:
                        known.append(f"values: {column.example_values}")
                    suffix = f"   [{'; '.join(known)}]" if known else ""
                    lines.append(f"    {table}.{column.column}{suffix}")
        if not open_total:
            lines.append("  None: every table and column has a description.")

    lines += ["", _summary(report)]
    return "\n".join(lines)


def _section(title: str, findings: Sequence[Finding]) -> list[str]:
    if not findings:
        return []
    return [title, *(f"  {finding.location}  {finding.message}" for finding in findings), ""]


def _summary(report: CheckReport) -> str:
    verdict = "FAILED" if report.errors else "OK"
    if not report.loaded:
        return f"{verdict}: {len(report.errors)} error(s); metadata could not be loaded"
    return (
        f"{verdict}: {len(report.errors)} error(s), {len(report.warnings)} warning(s); "
        f"{report.described_tables}/{report.tables_total} tables and "
        f"{report.described_columns}/{report.columns_total} columns described; "
        f"{_count(report.golden_examples, 'golden example')}; "
        f"{_count(len(report.docs), 'documentation file')}"
    )


if __name__ == "__main__":
    raise SystemExit(main())
