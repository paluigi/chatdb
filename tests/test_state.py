"""ChatRepository persistence tests."""

from pathlib import Path

from chatdb.db_state import ChatRepository


def test_message_roundtrip_preserves_result_payload(tmp_path: Path):
    repo = ChatRepository(tmp_path / "state" / "app_state.db")
    session = repo.create_session()

    repo.add_message(session.id, "user", "How many orders?")
    assistant = repo.add_message(
        session.id,
        "assistant",
        "Query executed successfully.",
        sql_query="SELECT COUNT(*) AS n FROM orders",
        columns=["n"],
        rows=[{"n": 3}],
        total_rows=1,
        is_truncated=False,
    )

    loaded = repo.get_message(assistant.id)
    assert loaded is not None
    assert loaded.role == "assistant"
    assert loaded.sql_query == "SELECT COUNT(*) AS n FROM orders"
    assert loaded.columns == ["n"]
    assert loaded.rows == [{"n": 3}]
    assert loaded.total_rows == 1
    assert loaded.is_truncated is False


def test_messages_ordered_chronologically(tmp_path: Path):
    repo = ChatRepository(tmp_path / "app_state.db")
    session = repo.create_session()
    for i in range(4):
        repo.add_message(session.id, "user", f"question {i}")

    assert [m.content for m in repo.get_messages(session.id)] == [f"question {i}" for i in range(4)]
    recent = repo.recent_messages(session.id, 2)
    assert [m.content for m in recent] == ["question 2", "question 3"]


def test_delete_session_cascades_to_messages(tmp_path: Path):
    repo = ChatRepository(tmp_path / "app_state.db")
    session = repo.create_session()
    message = repo.add_message(session.id, "user", "hello")

    repo.delete_session(session.id)

    assert repo.get_session(session.id) is None
    assert repo.get_message(message.id) is None
    assert repo.get_messages(session.id) == []


def test_title_update_and_most_recent(tmp_path: Path):
    repo = ChatRepository(tmp_path / "app_state.db")
    first = repo.create_session()
    second = repo.create_session()
    assert repo.most_recent_session().id == second.id  # updated_at ordering

    repo.set_session_title(first.id, "Revenue by month")
    assert repo.get_session(first.id).title == "Revenue by month"
    assert repo.most_recent_session().id == first.id  # title update bumps updated_at

    repo.touch_session(second.id)
    assert repo.most_recent_session().id == second.id
