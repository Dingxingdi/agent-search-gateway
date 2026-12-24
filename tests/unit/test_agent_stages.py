import asyncio
from collections.abc import Sequence

import pytest

from agent_search_gateway.contracts.execution import AgentInvocation, ChatMessage, LLMInvocation
from agent_search_gateway.contracts.options import OptionError
from agent_search_gateway.errors import ErrorCode, ExecutionFailure
from agent_search_gateway.llm.prompts import llm_search_messages
from agent_search_gateway.llm.stages import LLMStages
from agent_search_gateway.models import SearchEntry
from agent_search_gateway.observability import agent_model_is_private
from agent_search_gateway.providers.agent.options import prepare_search_agent_invocation
from tests.support.fakes import FakeLLMClient
from tests.support.llm_stages import make_llm_stages
from tests.support.logging import structured_test_logger


def test_agent_model_override_uses_presence_and_keeps_defaults() -> None:
    default = AgentInvocation("agy", "configured")
    implicit = prepare_search_agent_invocation(default, SearchEntry())
    assert implicit is not default and implicit == default
    assert implicit.diagnostic_model == "configured"
    missing = prepare_search_agent_invocation(AgentInvocation("agy"), SearchEntry())
    assert missing.model is None and not missing.model_supplied
    equal = prepare_search_agent_invocation(default, SearchEntry(model="configured"))
    assert equal.model == default.model and equal.model_supplied
    assert equal.diagnostic_model == "-" and "configured" not in repr(equal)
    other = prepare_search_agent_invocation(default, SearchEntry(model="other"))
    assert other.model == "other" and other.model_supplied
    assert default == AgentInvocation("agy", "configured")


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param(SearchEntry(extra_body={}), id="empty-body"),
        pytest.param(SearchEntry(extra_body={"command": "PRIVATE"}), id="command"),
        pytest.param(SearchEntry(extra_body={"pass_env": ["PRIVATE"]}), id="env"),
        pytest.param(SearchEntry(model="   "), id="blank"),
        pytest.param(SearchEntry(model="  --PRIVATE"), id="flag"),
        pytest.param(SearchEntry(model="PRIVATE\x00"), id="nul"),
        pytest.param(SearchEntry(model="PRIVATE\n"), id="newline"),
        pytest.param(SearchEntry(model="PRIVATE\x85"), id="c1"),
        pytest.param(SearchEntry(model="PRIVATE\ud800"), id="surrogate"),
    ],
)
def test_agent_binding_rejects_unsafe_entries(entry: SearchEntry) -> None:
    with pytest.raises(OptionError) as caught:
        prepare_search_agent_invocation(AgentInvocation("agy"), entry)
    assert "PRIVATE" not in repr(caught.value)
    assert caught.value.__context__ is caught.value.__cause__ is None


async def test_agent_model_context_is_local_through_cancelled_cleanup() -> None:
    entered = asyncio.Event()
    cleaning = asyncio.Event()
    release = asyncio.Event()

    async def runner(model: str | None, messages: Sequence[ChatMessage]) -> str:
        assert model == "configured"
        if not entered.is_set():
            entered.set()
            try:
                await asyncio.Future[None]()
            finally:
                cleaning.set()
                await release.wait()
                assert agent_model_is_private()
        assert not agent_model_is_private()
        return "plain"

    inv = LLMInvocation("unused", "unused")
    stages = make_llm_stages(
        {},
        judge=inv,
        safety=inv,
        content_clean=inv,
        focus_summary=inv,
        agent_runners={"agy": runner},
    )
    default = AgentInvocation("agy", "configured")
    private = prepare_search_agent_invocation(default, SearchEntry(model="configured"))

    async def run_private() -> None:
        with pytest.raises(asyncio.CancelledError):
            await stages.agent_search_markdown(private, "question")
        assert not agent_model_is_private()

    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        task = group.create_task(run_private())
        await entered.wait()
        task.cancel()
        await cleaning.wait()
        assert await stages.agent_search_markdown(default, "question") == "plain"
        release.set()


@pytest.mark.parametrize("model", [None, "configured-model"])
async def test_agent_web_stage_uses_existing_prompt_messages(model: str | None) -> None:
    assert hasattr(LLMStages, "agent_search_markdown"), "Agent prompt facade must be provided"
    calls: list[tuple[str | None, Sequence[ChatMessage]]] = []

    async def runner(pin: str | None, messages: Sequence[ChatMessage]) -> str:
        calls.append((pin, messages))
        return "  raw-markdown  "

    invocation = LLMInvocation("same", "llm-model")
    client = FakeLLMClient("same", text_result="llm text")
    logger, stream = structured_test_logger("tests.agent.facade")
    stages = make_llm_stages(
        {"same": client},
        judge=invocation,
        safety=invocation,
        content_clean=invocation,
        focus_summary=invocation,
        agent_runners={"same": runner},
        logger=logger,
    )
    result = await stages.agent_search_markdown(AgentInvocation("same", model), "prompt")
    assert result == "raw-markdown"
    assert calls == [(model, llm_search_messages("prompt"))]
    assert not client.text_calls and not client.json_calls
    assert "llm_stage_" not in stream.getvalue()
    assert await stages.llm_search_markdown(invocation, "llm") == "llm text"
    assert len(calls) == 1


@pytest.mark.parametrize("mode", ["missing", "empty", "cancelled"])
async def test_agent_stage_missing_runner_empty_text_and_cancellation(mode: str) -> None:
    async def runner(model: str | None, messages: Sequence[ChatMessage]) -> str:
        if mode == "cancelled":
            raise asyncio.CancelledError
        return "  "

    inv = LLMInvocation("same", "llm")
    stages = make_llm_stages(
        {},
        judge=inv,
        safety=inv,
        content_clean=inv,
        focus_summary=inv,
        agent_runners={} if mode == "missing" else {"same": runner},
    )
    if mode == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await stages.agent_search_markdown(AgentInvocation("same"), "prompt")
    else:
        with pytest.raises(ExecutionFailure) as caught:
            await stages.agent_search_markdown(AgentInvocation("same"), "prompt")
        assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
