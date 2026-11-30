"""Local SQLite persistence for chat sessions, messages and cached query results."""

import datetime as dt
import json
import sqlite3
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_sessions (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_messages (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    sql_query TEXT,
    columns_json TEXT,
    rows_json TEXT,
    total_rows INTEGER,
    is_truncated INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_messages_session ON chat_messages(session_id, created_at);
"""


@dataclass
class ChatSession:
    id: str
    title: str
    created_at: str
    updated_at: str


@dataclass
class ChatMessage:
    id: str
    session_id: str
    role: str
    content: str
    sql_query: str | None = None
    columns: list[str] | None = None
    rows: list[dict[str, Any]] | None = None
    total_rows: int | None = None
    is_truncated: bool = False
    created_at: str = ""


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="microseconds")


def _new_id() -> str:
    return str(uuid.uuid4())


class ChatRepository:
    """Chat history persistence over a dedicated SQLite database."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    @contextmanager
    def _connect(self) -> Generator[sqlite3.Connection, None, None]:
        connection = sqlite3.connect(self._db_path)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            yield connection
            connection.commit()
        finally:
            connection.close()

    def init_schema(self) -> None:
        with self._connect() as connection:
            connection.executescript(_SCHEMA)

    # --- sessions -----------------------------------------------------------

    def create_session(self, title: str = "New chat") -> ChatSession:
        now = _now()
        session = ChatSession(id=_new_id(), title=title, created_at=now, updated_at=now)
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO chat_sessions (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (session.id, session.title, session.created_at, session.updated_at),
            )
        return session

    def get_session(self, session_id: str) -> ChatSession | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id, title, created_at, updated_at FROM chat_sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
        return ChatSession(*row) if row else None

    def list_sessions(self) -> list[ChatSession]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id, title, created_at, updated_at FROM chat_sessions "
                "ORDER BY updated_at DESC"
            ).fetchall()
        return [ChatSession(*row) for row in rows]

    def set_session_title(self, session_id: str, title: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE chat_sessions SET title = ?, updated_at = ? WHERE id = ?",
                (title, _now(), session_id),
            )

    def touch_session(self, session_id: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE chat_sessions SET updated_at = ? WHERE id = ?", (_now(), session_id)
            )

    def delete_session(self, session_id: str) -> None:
        with self._connect() as connection:
            connection.execute("DELETE FROM chat_sessions WHERE id = ?", (session_id,))

    def most_recent_session(self) -> ChatSession | None:
        sessions = self.list_sessions()
        return sessions[0] if sessions else None

    # --- messages -----------------------------------------------------------

    def add_message(
        self,
        session_id: str,
        role: str,
        content: str,
        *,
        sql_query: str | None = None,
        columns: list[str] | None = None,
        rows: list[dict[str, Any]] | None = None,
        total_rows: int | None = None,
        is_truncated: bool = False,
    ) -> ChatMessage:
        message = ChatMessage(
            id=_new_id(),
            session_id=session_id,
            role=role,
            content=content,
            sql_query=sql_query,
            columns=columns,
            rows=rows,
            total_rows=total_rows,
            is_truncated=is_truncated,
            created_at=_now(),
        )
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO chat_messages (id, session_id, role, content, sql_query, "
                "columns_json, rows_json, total_rows, is_truncated, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    message.id,
                    message.session_id,
                    message.role,
                    message.content,
                    message.sql_query,
                    json.dumps(columns) if columns is not None else None,
                    json.dumps(rows) if rows is not None else None,
                    message.total_rows,
                    int(message.is_truncated),
                    message.created_at,
                ),
            )
        self.touch_session(session_id)
        return message

    def _row_to_message(self, row: sqlite3.Row) -> ChatMessage:
        return ChatMessage(
            id=row["id"],
            session_id=row["session_id"],
            role=row["role"],
            content=row["content"],
            sql_query=row["sql_query"],
            columns=json.loads(row["columns_json"]) if row["columns_json"] else None,
            rows=json.loads(row["rows_json"]) if row["rows_json"] else None,
            total_rows=row["total_rows"],
            is_truncated=bool(row["is_truncated"]),
            created_at=row["created_at"],
        )

    def get_messages(self, session_id: str) -> list[ChatMessage]:
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT * FROM chat_messages WHERE session_id = ? ORDER BY created_at, rowid",
                (session_id,),
            ).fetchall()
        return [self._row_to_message(row) for row in rows]

    def recent_messages(self, session_id: str, limit: int) -> list[ChatMessage]:
        """Last ``limit`` messages in chronological order (for agent context)."""
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT * FROM chat_messages WHERE session_id = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (session_id, limit),
            ).fetchall()
        return [self._row_to_message(row) for row in reversed(rows)]

    def get_message(self, message_id: str) -> ChatMessage | None:
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                "SELECT * FROM chat_messages WHERE id = ?", (message_id,)
            ).fetchone()
        return self._row_to_message(row) if row else None
