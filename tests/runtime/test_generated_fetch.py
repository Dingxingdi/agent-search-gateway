import asyncio
import json
import logging
from collections.abc import Sequence
from unittest.mock import Mock

import httpx
import pytest

from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.contracts.execution import ChatMessage, LLMInvocation, PreparedLLMClient
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.options import OptionError
from agent_search_gateway.contracts.requests import FetchOverrides, URLFetchRequest
from agent_search_gateway.contracts.results import URLFetchCandidate
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.credentials.rate_limit import SelectionBudget
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.fetch import generated as generated_fetch
from agent_search_gateway.fetch.generated import LLMFetchProvider
from agent_search_gateway.fetch.options import FetchPreflight
from agent_search_gateway.fetch.parser import parse_fetch_markdown
from agent_search_gateway.fetch.sources import FetchScheduler
from agent_search_gateway.fetch.workflow import FetchWorkflow
from agent_search_gateway.input_limits import PreparedInput
from agent_search_gateway.llm.prompts import fetch_content_messages
from agent_search_gateway.llm.stages import LLMStages
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.llm.anthropic_messages import AnthropicMessagesClient
from agent_search_gateway.providers.llm.common import ProtocolLLMClient
from agent_search_gateway.providers.llm.gemini_interactions import GeminiInteractionsClient
from agent_search_gateway.providers.llm.openai_chat import OpenAIChatCompletionsClient
from agent_search_gateway.providers.llm.openai_responses import OpenAIResponsesClient
from agent_search_gateway.providers.llm.pooled import PooledLLMClient
from agent_search_gateway.runtime.bindings import BoundInstance
from agent_search_gateway.storage.url_store import URLStore
from agent_search_gateway.url_normalization import normalize_url
from tests.support.fakes import FakeURLFetchProvider, pooled_web
from tests.support.instance_config import declare, native
from tests.support.llm_stages import make_llm_stages
from tests.support.logging import structured_test_logger

_URL = normalize_url("https://example.test/page?x=1")
_BODY = "    code  \n\n## Details\n\nexample  \n"
_MARKDOWN = "## Content\r\n" + _BODY


def _chat(text: str) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})


def _client(
    http: httpx.AsyncClient,
    gate: CapacityGate,
    *,
    adapter_type: type[ProtocolLLMClient] = OpenAIChatCompletionsClient,
    limit: int = 8192,
    logger: logging.Logger | None = None,
) -> PooledLLMClient:
    policy = RetryPolicy(1, 0, 0, 1)
    adapters = [
        adapter_type(
            name="main",
            api_url=f"https://{host}.test",
            secret=SecretValue("fixture"),
            executor=HttpExecutor(http, policy, provider_name="main", logger=logger),
            retry_policy=policy,
            request_body_bytes=limit,
            logger=logger,
        )
        for host in ("first", "second")
    ]
    pool = CredentialPool[PreparedLLMClient](
        "llm",
        "main",
        [CredentialMember(adapter, gate) for adapter in adapters],
        strategy="fill_first",
    )
    return PooledLLMClient(pool, adapters[0].prepare_request)


def _chat_fetch(client: PooledLLMClient) -> LLMFetchProvider:
    return LLMFetchProvider(
        client, LLMInvocation("main", "body"), protocol="openai", api_endpoint="chat_completions"
    )


def _fetch_binding(
    client: PooledLLMClient,
    protocol: str = "openai",
    endpoint: str = "chat_completions",
    defaults: dict[str, object] | None = None,
) -> BoundInstance:
    row = {
        "name": "reader",
        "enabled": True,
        "interface": "fetch",
        "model": "body",
        "extra_body": defaults or {},
    }
    settings = {
        "type": "llm",
        "protocol": protocol,
        "api_endpoint": endpoint,
        "instances": [row],
    }
    [provider] = declare({"providers": {"main": settings}})
    [item] = provider.instances
    return BoundInstance(item, client, protocol, endpoint)


def _stages(client: PooledLLMClient) -> LLMStages:
    stage = LLMInvocation("main", "judge")
    return make_llm_stages(
        {"main": client}, judge=stage, safety=stage, content_clean=stage, focus_summary=stage
    )


@pytest.mark.parametrize(
    "answer",
    [" " + _MARKDOWN, _MARKDOWN, "## Unavailable"],
    ids=["malformed", "valid", "unavailable"],
)
async def test_llm_fetch_does_not_reacquire_the_reserved_slot(
    answer: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = CapacityGate(1)
    sends = []
    held_at_parse = []

    def observe(text: str) -> URLFetchCandidate:
        held_at_parse.append(gate.in_use)
        return parse_fetch_markdown(text)

    monkeypatch.setattr(generated_fetch, "parse_fetch_markdown", observe)

    def respond(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        sends.append((request.url.host, model, gate.in_use))
        if model == "judge":
            return _chat('{"ok": true}')
        return _chat(answer if request.url.host == "first.test" else _MARKDOWN)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = _client(http, gate)
        main = _fetch_binding(client)
        stages = _stages(client)
        fallback = FakeURLFetchProvider("jina")
        [reader] = native("jina", "reader", enabled=True).instances
        view = {
            main.resolved.key: main,
            reader.key: BoundInstance(
                reader, pooled_web(fallback, adapter_key=("reader", "fetch"))
            ),
        }
        scheduler = FetchScheduler(view, stages)
        prepared = FetchPreflight(view).prepare_fetch_options({}, url=_URL)
        async with asyncio.timeout(2):
            outcome = await scheduler.fetch_until_accepted(_URL, prepared=prepared)

    assert sends == [("first.test", "body", 1), ("first.test", "judge", 1)]
    assert held_at_parse == [0]
    assert gate.in_use == 0
    assert outcome.kind == "accepted"
    if answer == _MARKDOWN:
        assert outcome.candidate == URLFetchCandidate(_BODY, _BODY)
        assert fallback.calls == []
    else:
        assert outcome.candidate == fallback.result
        assert fallback.calls == [_URL]
        assert len(outcome.failures) == (0 if answer == "## Unavailable" else 1)


def _unexpected(request: httpx.Request) -> httpx.Response:
    pytest.fail("preflight failure reached upstream")


@pytest.mark.parametrize(
    "field",
    [
        "model",
        "messages",
        "interface",
        "api_key",
        "api_endpoint",
        "api_url",
        "protocol",
        "command",
        "timeout_seconds",
        "pass_env",
        "max_concurrency",
        "rate_limits",
        "extra_body",
        "fetch_llm",
    ],
)
async def test_llm_options_fail_before_reading_ready_cache_or_sending(
    field: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = URLStore()
    store.get_or_create(_URL)
    store.accept_candidate(_URL, content=_BODY)
    store.mark_ready(_URL)
    read = Mock(wraps=store.get_or_create)
    monkeypatch.setattr(store, "get_or_create", read)
    async with httpx.AsyncClient(transport=httpx.MockTransport(_unexpected)) as http:
        client = _client(http, CapacityGate(1))
        binding = _fetch_binding(client)
        view = {binding.resolved.key: binding}
        stages = _stages(client)
        workflow = FetchWorkflow(
            store=store, scheduler=FetchScheduler(view, stages), stages=stages, fetch_view=view
        )
        options = {"main": FetchOverrides(extra_body={field: "PRIVATE"})}
        with pytest.raises(InputFailure) as caught:
            await workflow.url_fetch(URLFetchRequest(_URL, options=options))
        assert caught.value.code == ErrorCode.BAD_REQUEST
        assert "PRIVATE" not in str(caught.value)
        read.assert_not_called()


async def test_fetch_validates_protocol_defaults_even_without_an_override() -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(_unexpected)) as http:
        client = _client(http, CapacityGate(1), adapter_type=AnthropicMessagesClient)
        provider = LLMFetchProvider(
            client, LLMInvocation("main", "body"), protocol="anthropic", api_endpoint="messages"
        )
        with pytest.raises(OptionError, match="max_tokens"):
            provider.prepare_options("fetch", {})


async def test_foreign_ticket_is_neither_consumed_nor_released() -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(_unexpected)) as http:
        gate = CapacityGate(1)
        owner = _chat_fetch(_client(http, gate))
        other = _chat_fetch(_client(http, CapacityGate(1)))
        ticket = await owner.try_reserve_fetch()
        assert ticket is not None
        try:
            with pytest.raises(ValueError, match="another pool"):
                await other.fetch_reserved(_URL, ticket, SelectionBudget(1))
            assert gate.in_use == 1
        finally:
            await ticket.release()


async def test_transport_failure_falls_back_with_one_prepared_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = CapacityGate(1)
    sends = []
    preparations = []

    def respond(request: httpx.Request) -> httpx.Response:
        sends.append((request.url.host, request.content))
        if request.url.host == "first.test":
            raise httpx.ConnectError("offline")
        return _chat(_MARKDOWN)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = _client(http, gate)
        provider = _chat_fetch(client)
        prepare = client.prepare_request

        def observe(invocation: LLMInvocation, messages: Sequence[ChatMessage]) -> PreparedInput:
            preparations.append(invocation.model)
            return prepare(invocation, messages)

        monkeypatch.setattr(client, "prepare_request", observe)
        ticket = await provider.try_reserve_fetch()
        assert ticket is not None
        result = await provider.fetch_reserved(_URL, ticket, SelectionBudget(1))

    assert result == URLFetchCandidate(_BODY, _BODY)
    assert preparations == ["body"]
    assert [host for host, _ in sends] == ["first.test", "second.test"]
    assert sends[0][1] == sends[1][1]
    assert gate.in_use == 0


def _success(endpoint: str) -> httpx.Response:
    block = {"type": "text", "text": _MARKDOWN}
    if endpoint == "chat_completions":
        return _chat(_MARKDOWN)
    if endpoint == "responses":
        message = {
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": _MARKDOWN}],
        }
        return httpx.Response(200, json={"status": "completed", "output": [message]})
    if endpoint == "messages":
        return httpx.Response(
            200,
            json={
                "type": "message",
                "role": "assistant",
                "stop_reason": "end_turn",
                "content": [block],
            },
        )
    step = {"type": "model_output", "content": [block]}
    return httpx.Response(200, json={"status": "completed", "steps": [step]})


@pytest.mark.parametrize(
    ("protocol", "endpoint", "adapter_type", "protected"),
    [
        ("openai", "chat_completions", OpenAIChatCompletionsClient, "messages"),
        ("openai", "responses", OpenAIResponsesClient, "instructions"),
        ("anthropic", "messages", AnthropicMessagesClient, "system"),
        ("gemini", "interactions", GeminiInteractionsClient, "system_instruction"),
    ],
)
async def test_fetch_wire_budget_and_private_options(
    protocol: str, endpoint: str, adapter_type: type[ProtocolLLMClient], protected: str
) -> None:
    defaults: dict[str, object] = {"tools": ["old", "discard"], "vendor": {"keep": "私有"}}
    if endpoint == "messages":
        defaults["max_tokens"] = 128
    invocation = LLMInvocation("main", "body", defaults)
    tools = [{"type": "PRIVATE_TOOL"}]
    override: dict[str, object] = {
        "stream": False,
        "temperature": 0,
        "vendor": {"child": None},
        "tools": tools,
    }
    expected = {
        "model": "body",
        **defaults,
        **override,
        "vendor": {"keep": "私有", "child": None},
    }
    system, user = fetch_content_messages(_URL)
    if endpoint == "chat_completions":
        expected.update(messages=[system, user])
    elif endpoint == "messages":
        expected.update(system=system["content"], messages=[user])
    else:
        expected.update(input=str(_URL), store=False)
        expected[protected] = system["content"]
    limit = len(httpx.Request("POST", "https://example.test", json=expected).content)
    gate = CapacityGate(1)
    logger, stream = structured_test_logger(f"tests.fetch.{endpoint}")
    sent = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request.content)
        return _success(endpoint)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        for size in (limit - 1, limit):
            client = _client(http, gate, adapter_type=adapter_type, limit=size, logger=logger)
            provider = LLMFetchProvider(
                client, invocation, protocol=protocol, api_endpoint=endpoint
            )
            with pytest.raises(OptionError):
                provider.prepare_options("fetch", {protected: "private"})
            key = InstanceKey("main", "reader")
            view = {key: _fetch_binding(client, protocol, endpoint, defaults)}
            options = FetchPreflight(view).prepare_fetch_options(
                {"main": FetchOverrides(extra_body=override)}, url=_URL
            )[key]
            assert options.private and "PRIVATE_TOOL" not in repr(options)
            assert provider.prepare_options("fetch", {}).private
            assert provider.prepare_options("fetch", {}).values == defaults
            assert options.values["tools"] is not tools
            ticket = await provider.try_reserve_fetch()
            assert ticket is not None
            if size < limit:
                with pytest.raises(ExecutionFailure) as caught:
                    await provider.fetch_reserved(
                        _URL, ticket, SelectionBudget(1), effective_options=options
                    )
                assert caught.value.reason == "input_budget_unfit"
                assert not sent
            else:
                result = await provider.fetch_reserved(
                    _URL, ticket, SelectionBudget(1), effective_options=options
                )
                assert result == URLFetchCandidate(_BODY, _BODY)
                assert await provider.fetch(_URL, effective_options=options) == result
            assert gate.in_use == 0

    assert [len(body) for body in sent] == [limit, limit]
    assert [json.loads(body) for body in sent] == [expected, expected]
    logged = stream.getvalue()
    assert "PRIVATE_TOOL" not in logged and "私有" not in logged
    assert logged.count("request_body_preview=null") == 2
    assert logged.count("response_body_preview=null") == 2
