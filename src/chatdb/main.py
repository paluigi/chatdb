"""FastAPI application: routes, HTMX endpoints and Excel export."""

import html
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from .agent import LLMClient, OpenAIChatClient, QueryAgent
from .config import Settings
from .db_state import ChatMessage, ChatRepository
from .db_target import TargetDatabase
from .metadata import MetadataService

_PACKAGE_DIR = Path(__file__).parent
_DEFAULT_TITLE = "New chat"
_TITLE_MAX_CHARS = 60

XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@dataclass
class MessagePair:
    """A user bubble and the assistant reply that answered it."""

    user: ChatMessage | None
    assistant: ChatMessage | None = None


def build_xlsx(columns: list[str], rows: list[dict]) -> BytesIO:
    """Build an in-memory workbook: bold frozen header row, auto-sized columns."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Query result"

    sheet.append(columns)
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    sheet.freeze_panes = "A2"

    for row in rows:
        sheet.append([row.get(column) for column in columns])

    for index in range(1, len(columns) + 1):
        column_cells = next(sheet.iter_cols(min_col=index, max_col=index))
        longest = max(
            (len(str(cell.value)) if cell.value is not None else 0) for cell in column_cells
        )
        sheet.column_dimensions[get_column_letter(index)].width = min(60, longest + 2)

    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    return buffer


class ChatApp:
    """Composition root wiring settings, databases, metadata, agent and routes."""

    def __init__(self, settings: Settings, llm_client: LLMClient | None = None) -> None:
        self.settings = settings
        self.repo = ChatRepository(settings.app_state_dir / "app_state.db")
        self.target_db = TargetDatabase(settings)
        self.metadata = MetadataService(settings, catalog_provider=self.target_db.introspect)
        self.llm = llm_client or OpenAIChatClient(
            settings.llm_base_url, settings.llm_api_key, settings.llm_model
        )
        self.agent = QueryAgent(settings, self.target_db, self.repo, self.metadata, self.llm)
        self.metadata_error: str | None = None
        self.templates = Jinja2Templates(directory=str(_PACKAGE_DIR / "templates"))
        self.app = FastAPI(title="ChatDB", lifespan=self._lifespan)
        self.app.mount(
            "/static", StaticFiles(directory=str(_PACKAGE_DIR / "static")), name="static"
        )
        self._register_routes()

    # --- lifecycle -------------------------------------------------------------

    def load_metadata(self) -> None:
        """Reload schema introspection + curated files; failures stay visible but non-fatal."""
        try:
            self.metadata.reload()
            self.metadata_error = None
        except Exception as error:  # noqa: BLE001 - surfaced in the UI banner
            self.metadata_error = str(error)

    @asynccontextmanager
    async def _lifespan(self, _app: FastAPI) -> AsyncIterator[None]:
        await run_in_threadpool(self.load_metadata)
        yield

    # --- routes -------------------------------------------------------------------

    def _register_routes(self) -> None:
        app = self.app

        @app.get("/", include_in_schema=False)
        async def root() -> Response:
            session = await run_in_threadpool(self.repo.most_recent_session)
            if session is None:
                session = await run_in_threadpool(self.repo.create_session)
            return RedirectResponse(f"/chats/{session.id}", status_code=303)

        @app.get("/chats/{session_id}")
        async def get_chat(request: Request, session_id: str) -> Response:
            session = await run_in_threadpool(self.repo.get_session, session_id)
            if session is None:
                raise HTTPException(status_code=404, detail="Chat session not found")
            messages = await run_in_threadpool(self.repo.get_messages, session_id)
            context = await self._base_context(session_id)
            context.update(session=session, message_pairs=self._group_pairs(messages))
            return self.templates.TemplateResponse(request, "chat.html", context)

        @app.post("/chats/new", include_in_schema=False)
        async def new_chat(request: Request) -> Response:
            session = await run_in_threadpool(self.repo.create_session)
            url = f"/chats/{session.id}"
            if request.headers.get("HX-Request") == "true":
                return Response(status_code=200, headers={"HX-Redirect": url})
            return RedirectResponse(url, status_code=303)

        @app.delete("/chats/{session_id}", include_in_schema=False)
        async def delete_chat(request: Request, session_id: str) -> Response:
            await run_in_threadpool(self.repo.delete_session, session_id)
            referer = request.headers.get("referer", "")
            if f"/chats/{session_id}" in referer:
                # The currently open chat was deleted: fall back to the most recent one.
                return Response(status_code=200, headers={"HX-Redirect": "/"})
            return Response(status_code=200)  # sidebar row removed via hx-swap

        @app.post("/chats/{session_id}/messages")
        async def post_message(
            request: Request, session_id: str, question: str = Form(...)
        ) -> Response:
            session = await run_in_threadpool(self.repo.get_session, session_id)
            if session is None:
                raise HTTPException(status_code=404, detail="Chat session not found")
            question = question.strip()
            if not question:
                raise HTTPException(status_code=422, detail="Question cannot be empty")

            user_message = await run_in_threadpool(
                self.repo.add_message, session_id, "user", question
            )
            title_updated = False
            if session.title == _DEFAULT_TITLE:
                title = question[:_TITLE_MAX_CHARS] + (
                    "…" if len(question) > _TITLE_MAX_CHARS else ""
                )
                await run_in_threadpool(self.repo.set_session_title, session_id, title)
                title_updated = True

            result = await self.agent.ask(session_id, question)
            assistant_message = await run_in_threadpool(
                self.repo.add_message,
                session_id,
                "assistant",
                result.content,
                sql_query=result.sql_query,
                columns=result.columns,
                rows=result.rows,
                total_rows=result.total_rows,
                is_truncated=result.is_truncated,
            )

            context = await self._base_context(session_id)
            context["settings"] = self.settings
            body = self.templates.get_template("partials/message_pair.html").render(
                pair=MessagePair(user=user_message, assistant=assistant_message), **context
            )
            if title_updated:
                body += self.templates.get_template("partials/sidebar.html").render(
                    oob=True, **context
                )
            return HTMLResponse(body)

        @app.get("/messages/{message_id}/export.xlsx", name="export_xlsx")
        async def export_xlsx(message_id: str) -> StreamingResponse:
            message = await run_in_threadpool(self.repo.get_message, message_id)
            if message is None or message.rows is None or message.columns is None:
                raise HTTPException(status_code=404, detail="No exportable result for this message")
            buffer = await run_in_threadpool(build_xlsx, message.columns, message.rows)
            filename = f"query_result_{message_id[:8]}.xlsx"
            return StreamingResponse(
                content=iter([buffer.getvalue()]),
                media_type=XLSX_MEDIA_TYPE,
                headers={"Content-Disposition": f'attachment; filename="{filename}"'},
            )

        @app.post("/metadata/reload", include_in_schema=False)
        async def reload_metadata() -> HTMLResponse:
            await run_in_threadpool(self.load_metadata)
            if self.metadata_error:
                label = f"Load failed: {html.escape(str(self.metadata_error)[:80])}"
                css_class = "badge error"
            else:
                label = f"{self.metadata.table_count} tables loaded"
                css_class = "badge"
            return HTMLResponse(f'<span class="{css_class}" id="metadata-badge">{label}</span>')

    # --- rendering helpers ---------------------------------------------------------

    async def _base_context(self, active_session_id: str) -> dict:
        sessions = await run_in_threadpool(self.repo.list_sessions)
        metadata_label = (
            "No schema loaded"
            if self.metadata_error
            else f"{self.metadata.table_count} tables loaded"
        )
        return {
            "sessions": sessions,
            "active_session_id": active_session_id,
            "metadata_label": metadata_label,
            "metadata_error": self.metadata_error,
            "settings": self.settings,
        }

    @staticmethod
    def _group_pairs(messages: list[ChatMessage]) -> list[MessagePair]:
        pairs: list[MessagePair] = []
        for message in messages:
            if message.role == "user":
                pairs.append(MessagePair(user=message))
            elif pairs and pairs[-1].assistant is None:
                pairs[-1].assistant = message
            else:
                pairs.append(MessagePair(user=None, assistant=message))
        return pairs


def create_app(settings: Settings | None = None, llm_client: LLMClient | None = None) -> FastAPI:
    chat_app = ChatApp(settings or Settings(), llm_client)
    return chat_app.app


# uvicorn entry point: chatdb.main:app
try:
    app = create_app()
except (ValidationError, ValueError):
    # Importing without DATABASE_URL/LLM_* configured (e.g. for tests) must not crash.
    app = None  # type: ignore[assignment]
