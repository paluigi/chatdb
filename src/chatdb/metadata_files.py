"""Reading and writing the curated ``tables.csv`` and ``columns.csv`` files.

The header names are the on-disk contract with :mod:`chatdb.metadata`, which
reads these files by exact column name. They are declared once here so the
metadata tools and the loader cannot drift apart silently.
"""

import csv
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

TABLES_FILE = "tables.csv"
COLUMNS_FILE = "columns.csv"
GOLDEN_MARKDOWN_FILE = "golden_examples.md"
GOLDEN_CSV_FILE = "golden_examples.csv"
TABLES_HEADER = ("table_name", "description", "synonyms")
COLUMNS_HEADER = (
    "table_name",
    "column_name",
    "description",
    "business_rules",
    "example_values",
)
GOLDEN_CSV_HEADER = ("question", "sql")


class MetadataFormatError(Exception):
    """A metadata file exists but ChatDB would not read it as intended."""

    def __init__(self, filename: str, detail: str) -> None:
        super().__init__(f"{filename} {detail}")
        self.filename = filename
        self.detail = detail


@dataclass
class CsvRow:
    line: int  # 1-based line number in the file; 0 for a row not written yet
    values: dict[str, str]
    extra: int = 0  # values beyond the header's columns, a sign of an unquoted comma


class CuratedCsv:
    """One metadata CSV: tolerant reading, append-only growth, single-cell updates."""

    def __init__(self, path: Path, header: tuple[str, ...]) -> None:
        self.path = path
        self.header = header

    def exists(self) -> bool:
        return self.path.is_file()

    def read(self) -> list[CsvRow]:
        """Rows as ChatDB sees them (values stripped); empty if the file does not exist."""
        if not self.path.is_file():
            return []
        try:
            with self.path.open(encoding="utf-8-sig", newline="") as handle:
                # Strict, unlike the app's lenient reader: a line that only looks right in
                # an editor (an unquoted line break, a quote left open) is reported here.
                reader = csv.DictReader(handle, strict=True)
                self._require_header(reader.fieldnames or [])
                return [
                    CsvRow(
                        line=reader.line_num,
                        extra=len(row.get(None) or ()),
                        values={
                            key: (value or "").strip()
                            for key, value in row.items()
                            if key is not None
                        },
                    )
                    for row in reader
                ]
        except UnicodeDecodeError as error:
            raise MetadataFormatError(
                self.path.name, "is not UTF-8 encoded; re-save it as UTF-8"
            ) from error
        except csv.Error as error:
            # For a quote that is never closed the reader stops one line early.
            line = reader.line_num + (1 if "unexpected end of data" in str(error) else 0)
            raise MetadataFormatError(
                self.path.name,
                f"is not valid CSV near line {line} ({error}); ChatDB will not read it the "
                "way it looks in an editor",
            ) from error

    def fieldnames(self) -> list[str]:
        """The file's own column order (and any extra columns), so rewritten rows line up."""
        with self.path.open(encoding="utf-8-sig", newline="") as handle:
            return list(csv.DictReader(handle).fieldnames or [])

    def append(self, rows: Iterable[Mapping[str, str]]) -> int:
        """Add rows to the end of the file, creating it if needed. Existing bytes are untouched."""
        new_rows = [dict(row) for row in rows]
        if not new_rows:
            return 0
        if self.path.is_file():
            self.read()  # refuse to extend a file ChatDB cannot read
            raw = self.path.read_bytes()
            terminator = "\r\n" if b"\r\n" in raw else "\n"
            needs_newline = bool(raw) and not raw.endswith(b"\n")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8", newline="") as handle:
                if needs_newline:
                    handle.write(terminator)
                self._writer(handle, self.fieldnames(), terminator).writerows(new_rows)
        else:
            self._write_all(list(self.header), [CsvRow(0, row) for row in new_rows])
        return len(new_rows)

    def set_value(self, key: Mapping[str, str], changes: Mapping[str, str]) -> bool:
        """Set fields on the row selected by ``key``, adding the row if it is missing."""
        existed = self.path.is_file()
        rows = self.read()
        fieldnames = self.fieldnames() if existed else list(self.header)
        for name in changes:
            if name not in fieldnames:
                raise MetadataFormatError(self.path.name, f"has no {name!r} column")

        row = next(
            (
                candidate
                for candidate in rows
                if all(candidate.values.get(k) == v for k, v in key.items())
            ),
            None,
        )
        if row is None:
            row = CsvRow(0, {name: key.get(name, "") for name in fieldnames})
            rows.append(row)
        updated = {name: value for name, value in changes.items() if row.values.get(name) != value}
        if not updated and row.line:
            return False

        row.values.update(updated)
        self._write_all(fieldnames, rows)
        return True

    # --- internals -------------------------------------------------------------

    def _require_header(self, fieldnames: list[str]) -> None:
        missing = [name for name in self.header if name not in fieldnames]
        if missing:
            raise MetadataFormatError(
                self.path.name,
                f"is missing the column(s) {', '.join(map(repr, missing))}. The header must be "
                f"comma-separated with exactly these names: {', '.join(self.header)}",
            )

    def _write_all(self, fieldnames: list[str], rows: Iterable[CsvRow]) -> None:
        """Replace the file atomically, keeping its encoding marker and line endings."""
        raw = self.path.read_bytes() if self.path.is_file() else b""
        terminator = "\r\n" if b"\r\n" in raw else "\n"
        encoding = "utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf-8"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        try:
            with temporary.open("w", encoding=encoding, newline="") as handle:
                writer = self._writer(handle, fieldnames, terminator)
                writer.writeheader()
                writer.writerows(row.values for row in rows)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    @staticmethod
    def _writer(handle, fieldnames: list[str], terminator: str) -> csv.DictWriter:
        return csv.DictWriter(
            handle, fieldnames=fieldnames, lineterminator=terminator, extrasaction="ignore"
        )
