"""Hybrid schema metadata: introspection + curated .md/.csv files, two-stage pruning."""

import csv
import json
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

from .config import DatabaseSettings
from .db_state import ChatMessage
from .db_target import SchemaCatalog
from .metadata_files import (
    COLUMNS_FILE,
    GOLDEN_CSV_FILE,
    GOLDEN_MARKDOWN_FILE,
    TABLES_FILE,
)

T = TypeVar("T")


class MetadataReadError(ValueError):
    """A metadata file exists but cannot be read, so no metadata can be loaded."""


# Above this table count, a lightweight routing LLM call prunes the schema
# before the full context is assembled (spec section 5.4).
ROUTING_TABLE_THRESHOLD = 15
ROUTING_MAX_TABLES = 15

Completer = Callable[[str], Awaitable[str]]  # async prompt -> text, supplied by the agent

_GOLDEN_MD_RE = re.compile(r"###\s*(.+?)\s*```sql\s*(.+?)\s*```", re.DOTALL)
_JSON_ARRAY_RE = re.compile(r"\[.*\]", re.DOTALL)


def _read_text(path: Path) -> str:
    # utf-8-sig: editors on Windows leave a byte-order mark at the start of the file.
    return path.read_text(encoding="utf-8-sig")


def _cell(row: Mapping[str, Any], name: str) -> str:
    """A CSV cell as text: an absent column or a short row reads as empty, never as an error."""
    return (row.get(name) or "").strip()


@dataclass
class TableMeta:
    name: str
    description: str = ""
    synonyms: str = ""


@dataclass
class ColumnMeta:
    table: str
    column: str
    description: str = ""
    business_rules: str = ""
    example_values: str = ""


@dataclass
class GoldenExample:
    question: str
    sql: str


@dataclass
class MetadataState:
    """Everything loaded by one load()/reload() pass."""

    catalog: SchemaCatalog = field(default_factory=SchemaCatalog)
    tables_csv: dict[str, TableMeta] = field(default_factory=dict)
    columns_csv: dict[tuple[str, str], ColumnMeta] = field(default_factory=dict)
    golden_examples: list[GoldenExample] = field(default_factory=list)
    markdown_docs: list[tuple[str, str]] = field(default_factory=list)  # (filename, content)


class MetadataService:
    """Merges live introspection with curated metadata; builds LLM schema context."""

    def __init__(
        self, settings: DatabaseSettings, catalog_provider: Callable[[], SchemaCatalog]
    ) -> None:
        self._settings = settings
        self._catalog_provider = catalog_provider
        self.state = MetadataState()

    @property
    def table_count(self) -> int:
        return len(self.state.catalog.tables)

    def reload(self) -> None:
        """Re-run introspection and re-read every metadata file (hot reload)."""
        state = MetadataState(catalog=self._catalog_provider())
        metadata_dir = self._settings.metadata_dir
        if metadata_dir.is_dir():
            state.tables_csv = self._load(metadata_dir / TABLES_FILE, self._read_tables_csv)
            state.columns_csv = self._load(metadata_dir / COLUMNS_FILE, self._read_columns_csv)
            state.golden_examples = [
                *self._load(metadata_dir / GOLDEN_CSV_FILE, self._read_golden_csv),
                *self._load(metadata_dir / GOLDEN_MARKDOWN_FILE, self._read_golden_md),
            ]
            state.markdown_docs = [
                (path.name, self._load(path, _read_text))
                for path in sorted(metadata_dir.glob("*.md"))
                if path.name != GOLDEN_MARKDOWN_FILE
            ]
        self.state = state

    # --- file ingestion -----------------------------------------------------

    @staticmethod
    def _load(path: Path, reader: Callable[[Path], T]) -> T:
        """Read one metadata file, naming it if it cannot be read.

        One unreadable file stops the whole reload (the app shows the error and
        keeps its previous state), so the message has to say which file it was.
        """
        try:
            return reader(path)
        except csv.Error as error:
            raise MetadataReadError(f"{path.name} is not valid CSV ({error})") from error
        except (OSError, UnicodeDecodeError) as error:
            raise MetadataReadError(f"{path.name} cannot be read ({error})") from error

    @staticmethod
    def _read_tables_csv(path: Path) -> dict[str, TableMeta]:
        if not path.is_file():
            return {}
        with path.open(encoding="utf-8-sig", newline="") as handle:
            return {
                _cell(row, "table_name"): TableMeta(
                    name=_cell(row, "table_name"),
                    description=_cell(row, "description"),
                    synonyms=_cell(row, "synonyms"),
                )
                for row in csv.DictReader(handle)
                if _cell(row, "table_name")
            }

    @staticmethod
    def _read_columns_csv(path: Path) -> dict[tuple[str, str], ColumnMeta]:
        if not path.is_file():
            return {}
        with path.open(encoding="utf-8-sig", newline="") as handle:
            return {
                (_cell(row, "table_name"), _cell(row, "column_name")): ColumnMeta(
                    table=_cell(row, "table_name"),
                    column=_cell(row, "column_name"),
                    description=_cell(row, "description"),
                    business_rules=_cell(row, "business_rules"),
                    example_values=_cell(row, "example_values"),
                )
                for row in csv.DictReader(handle)
                if _cell(row, "table_name") and _cell(row, "column_name")
            }

    @staticmethod
    def _read_golden_csv(path: Path) -> list[GoldenExample]:
        if not path.is_file():
            return []
        with path.open(encoding="utf-8-sig", newline="") as handle:
            return [
                GoldenExample(question=_cell(row, "question"), sql=_cell(row, "sql"))
                for row in csv.DictReader(handle)
                if _cell(row, "question") and _cell(row, "sql")
            ]

    @staticmethod
    def _read_golden_md(path: Path) -> list[GoldenExample]:
        if not path.is_file():
            return []
        return [
            GoldenExample(question=question.strip(), sql=sql.strip())
            for question, sql in _GOLDEN_MD_RE.findall(_read_text(path))
        ]

    # --- context assembly ---------------------------------------------------

    def compact_directory(self) -> str:
        """One line per table: name, curated description, column list."""
        lines = []
        for name, table in self.state.catalog.tables.items():
            meta = self.state.tables_csv.get(name)
            description = meta.description if meta and meta.description else "no description"
            columns = ", ".join(column.name for column in table.columns)
            lines.append(f"- {name}: {description} (Columns: {columns})")
        return "\n".join(lines)

    def _needs_routing(self) -> bool:
        return self.table_count > ROUTING_TABLE_THRESHOLD

    async def _select_tables(
        self, question: str, history: list[ChatMessage], complete: Completer
    ) -> list[str]:
        """Stage 1: lightweight LLM routing call over the compact directory."""
        known = set(self.state.catalog.tables)
        conversation = "\n".join(f"{m.role}: {m.content}" for m in history[-4:]) or "(none)"
        prompt = (
            "You are a table router for a SQL assistant. From the table directory below, "
            f"select the at most {ROUTING_MAX_TABLES} tables most relevant to answering the "
            "user's question (include tables needed for joins via the foreign keys you expect). "
            "Respond ONLY with a JSON array of table names.\n\n"
            f"Recent conversation:\n{conversation}\n\n"
            f"Question: {question}\n\n"
            f"Table directory:\n{self.compact_directory()}"
        )
        try:
            response = await complete(prompt)
            match = _JSON_ARRAY_RE.search(response)
            selected = {
                name.strip() for name in json.loads(match.group(0)) if isinstance(name, str)
            }
        except (ValueError, AttributeError):
            selected = set()
        selected &= known
        if not selected:
            return list(known)  # graceful fallback: no pruning

        # Always pull in directly FK-connected tables so joins stay possible.
        related: set[str] = set(selected)
        for name in selected:
            related |= self.state.catalog.related_tables(name)
        return [name for name in self.state.catalog.tables if name in related]

    def _table_block(self, name: str) -> str:
        table = self.state.catalog.tables[name]
        meta = self.state.tables_csv.get(name)
        lines = [f"TABLE {name}:"]
        if meta and meta.description:
            lines.append(f"  Description: {meta.description}")
        if meta and meta.synonyms:
            lines.append(f"  Synonyms: {meta.synonyms}")
        for column in table.columns:
            column_meta = self.state.columns_csv.get((name, column.name))
            annotations = [
                part
                for part in (
                    column_meta.description if column_meta else "",
                    column_meta.business_rules if column_meta else "",
                    (
                        f"examples: {column_meta.example_values}"
                        if column_meta and column_meta.example_values
                        else ""
                    ),
                )
                if part
            ]
            modifiers = []
            if column.primary_key:
                modifiers.append("PK")
            if not column.nullable:
                modifiers.append("NOT NULL")
            modifier_text = f", {', '.join(modifiers)}" if modifiers else ""
            annotation_text = f"  -- {', '.join(annotations)}" if annotations else ""
            lines.append(f"  - {column.name}: {column.type}{modifier_text}{annotation_text}")
        if table.foreign_keys:
            joins = ", ".join(
                f"{name}.{fk.constrained_column} -> {fk.referred_table}.{fk.referred_column}"
                for fk in table.foreign_keys
            )
            lines.append(f"  Foreign keys: {joins}")
        return "\n".join(lines)

    def _relevant_golden_examples(self, selected: list[str]) -> list[GoldenExample]:
        selected_set = set(selected)
        return [
            example
            for example in self.state.golden_examples
            if any(table in example.sql for table in selected_set)
        ]

    async def build_context(
        self, question: str, history: list[ChatMessage], complete: Completer | None
    ) -> str:
        """Two-stage context: route to relevant tables, then assemble details."""
        if self._needs_routing() and complete is not None:
            selected = await self._select_tables(question, history, complete)
        else:
            selected = list(self.state.catalog.tables)

        parts = [f"## Relevant tables ({self._settings.dialect} dialect)"]
        parts.extend(self._table_block(name) for name in selected)

        if self.state.markdown_docs:
            parts.append("## Business documentation")
            parts.extend(
                f"### {filename}\n{content}" for filename, content in self.state.markdown_docs
            )

        examples = self._relevant_golden_examples(selected)
        if examples:
            parts.append("## Golden examples (verified question -> SQL pairs)")
            parts.extend(f"Q: {e.question}\nSQL:\n{e.sql}" for e in examples)

        return "\n\n".join(parts)
