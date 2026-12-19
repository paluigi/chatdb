"""Multi-turn natural-language-to-SQL agent: prompt assembly, self-correction loop, privacy gate."""

from dataclasses import dataclass
from typing import Any, Protocol

from openai import AsyncOpenAI
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from .config import Settings
from .db_state import ChatMessage, ChatRepository
from .db_target import TargetDatabase
from .guardrail import GuardrailViolationError, validate_and_bound_sql
from .metadata import MetadataService

HISTORY_MESSAGES = 6  # recent turns fed back to the LLM for follow-up questions


class LLMClient(Protocol):
    async def complete(
        self, messages: list[dict[str, str]], *, temperature: float = 0.0
    ) -> str: ...


class OpenAIChatClient:
    """Async chat client for any OpenAI-compatible endpoint (OpenAI, Ollama, vLLM...)."""

    def __init__(self, base_url: str, api_key: str, model: str) -> None:
        self._client = AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=120.0)
        self._model = model

    async def complete(self, messages: list[dict[str, str]], *, temperature: float = 0.0) -> str:
        response = await self._client.chat.completions.create(
            model=self._model, messages=messages, temperature=temperature
        )
        return (response.choices[0].message.content or "").strip()


@dataclass
class AgentResult:
    content: str
    is_error: bool = False
    sql_query: str | None = None
    columns: list[str] | None = None
    rows: list[dict[str, Any]] | None = None
    total_rows: int | None = None
    is_truncated: bool = False


def _preview_text(columns: list[str], rows: list[dict[str, Any]], limit: int) -> str:
    preview = rows[:limit]
    lines = [" | ".join(columns)]
    lines += [" | ".join(str(value)[:200] for value in row.values()) for row in preview]
    return "\n".join(lines)


class QueryAgent:
    """Orchestrates NL -> validated SQL -> results -> optional NL summary."""

    def __init__(
        self,
        settings: Settings,
        target_db: TargetDatabase,
        repo: ChatRepository,
        metadata: MetadataService,
        llm: LLMClient,
    ) -> None:
        self._settings = settings
        self._target = target_db
        self._repo = repo
        self._metadata = metadata
        self._llm = llm

    async def ask(self, session_id: str, question: str) -> AgentResult:
        """Answer one user question within a chat session."""
        history = await run_in_threadpool(self._repo.recent_messages, session_id, HISTORY_MESSAGES)
        if history and history[-1].role == "user" and history[-1].content == question:
            history = history[:-1]  # the route persists the question before calling us

        context = await self._metadata.build_context(question, history, self._llm.complete)
        messages = self._initial_messages(question, history, context)

        last_sql: str | None = None
        last_error: str | None = None
        for attempt in range(1, self._settings.max_retries + 1):
            try:
                raw = await self._llm.complete(messages)
            except Exception as error:  # transport/auth failures are not self-correctable
                return AgentResult(content=f"LLM request failed: {error}", is_error=True)

            try:
                sql = validate_and_bound_sql(
                    raw, self._settings.dialect, self._settings.max_returned_rows
                )
                columns, rows = await run_in_threadpool(self._target.execute, sql)
            except (GuardrailViolationError, SQLAlchemyError) as error:
                last_sql, last_error = raw, str(error)
                messages.append({"role": "assistant", "content": raw})
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"Attempt {attempt} failed with error: {error}. "
                            "Fix the SQL and try again. Respond with a corrected "
                            "read-only SELECT query only."
                        ),
                    }
                )
                continue

            return await self._finalize(question, sql, columns, rows)

        return AgentResult(
            content=(
                f"I could not produce a valid query after {self._settings.max_retries} attempts. "
                f"Last error: {last_error}"
            ),
            is_error=True,
            sql_query=last_sql,
        )

    # --- internals -----------------------------------------------------------

    def _initial_messages(
        self, question: str, history: list[ChatMessage], context: str
    ) -> list[dict[str, str]]:
        system = (
            f"You are a senior data analyst writing {self._settings.dialect} SQL. "
            "Generate exactly ONE read-only SELECT query (CTEs and UNION/INTERSECT/EXCEPT are "
            "allowed) that answers the user's question.\n"
            "Rules:\n"
            "- Only read-only SELECT statements: INSERT/UPDATE/DELETE/DDL/PRAGMA and any "
            "command statements are rejected by the system.\n"
            "- Use only tables and columns from the provided schema context.\n"
            f"- The system caps results at LIMIT {self._settings.max_returned_rows}.\n"
            "- Respond with the SQL query ONLY: no explanations, no markdown fences."
        )
        messages: list[dict[str, str]] = [{"role": "system", "content": system}]
        for message in history:
            if message.role == "user":
                messages.append({"role": "user", "content": message.content})
            else:
                # Assistant history turns carry the SQL so follow-ups can refine it.
                messages.append(
                    {
                        "role": "assistant",
                        "content": (
                            f"SQL:\n{message.sql_query}" if message.sql_query else message.content
                        ),
                    }
                )
        messages.append({"role": "user", "content": f"{context}\n\n---\n\nQuestion: {question}"})
        return messages

    async def _finalize(
        self,
        question: str,
        sql: str,
        columns: list[str],
        rows: list[dict[str, Any]],
    ) -> AgentResult:
        summary: str | None = None
        if self._settings.send_data_to_llm:
            summary = await self._summarize(question, sql, columns, rows)
        total_rows = len(rows)
        return AgentResult(
            content=summary or "Query executed successfully.",
            sql_query=sql,
            columns=columns,
            rows=rows,
            total_rows=total_rows,
            is_truncated=total_rows >= self._settings.max_returned_rows,
        )

    async def _summarize(
        self, question: str, sql: str, columns: list[str], rows: list[dict[str, Any]]
    ) -> str | None:
        """Privacy gate: only runs when SEND_DATA_TO_LLM=true."""
        preview = _preview_text(columns, rows, self._settings.preview_rows)
        messages = [
            {
                "role": "system",
                "content": (
                    "You are a data analyst. Answer the user's question in 2-4 concise "
                    "sentences, citing the key numbers from the query results."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Question: {question}\n\nSQL executed:\n{sql}\n\n"
                    f"Total rows: {len(rows)}\n\nResults (first row is the header):\n{preview}"
                ),
            },
        ]
        try:
            return await self._llm.complete(messages, temperature=0.2)
        except Exception:
            return None  # summary is optional; the query itself already succeeded
