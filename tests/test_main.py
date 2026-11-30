"""Web layer: routes, HTMX partials, chat flow — via FastAPI TestClient."""

import pytest
from fastapi.testclient import TestClient

from chatdb.main import create_app
from tests.test_agent import StubLLM


@pytest.fixture
def client(make_settings, tmp_path) -> TestClient:
    settings = make_settings()
    app = create_app(settings, llm_client=StubLLM(["SELECT COUNT(*) AS n FROM orders"]))
    with TestClient(app) as test_client:  # context manager runs the lifespan
        yield test_client


def session_id_of(test_client: TestClient) -> str:
    response = test_client.get("/", follow_redirects=False)
    return response.headers["location"].rsplit("/", 1)[-1]


def test_root_redirects_to_chat(client: TestClient):
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 303
    assert "/chats/" in response.headers["location"]


def test_chat_page_renders_shell_and_limit_notice(client: TestClient):
    session_id = session_id_of(client)

    response = client.get(f"/chats/{session_id}")

    assert response.status_code == 200
    assert "queries return at most" in response.text
    assert "5000" in response.text  # MAX_RETURNED_ROWS notice
    assert "hx-post" in response.text  # HTMX wired


def test_post_message_returns_pair_with_oob_sidebar(client: TestClient):
    session_id = session_id_of(client)

    response = client.post(
        f"/chats/{session_id}/messages", data={"question": "How many orders do we have?"}
    )

    assert response.status_code == 200
    assert "How many orders do we have?" in response.text  # user bubble
    assert "COUNT(*) AS n" in response.text  # SQL accordion (pretty-printed)
    assert "LIMIT" in response.text  # guardrail-injected row cap visible
    assert "Download Excel (.xlsx)" in response.text
    assert "Showing 1 of 1 rows" in response.text
    assert 'hx-swap-oob="true"' in response.text  # title updated -> sidebar OOB
    assert "How many orders do we have?" in response.text  # sidebar shows new title

    # Second message: title already set, no OOB swap expected.
    second = client.post(
        f"/chats/{session_id}/messages", data={"question": "and how many products?"}
    )
    assert 'hx-swap-oob="true"' not in second.text


def test_chat_history_shows_previous_pairs(client: TestClient, make_settings, tmp_path):
    session_id = session_id_of(client)
    client.post(f"/chats/{session_id}/messages", data={"question": "How many orders?"})

    response = client.get(f"/chats/{session_id}")

    assert "How many orders?" in response.text  # persisted history rendered


def test_xlsx_export_downloads_valid_workbook(client: TestClient):
    session_id = session_id_of(client)
    page = client.post(f"/chats/{session_id}/messages", data={"question": "count orders"})
    message_id = page.text.split("/messages/")[1].split("/export.xlsx")[0]

    response = client.get(f"/messages/{message_id}/export.xlsx")

    assert response.status_code == 200
    assert response.headers["content-disposition"].startswith("attachment;")
    assert response.headers["content-disposition"].endswith(f'query_result_{message_id[:8]}.xlsx"')

    from openpyxl import load_workbook

    workbook = load_workbook(__import__("io").BytesIO(response.content))
    sheet = workbook.active
    assert sheet.max_row == 2  # header + one data row
    assert sheet.cell(1, 1).value == "n"
    assert sheet.cell(1, 1).font.bold is True
    assert sheet.freeze_panes == "A2"


def test_delete_chat_removes_session(client: TestClient):
    session_id = session_id_of(client)

    response = client.delete(f"/chats/{session_id}")

    assert response.status_code == 200
    assert client.get(f"/chats/{session_id}").status_code == 404


def test_metadata_reload_returns_badge(client: TestClient):
    response = client.post("/metadata/reload")

    assert response.status_code == 200
    assert 'id="metadata-badge"' in response.text
    assert "tables loaded" in response.text


def test_missing_session_404(client: TestClient):
    assert client.get("/chats/does-not-exist").status_code == 404


def test_error_turn_rendered_as_error(client: TestClient, make_settings, tmp_path):
    from tests.test_agent import StubLLM as Stub

    settings = make_settings()
    app = create_app(settings, llm_client=Stub(["DELETE FROM orders"] * 5))
    with TestClient(app) as stubborn:
        session_id = session_id_of(stubborn)
        response = stubborn.post(
            f"/chats/{session_id}/messages", data={"question": "delete everything"}
        )
        assert response.status_code == 200
        assert "could not produce a valid query" in response.text
        assert "Download Excel" not in response.text  # no result payload on error turns
