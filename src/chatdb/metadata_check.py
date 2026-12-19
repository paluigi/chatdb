"""Validate curated metadata against the live schema and list what is still open.

The metadata is loaded through the app's own loader, so the report describes
exactly what ChatDB would use. Three kinds of output:

* **errors** — entries ChatDB ignores or misreads: a header it does not
  recognise, a misspelled table or column, placeholder text it would send to the
  LLM as fact, a golden example its guardrail rejects.
* **warnings** — things that work but are probably not what the owner intended.
* **open items** — the cells the database cannot fill in.
"""

import difflib
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError

from .config import DatabaseSettings
from .db_target import SchemaCatalog, TargetDatabase
from .guardrail import GuardrailViolationError, validate_and_bound_sql
from .metadata import MetadataReadError, MetadataService, MetadataState
from .metadata_files import (
    COLUMNS_FILE,
    COLUMNS_HEADER,
    GOLDEN_CSV_FILE,
    GOLDEN_CSV_HEADER,
    GOLDEN_MARKDOWN_FILE,
    TABLES_FILE,
    TABLES_HEADER,
    CsvRow,
    CuratedCsv,
    MetadataFormatError,
)

ERROR, WARNING = "error", "warning"

# A cell that only says "we do not know yet" is worse than an empty one: ChatDB
# sends it to the LLM as a description.
_PLACEHOLDER_CELL = re.compile(
    r"^(todo|tbd|fixme|\?+|n/?a|none|null|unknown|placeholder|-+|—+|\.+)$", re.IGNORECASE
)
_PLACEHOLDER_TEXT = re.compile(
    r"(?<![A-Za-z])(TODO|TBD|FIXME)(?![a-z])"
    r"|<[A-Za-z][^<>]{0,60}>"
    r"|\?{3,}"
    r"|\b(to be (defined|confirmed|decided|added|completed|determined)"
    r"|ask (the )?(owner|dba|data owner|someone)"
    r"|not yet (known|defined))\b"
)
_DOC_MARKER = re.compile(r"\b(TODO|TBD|FIXME)\b")
_WORKING_NOTES = ("question", "review", "todo", "readme", "scratch", "draft", "checklist", "answer")
_DOCS_SOFT_LIMIT = 12_000  # characters appended to every single question
_HEADING = re.compile(r"^#{3,}(?!#)", re.MULTILINE)


@dataclass(frozen=True)
class Finding:
    severity: str
    location: str
    message: str


@dataclass
class OpenColumn:
    column: str
    business_rules: str
    example_values: str


@dataclass
class CheckReport:
    dialect: str
    metadata_dir: Path
    tables_total: int
    views_total: int
    columns_total: int
    golden_examples: int = 0
    loaded: bool = True  # False when the app's loader gives up on the directory
    findings: list[Finding] = field(default_factory=list)
    open_tables: list[str] = field(default_factory=list)  # tables without a description
    open_columns: dict[str, list[OpenColumn]] = field(default_factory=dict)
    tables_with_synonyms: int = 0
    columns_with_rules: int = 0
    columns_with_values: int = 0
    docs: list[tuple[str, int]] = field(default_factory=list)  # (file name, characters)

    @property
    def errors(self) -> list[Finding]:
        return [finding for finding in self.findings if finding.severity == ERROR]

    @property
    def warnings(self) -> list[Finding]:
        return [finding for finding in self.findings if finding.severity == WARNING]

    @property
    def open_columns_total(self) -> int:
        return sum(len(columns) for columns in self.open_columns.values())

    @property
    def described_tables(self) -> int:
        return self.tables_total - len(self.open_tables)

    @property
    def described_columns(self) -> int:
        return self.columns_total - self.open_columns_total


def _error(location: str, message: str) -> Finding:
    return Finding(ERROR, location, message)


def _warning(location: str, message: str) -> Finding:
    return Finding(WARNING, location, message)


def _first_line(error: Exception) -> str:
    return (str(error).strip().splitlines() or ["no details"])[0][:220]


def _suggestion(name: str, candidates: Iterable[str]) -> str:
    """``; did you mean 'x'?`` for a near miss, empty otherwise."""
    matches = difflib.get_close_matches(name, list(candidates), n=1, cutoff=0.6)
    return f"; did you mean {matches[0]!r}?" if matches else ""


class MetadataChecker:
    """Reads the metadata the way the app does and compares it with the live schema."""

    def __init__(self, settings: DatabaseSettings, target: TargetDatabase) -> None:
        self._settings = settings
        self._target = target
        self._directory = settings.metadata_dir

    def check(self, *, max_rows: int = 5000, execute_golden: bool = True) -> CheckReport:
        catalog = self._target.introspect()
        service = MetadataService(self._settings, lambda: catalog)
        report = self._report_for(catalog)
        try:
            service.reload()
        except MetadataReadError as error:
            # One unreadable file stops the app's loader as a whole, so nothing
            # below can be checked against it. Name the file instead of crashing.
            report.loaded = False
            report.findings.extend(
                self._locate_unreadable_files()
                or [
                    _error(
                        "metadata", f"ChatDB's loader fails on this directory: {_first_line(error)}"
                    )
                ]
            )
            return report
        state = service.state

        self._check_tables(catalog, report.findings)
        self._check_columns(catalog, report.findings)
        self._check_golden(state, max_rows, execute_golden, report.findings)
        self._check_docs(state, report)
        report.golden_examples = len(state.golden_examples)
        self._collect_open_items(state, report)
        return report

    def _report_for(self, catalog: SchemaCatalog) -> CheckReport:
        return CheckReport(
            dialect=self._settings.dialect,
            metadata_dir=self._directory,
            tables_total=len(catalog.tables),
            views_total=sum(table.is_view for table in catalog.tables.values()),
            columns_total=sum(len(table.columns) for table in catalog.tables.values()),
        )

    def _locate_unreadable_files(self) -> list[Finding]:
        """Pinpoint the file that made the loader give up."""
        consequence = "Until this is fixed, ChatDB loads no metadata at all"
        findings: list[Finding] = []
        for filename, header in ((TABLES_FILE, TABLES_HEADER), (COLUMNS_FILE, COLUMNS_HEADER)):
            try:
                CuratedCsv(self._directory / filename, header).read()
            except MetadataFormatError as error:
                findings.append(_error(error.filename, f"{error.detail}. {consequence}"))
        for path in sorted(self._directory.glob("*.md")):
            try:
                path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError) as error:
                findings.append(
                    _error(path.name, f"cannot be read ({type(error).__name__}). {consequence}")
                )
        return findings

    # --- tables.csv / columns.csv ---------------------------------------------

    def _check_tables(self, catalog: SchemaCatalog, findings: list[Finding]) -> None:
        rows = self._read(TABLES_FILE, TABLES_HEADER, findings)
        if rows is None:
            return
        self._warn_extra_columns(TABLES_FILE, TABLES_HEADER, findings)
        seen: set[str] = set()
        unknown: dict[str, list[int]] = {}
        for row in rows:
            name = row.values["table_name"]
            if not name:
                findings.append(
                    _error(f"{TABLES_FILE}:{row.line}", "has no table_name; ChatDB skips it")
                )
            elif name not in catalog.tables:
                unknown.setdefault(name, []).append(row.line)
            elif name in seen:
                findings.append(
                    _warning(
                        f"{TABLES_FILE}:{row.line}",
                        f"{name!r} is described more than once; ChatDB uses this last row",
                    )
                )
            seen.add(name)
            self._warn_extra_values(TABLES_FILE, row, findings)
            self._reject_placeholders(TABLES_FILE, row, ("description", "synonyms"), findings)
        for name, lines in unknown.items():
            findings.append(
                _error(
                    f"{TABLES_FILE}:{lines[0]}",
                    f"unknown table {name!r}{_suggestion(name, catalog.tables)} "
                    f"— {len(lines)} row(s) ignored by ChatDB",
                )
            )

    def _check_columns(self, catalog: SchemaCatalog, findings: list[Finding]) -> None:
        rows = self._read(COLUMNS_FILE, COLUMNS_HEADER, findings)
        if rows is None:
            return
        self._warn_extra_columns(COLUMNS_FILE, COLUMNS_HEADER, findings)
        seen: set[tuple[str, str]] = set()
        unknown_tables: dict[str, list[int]] = {}
        unknown_columns: dict[tuple[str, str], list[int]] = {}
        for row in rows:
            table, column = row.values["table_name"], row.values["column_name"]
            if not table or not column:
                findings.append(
                    _error(
                        f"{COLUMNS_FILE}:{row.line}",
                        "has no table_name or column_name; ChatDB skips it",
                    )
                )
            elif table not in catalog.tables:
                unknown_tables.setdefault(table, []).append(row.line)
            elif column not in {c.name for c in catalog.tables[table].columns}:
                unknown_columns.setdefault((table, column), []).append(row.line)
            elif (table, column) in seen:
                findings.append(
                    _warning(
                        f"{COLUMNS_FILE}:{row.line}",
                        f"{table}.{column} is described more than once; ChatDB uses this last row",
                    )
                )
            seen.add((table, column))
            self._warn_extra_values(COLUMNS_FILE, row, findings)
            self._reject_placeholders(
                COLUMNS_FILE, row, ("description", "business_rules"), findings
            )

        for table, lines in unknown_tables.items():
            findings.append(
                _error(
                    f"{COLUMNS_FILE}:{lines[0]}",
                    f"unknown table {table!r}{_suggestion(table, catalog.tables)} "
                    f"— {len(lines)} row(s) ignored by ChatDB",
                )
            )
        for (table, column), lines in unknown_columns.items():
            known = (f"{table}.{c.name}" for c in catalog.tables[table].columns)
            findings.append(
                _error(
                    f"{COLUMNS_FILE}:{lines[0]}",
                    f"unknown column {f'{table}.{column}'!r}"
                    f"{_suggestion(f'{table}.{column}', known)} "
                    f"— {len(lines)} row(s) ignored by ChatDB",
                )
            )

    def _read(
        self, filename: str, header: tuple[str, ...], findings: list[Finding]
    ) -> list[CsvRow] | None:
        try:
            return CuratedCsv(self._directory / filename, header).read()
        except MetadataFormatError as error:
            findings.append(_error(error.filename, error.detail))
            return None

    def _warn_extra_columns(
        self, filename: str, header: tuple[str, ...], findings: list[Finding]
    ) -> None:
        """A column ChatDB does not know about is silently dropped, edits included."""
        csv_file = CuratedCsv(self._directory / filename, header)
        if not csv_file.exists():
            return
        extra = [name for name in csv_file.fieldnames() if name not in header]
        if extra:
            findings.append(
                _warning(
                    filename,
                    f"column(s) {', '.join(map(repr, extra))} are ignored by ChatDB; it reads "
                    f"only {', '.join(header)}",
                )
            )

    @staticmethod
    def _warn_extra_values(filename: str, row: CsvRow, findings: list[Finding]) -> None:
        """More values than columns means a comma was left unquoted somewhere."""
        if row.extra:
            findings.append(
                _warning(
                    f"{filename}:{row.line}",
                    f"has {row.extra} more value(s) than the header has columns: an unquoted "
                    "comma shifts everything after it one column to the left. Quote any field "
                    "that contains a comma",
                )
            )

    def _reject_placeholders(
        self, filename: str, row: CsvRow, fields: tuple[str, ...], findings: list[Finding]
    ) -> None:
        for name in fields:
            value = row.values.get(name, "")
            match = _PLACEHOLDER_CELL.fullmatch(value) or _PLACEHOLDER_TEXT.search(value)
            if match:
                findings.append(
                    _error(
                        f"{filename}:{row.line}",
                        f"{name} looks like a placeholder ({match.group(0).strip()!r}). "
                        "ChatDB sends it to the LLM as a fact: leave the cell empty until "
                        "the owner answers",
                    )
                )

    # --- golden examples --------------------------------------------------------

    def _check_golden(
        self,
        state: MetadataState,
        max_rows: int,
        execute_golden: bool,
        findings: list[Finding],
    ) -> None:
        from_csv = self._golden_csv_rows(findings)
        from_markdown = len(state.golden_examples) - from_csv
        headings = len(_HEADING.findall(self._text(GOLDEN_MARKDOWN_FILE)))
        if headings != from_markdown:
            findings.append(
                _error(
                    GOLDEN_MARKDOWN_FILE,
                    f"{headings} `###` headings but {from_markdown} examples parsed. Every "
                    "heading needs a ```sql block of its own directly after it; text left "
                    "between them is read as part of the question",
                )
            )

        for example in state.golden_examples:
            label = f"golden example {example.question[:60]!r}"
            try:
                sql = validate_and_bound_sql(example.sql, self._settings.dialect, max_rows)
            except GuardrailViolationError as error:
                findings.append(
                    _error(label, f"ChatDB's read-only guardrail rejects the SQL ({error})")
                )
                continue
            if not any(table in example.sql for table in state.catalog.tables):
                findings.append(
                    _warning(label, "names no table of this schema, so ChatDB never attaches it")
                )
            if execute_golden:
                try:
                    self._target.execute(sql)
                except SQLAlchemyError as error:
                    findings.append(_error(label, f"fails on the database: {_first_line(error)}"))

    def _golden_csv_rows(self, findings: list[Finding]) -> int:
        rows = self._read(GOLDEN_CSV_FILE, GOLDEN_CSV_HEADER, findings)
        if rows is None:
            return 0
        return sum(1 for row in rows if row.values.get("question") and row.values.get("sql"))

    # --- business documentation -------------------------------------------------

    def _check_docs(self, state: MetadataState, report: CheckReport) -> None:
        findings, total = report.findings, 0
        for name, content in state.markdown_docs:
            report.docs.append((name, len(content)))
            total += len(content)
            if marker := _DOC_MARKER.search(content):
                findings.append(
                    _warning(
                        name,
                        f"still contains the marker {marker.group(0)!r}; "
                        "this text goes to the LLM as-is",
                    )
                )
            if any(token in name.lower() for token in _WORKING_NOTES):
                findings.append(
                    _warning(
                        name,
                        "looks like working notes; every other .md file here is sent to the "
                        "LLM verbatim on every question",
                    )
                )
        if total > _DOCS_SOFT_LIMIT:
            findings.append(
                _warning(
                    "business documentation",
                    f"{total:,} characters are appended to every single question; "
                    "trim or split by topic",
                )
            )
        for path in sorted(self._directory.rglob("*.md")):
            if path.parent != self._directory and path.name != GOLDEN_MARKDOWN_FILE:
                findings.append(
                    _warning(
                        path.relative_to(self._directory).as_posix(),
                        "is not loaded: ChatDB reads only files directly inside METADATA_DIR",
                    )
                )

    def _text(self, filename: str) -> str:
        path = self._directory / filename
        return path.read_text(encoding="utf-8") if path.is_file() else ""

    # --- open items -------------------------------------------------------------

    def _collect_open_items(self, state: MetadataState, report: CheckReport) -> None:
        for name, table in state.catalog.tables.items():
            table_meta = state.tables_csv.get(name)
            report.tables_with_synonyms += bool(table_meta and table_meta.synonyms)
            if not (table_meta and table_meta.description):
                report.open_tables.append(name)

            for column in table.columns:
                column_meta = state.columns_csv.get((name, column.name))
                has_rules = bool(column_meta and column_meta.business_rules)
                has_values = bool(column_meta and column_meta.example_values)
                report.columns_with_rules += has_rules
                report.columns_with_values += has_values
                if column_meta and column_meta.description:
                    continue
                report.open_columns.setdefault(name, []).append(
                    OpenColumn(
                        column.name,
                        column_meta.business_rules if column_meta else "",
                        column_meta.example_values if column_meta else "",
                    )
                )
