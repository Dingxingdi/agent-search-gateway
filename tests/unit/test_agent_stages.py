import asyncio
import logging
import time
from collections.abc import Sequence
from functools import partial
from pathlib import Path
from typing import Literal
from unittest.mock import create_autospec

import pytest

from agent_search_gateway.contracts.execution import AgentInvocation, ChatMessage, LLMInvocation
from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest, parse_search_request
from agent_search_gateway.errors import ConfigFailure, ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.llm.prompts import llm_paper_search_messages, llm_search_messages
from agent_search_gateway.llm.stages import agent_search_markdown, llm_search_markdown
from agent_search_gateway.observability import agent_model_context, agent_model_is_private
from agent_search_gateway.providers.agent.antigravity_cli import run_antigravity
from agent_search_gateway.providers.agent.runner import AntigravityRunner
from agent_search_gateway.runtime.bindings import BoundInstance
from agent_search_gateway.search.plan import prepare_plan
from tests.support.fakes import FakeLLMClient
from tests.support.instance_config import declare


@pytest.mark.parametrize("model", ["configured", "other", None])
def test_agent_search_cannot_inject_even_the_configured_model(model: str | None) -> None:
    with pytest.raises(InputFailure, match="instance") as caught:
        parse_search_request(
            {"question": "q", "providers": {"antigravity": [{"instance": "web", "model": model}]}}
        )
    assert caught.value.code is ErrorCode.BAD_REQUEST


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param(SearchEntry(extra_body={}), id="empty-body"),
        pytest.param(SearchEntry(extra_body={"command": "PRIVATE"}), id="command"),
        pytest.param(SearchEntry(extra_body={"pass_env": ["PRIVATE"]}), id="env"),
    ],
)
def test_agent_binding_rejects_unsafe_entries(entry: SearchEntry) -> None:
    (provider,) = declare(
        {
            "providers": {
                "antigravity": {
                    "credentials": [{}],
                    "instances": [{"interface": "web", "name": "web", "enabled": True}],
                }
            }
        }
    )
    (instance,) = provider.instances
    runner = create_autospec(AntigravityRunner, instance=True)
    request = SearchRequest(question="q", providers={"antigravity": (entry,)})
    with pytest.raises(InputFailure) as caught:
        prepare_plan(request, {instance.key: BoundInstance(instance, runner)})
    assert caught.value.code is ErrorCode.BAD_REQUEST
    assert "PRIVATE" not in repr(caught.value)
    assert caught.value.__context__ is caught.value.__cause__ is None
    runner.assert_not_called()


@pytest.mark.parametrize(
    "model",
    [
        pytest.param("   ", id="blank"),
        pytest.param("  --PRIVATE", id="flag"),
        pytest.param("PRIVATE\x00", id="nul"),
        pytest.param("PRIVATE\n", id="newline"),
        pytest.param("PRIVATE\x85", id="c1"),
        pytest.param("PRIVATE\ud800", id="surrogate"),
    ],
)
def test_agent_instance_rejects_unsafe_models(model: str) -> None:
    row = {"interface": "web", "name": "web", "enabled": True, "model": model}
    with pytest.raises(ConfigFailure) as caught:
        declare({"providers": {"antigravity": {"instances": [row]}}})
    assert "providers.antigravity.instances[0].model" in str(caught.value)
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

    invocation = AgentInvocation("agy", "configured")

    async def run_private() -> None:
        with pytest.raises(asyncio.CancelledError), agent_model_context(supplied=True):
            await agent_search_markdown(runner, invocation, "question", "web")
        assert not agent_model_is_private()

    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        task = group.create_task(run_private())
        await entered.wait()
        task.cancel()
        await cleaning.wait()
        assert await agent_search_markdown(runner, invocation, "question", "web") == "plain"
        release.set()


@pytest.mark.parametrize("model", [None, "configured-model"])
@pytest.mark.parametrize("interface", ["web", "academic"])
async def test_agent_and_llm_search_use_the_same_interface_prompts(
    model: str | None, interface: Literal["web", "academic"], caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[tuple[str | None, Sequence[ChatMessage]]] = []

    async def runner(pin: str | None, messages: Sequence[ChatMessage]) -> str:
        calls.append((pin, messages))
        return "  raw-markdown  "

    invocation = LLMInvocation("same", "llm-model")
    client = FakeLLMClient("same", text_result="llm text")
    logger = logging.getLogger("agent_search_gateway.llm.stages")
    caplog.set_level(logging.DEBUG, logger=logger.name)
    prompt = llm_paper_search_messages if interface == "academic" else llm_search_messages
    result = await agent_search_markdown(
        runner, AgentInvocation("same", model), "prompt", interface
    )
    assert result == "raw-markdown"
    assert calls == [(model, prompt("prompt"))]
    assert not client.text_calls and not client.json_calls
    assert not caplog.records
    assert (
        await llm_search_markdown(
            client, invocation, "llm", interface, logger=logger, monotonic=time.monotonic
        )
        == "llm text"
    )
    assert len(calls) == 1
    assert client.text_calls == [(invocation, prompt("llm"))]
    assert [getattr(record, "gateway_event", None) for record in caplog.records] == [
        "llm_stage_started",
        "llm_stage_completed",
    ]


async def test_missing_agent_executable_fails_the_selected_call(tmp_path: Path) -> None:
    runner = partial(
        run_antigravity,
        provider_name="antigravity",
        command=str(tmp_path / "missing"),
        timeout_seconds=2,
        pass_env=(),
        quota=None,
    )
    with pytest.raises(ExecutionFailure) as caught:
        await agent_search_markdown(runner, AgentInvocation("antigravity"), "prompt", "web")
    assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    assert caught.value.reason == "spawn_failure"


@pytest.mark.parametrize("mode", ["empty", "cancelled"])
async def test_agent_stage_empty_text_and_cancellation(mode: str) -> None:
    async def runner(model: str | None, messages: Sequence[ChatMessage]) -> str:
        if mode == "cancelled":
            raise asyncio.CancelledError
        return "  "

    if mode == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await agent_search_markdown(runner, AgentInvocation("same"), "prompt", "web")
    else:
        with pytest.raises(ExecutionFailure) as caught:
            await agent_search_markdown(runner, AgentInvocation("same"), "prompt", "web")
        assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
        assert caught.value.reason == "empty_response"
