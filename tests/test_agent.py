"""QueryAgent: retry loop, multi-turn context, privacy gate."""

import asyncio
import json

from chatdb.agent import OpenAIChatClient, QueryAgent
from chatdb.db_state import ChatRepository
from chatdb.db_target import TargetDatabase
from chatdb.metadata import MetadataService


class StubLLM:
    """Scripted LLM recording every prompt it receives."""

    def __init__(self, responses: list[str]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[list[dict], float]] = []

    async def complete(self, messages, *, temperature: float = 0.0) -> str:
        self.calls.append(([dict(m) for m in messages], temperature))
        return self.responses.pop(0)


def build_agent(make_settings, tmp_path, llm, **overrides) -> tuple[QueryAgent, ChatRepository]:
    settings = make_settings(**overrides)
    target = TargetDatabase(settings)
    repo = ChatRepository(settings.app_state_dir / "app_state.db")
    metadata = MetadataService(settings, catalog_provider=target.introspect)
    metadata.reload()
    return QueryAgent(settings, target, repo, metadata, llm), repo


def run(coro):
    return asyncio.run(coro)


def test_success_first_attempt_privacy_off(make_settings, tmp_path):
    llm = StubLLM(["SELECT COUNT(*) AS n FROM orders"])
    agent, repo = build_agent(make_settings, tmp_path, llm)
    session = repo.create_session()

    result = run(agent.ask(session.id, "How many orders?"))

    assert not result.is_error
    assert "LIMIT" in result.sql_query
    assert result.columns == ["n"]
    assert result.rows == [{"n": 3}]
    assert result.content == "Query executed successfully."
    assert result.is_truncated is False
    assert len(llm.calls) == 1  # no summary call
    # Privacy gate: no row data ever sent to the LLM.
    payload = json.dumps([m for m, _ in llm.calls])
    assert "Small widget" not in payload  # row values from the sample DB never appear


def test_self_correction_after_bad_column(make_settings, tmp_path):
    llm = StubLLM(
        [
            "SELECT nonexistent_col FROM orders",
            "SELECT COUNT(*) AS n FROM orders",
        ]
    )
    agent, repo = build_agent(make_settings, tmp_path, llm)
    session = repo.create_session()

    result = run(agent.ask(session.id, "count orders"))

    assert not result.is_error
    assert result.rows == [{"n": 3}]
    assert len(llm.calls) == 2
    fix_prompt = llm.calls[1][0][-1]["content"]
    assert "Attempt 1 failed" in fix_prompt


def test_guardrail_violation_retried(make_settings, tmp_path):
    llm = StubLLM(["DELETE FROM orders", "SELECT COUNT(*) AS n FROM orders"])
    agent, repo = build_agent(make_settings, tmp_path, llm)
    session = repo.create_session()

    result = run(agent.ask(session.id, "delete everything"))
    assert not result.is_error
    assert result.rows == [{"n": 3}]


def test_exhaustion_returns_error(make_settings, tmp_path):
    llm = StubLLM(["DELETE FROM orders"] * 5)
    agent, repo = build_agent(make_settings, tmp_path, llm)
    session = repo.create_session()

    result = run(agent.ask(session.id, "delete everything"))

    assert result.is_error
    assert "5 attempts" in result.content
    assert result.sql_query == "DELETE FROM orders"
    assert len(llm.calls) == 5


def test_privacy_on_sends_preview_rows_for_summary(make_settings, tmp_path):
    llm = StubLLM(["SELECT name FROM products", "There are 3 products."])
    agent, repo = build_agent(make_settings, tmp_path, llm, send_data_to_llm=True)
    session = repo.create_session()

    result = run(agent.ask(session.id, "list products"))

    assert not result.is_error
    assert result.content == "There are 3 products."
    assert len(llm.calls) == 2
    summary_prompt = llm.calls[1][0][-1]["content"]
    assert "Small widget" in summary_prompt  # preview rows included for summarization
    assert llm.calls[1][1] == 0.2  # summary uses a slightly higher temperature


def test_multi_turn_history_includes_previous_sql(make_settings, tmp_path):
    llm = StubLLM(["SELECT COUNT(*) AS n FROM orders", "SELECT COUNT(*) AS n FROM orders"])
    agent, repo = build_agent(make_settings, tmp_path, llm)
    session = repo.create_session()
    repo.add_message(session.id, "user", "How many orders?")
    repo.add_message(
        session.id,
        "assistant",
        "Query executed successfully.",
        sql_query="SELECT COUNT(*) FROM orders",
    )

    run(agent.ask(session.id, "and how many were shipped?"))

    prompt_messages = llm.calls[0][0]
    roles = [m["role"] for m in prompt_messages]
    assert roles == ["system", "user", "assistant", "user"]  # history + current question
    assert "SQL:\nSELECT COUNT(*) FROM orders" in prompt_messages[2]["content"]
    assert "and how many were shipped?" in prompt_messages[3]["content"]


def test_truncation_flag_when_row_cap_reached(make_settings, tmp_path):
    llm = StubLLM(["SELECT id FROM orders"])
    agent, repo = build_agent(make_settings, tmp_path, llm, max_returned_rows=2)
    session = repo.create_session()

    result = run(agent.ask(session.id, "all orders"))

    assert result.total_rows == 2
    assert result.is_truncated is True


def test_llm_transport_error_surfaces(make_settings, tmp_path):
    class BrokenLLM(StubLLM):
        async def complete(self, messages, *, temperature: float = 0.0) -> str:
            raise RuntimeError("connection refused")

    agent, repo = build_agent(make_settings, tmp_path, BrokenLLM([]))
    session = repo.create_session()

    result = run(agent.ask(session.id, "anything"))
    assert result.is_error
    assert "connection refused" in result.content


def test_openai_client_configuration(make_settings):
    client = OpenAIChatClient("http://localhost:11434/v1", "not-needed", "qwen2.5-coder")
    assert isinstance(client, OpenAIChatClient)
