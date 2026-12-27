import json
import logging
import sys
import time
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest

from agent_search_gateway.config.declarations import parse_declarations
from agent_search_gateway.contracts.execution import LLMInvocation
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.options import OptionError
from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest, parse_search_request
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ConfigFailure, ErrorCode, InputFailure, ProtocolFailure
from agent_search_gateway.llm.prompts import judge_messages, llm_search_messages
from agent_search_gateway.llm.stages import llm_search_markdown
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.llm.anthropic_messages import AnthropicMessagesClient
from agent_search_gateway.providers.llm.common import ProtocolLLMClient
from agent_search_gateway.providers.llm.gemini_interactions import GeminiInteractionsClient
from agent_search_gateway.providers.llm.openai_chat import OpenAIChatCompletionsClient
from agent_search_gateway.providers.llm.openai_responses import OpenAIResponsesClient
from agent_search_gateway.providers.llm.options import prepare_llm_invocation
from agent_search_gateway.providers.llm.pooled import PooledLLMClient
from agent_search_gateway.runtime.bindings import BoundInstance
from agent_search_gateway.search.plan import LLMCall, prepare_plan
from tests.support.fakes import FakeLLMClient
from tests.support.http import llm_text_response
from tests.support.instance_config import declare
from tests.support.llm_stages import pooled_test_llm
from tests.support.logging import structured_test_logger
from tests.support.mixed_llm import mixed_runtime, mixed_toml
from tests.support.native_config import resolve_with_postprocessor


@pytest.mark.parametrize(
    ("endpoint", "override"),
    [
        ("chat_completions", {"model": "other"}),
        ("chat_completions", {"messages": []}),
        ("responses", {"store": True}),
        ("responses", {"background": True}),
        ("messages", {"max_tokens": 0}),
        ("messages", {"max_tokens": True}),
        ("interactions", {"store": True}),
        ("interactions", {"previous_interaction_id": "prior"}),
        ("interactions", {"continuation_token": "prior"}),
    ],
)
async def test_mixed_search_enforces_selected_pair_before_sending(
    tmp_path: Path, endpoint: str, override: dict[str, object]
) -> None:
    entry = SearchEntry(f"web-{endpoint}", override)
    query = SearchRequest(question="find", providers={"mixed": (entry,)})
    async with mixed_runtime(tmp_path, mixed_toml(), lambda _: httpx.Response(500)) as (
        runtime,
        calls,
    ):
        with pytest.raises(InputFailure) as caught:
            await runtime.search_orchestrator.search(query, request_id="00000001")
        assert caught.value.code is ErrorCode.BAD_REQUEST
    assert not calls


@pytest.mark.parametrize(
    ("endpoint", "payload", "category"),
    [
        ("chat_completions", {"choices": []}, "invalid_envelope"),
        (
            "responses",
            {"status": "completed", "output": [{"type": "function_call"}]},
            "provider_response",
        ),
        (
            "messages",
            {
                "type": "message",
                "role": "assistant",
                "stop_reason": "max_tokens",
                "content": [{"type": "text", "text": "partial"}],
            },
            "provider_response",
        ),
        (
            "interactions",
            {"status": "completed", "steps": [{"type": "function_call"}]},
            "provider_response",
        ),
    ],
)
async def test_mixed_pair_classifies_its_own_unusable_response(
    tmp_path: Path, endpoint: str, payload: dict[str, object], category: str
) -> None:
    name = f"web-{endpoint}"
    search = SearchRequest(question="find", providers={"mixed": (SearchEntry(name),)})
    messages = llm_search_messages("find")

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    async with mixed_runtime(tmp_path, mixed_toml(), respond) as (runtime, calls):
        [call] = prepare_plan(search, runtime.bindings.search_view).require_calls()
        assert isinstance(call, LLMCall)
        with pytest.raises(ProtocolFailure) as caught:
            await call.client.complete_text(call.invocation, messages)
        assert caught.value.code is ErrorCode.PROTOCOL_ERROR
        assert caught.value.diagnostics["category"] == category
    assert [attempt.member for attempt in calls] == ["A", "B"]
    for attempt in calls:
        attempt.check(endpoint, name, messages)


@pytest.mark.parametrize("endpoint", ["chat_completions", "responses"])
@pytest.mark.parametrize("failure", ["integer", "depth", "envelope"])
async def test_private_json_decode_limits_retry_and_fall_back(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    endpoint: str,
    failure: str,
) -> None:
    marker = "PRIVATE_OPTION"
    if failure == "integer":
        limit = sys.get_int_max_str_digits()
        if not limit:
            pytest.skip("No interpreter integer digit limit")
        value = "9" * max(5000, limit + 1)
    else:
        value = "[" * 10_000 + "0" + "]" * 10_000
    content = f'{{"{marker}":{value}}}'

    if failure != "integer":
        target = content.encode() if failure == "envelope" else content
        original_loads = json.loads

        def depth_limited_loads(payload: str | bytes | bytearray, **kwargs: Any) -> object:
            decoded = original_loads(payload, **kwargs)
            # Some decoders accept this depth. Fail only the exact envelope or inner text.
            if payload == target:
                raise RecursionError(marker)
            return decoded

        monkeypatch.setattr(json, "loads", depth_limited_loads)

    def respond(request: httpx.Request) -> httpx.Response:
        if failure == "envelope":
            return httpx.Response(200, content=content)
        return llm_text_response(request, content)

    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    toml = mixed_toml(processing=endpoint).replace(
        "max_attempts = 1", "max_attempts = 2\nbase_delay_seconds = 0.001"
    )
    messages = judge_messages("page")
    invocation = LLMInvocation("mixed", "processor", {"vendor": marker}, options_supplied=True)
    async with mixed_runtime(tmp_path, toml, respond) as (runtime, calls):
        client = runtime.bindings.directory[InstanceKey("mixed", "processor")].target
        assert isinstance(client, PooledLLMClient)
        with pytest.raises(ProtocolFailure) as caught:
            await client.complete_json(invocation, messages)

    assert [call.member for call in calls] == ["A", "A", "B", "B"]
    for call in calls:
        call.check(endpoint, "processor", messages, vendor=marker)
    error = caught.value
    assert error.code is ErrorCode.PROTOCOL_ERROR
    assert error.diagnostics["category"] == ("decode" if failure == "envelope" else "invalid_json")
    assert error.__cause__ is error.__context__ is None
    assert marker not in repr((str(error), error.args, vars(error)))
    fields = [getattr(record, "gateway_fields", {}) for record in caplog.records]
    assert sum(event.get("reason") == "protocol_retry" for event in fields) == 2
    assert marker not in caplog.text + repr(fields)


@pytest.mark.parametrize(
    ("protocol", "endpoint", "field", "value"),
    [
        ("openai", "chat_completions", "messages", "private"),
        ("openai", "responses", "input", "private"),
        ("anthropic", "messages", "system", "private"),
        ("gemini", "interactions", "system_instruction", "private"),
        ("openai", "responses", "store", True),
        ("gemini", "interactions", "stream", 0),
        ("anthropic", "messages", "max_tokens", True),
        ("anthropic", "messages", "max_tokens", 0),
    ],
)
def test_disabled_llm_checks_supplied_options_with_its_own_pair(
    protocol: str, endpoint: str, field: str, value: object
) -> None:
    rows = [
        {
            "name": "live",
            "interface": "web",
            "model": "m",
            "protocol": "openai",
            "endpoint": "responses",
        },
        {
            "name": "shadow",
            "interface": "processing",
            "enabled": False,
            "protocol": protocol,
            "endpoint": endpoint,
            "extra_body": {field: value},
        },
    ]
    with pytest.raises(ConfigFailure) as caught:
        parse_declarations({"providers": {"mixed": {"type": "llm", "instances": rows}}}, {})
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert f"providers.mixed.instances[1].extra_body.{field}" in caught.value.message
    assert "private" not in caught.value.message


@pytest.mark.parametrize(
    ("protocol", "endpoint", "body", "field"),
    [
        pytest.param("openai", "chat_completions", {"model": "private"}, "model", id="model"),
        pytest.param("openai", "chat_completions", {"messages": []}, "messages", id="messages"),
        pytest.param(
            "openai", "responses", {"conversation": "private"}, "conversation", id="session"
        ),
        pytest.param("openai", "responses", {"store": True}, "store", id="store"),
        pytest.param("gemini", "interactions", {"background": 0}, "background", id="background"),
        pytest.param(
            "gemini",
            "interactions",
            {"previous_interaction_id": "private"},
            "previous_interaction_id",
            id="interaction",
        ),
        pytest.param("anthropic", "messages", {}, "max_tokens", id="absent"),
        pytest.param("anthropic", "messages", {"max_tokens": True}, "max_tokens", id="bool"),
        pytest.param("anthropic", "messages", {"max_tokens": 0}, "max_tokens", id="zero"),
        pytest.param("anthropic", "messages", {"max_tokens": -1}, "max_tokens", id="negative"),
        pytest.param(
            "anthropic", "messages", {"max_tokens": 1, "stream": True}, "stream", id="stream"
        ),
    ],
)
def test_search_defaults_fail_before_request_options_can_repair_them(
    protocol: str, endpoint: str, body: dict[str, object], field: str
) -> None:
    alias = {
        "type": "llm",
        "credentials": [{"api_url": "https://llm.test", "api_key_env": "LLM_KEY"}],
        "instances": [
            {
                "name": "web",
                "interface": "web",
                "protocol": protocol,
                "endpoint": endpoint,
                "enabled": True,
                "model": "configured",
                "extra_body": body,
            }
        ],
    }
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor({"providers": {"main": alias}}, {"LLM_KEY": "fixture"})
    assert f"providers.main.instances[0].extra_body.{field}" in str(caught.value)
    assert "private" not in str(caught.value)


@pytest.mark.parametrize("budget", [64, 128])
def test_anthropic_partial_override_inherits_required_max_tokens(budget: int) -> None:
    data = {
        "providers": {
            "primary": {
                "type": "llm",
                "instances": [
                    {
                        "name": "web",
                        "interface": "web",
                        "protocol": "anthropic",
                        "endpoint": "messages",
                        "enabled": True,
                        "model": "same",
                        "extra_body": {
                            "max_tokens": budget,
                            "vendor": {"keep": [budget], "level": 1},
                        },
                    }
                ],
                "credentials": [{"api_url": "https://example.test", "api_key_env": "LLM_KEY"}],
            }
        },
    }
    resolved = resolve_with_postprocessor(data, {"LLM_KEY": "test"})
    provider = resolved.providers[0]
    (instance,) = provider.instances
    item = instance.invocation
    assert isinstance(item, LLMInvocation)
    assert instance.protocol == "anthropic" and instance.endpoint == "messages"
    assert not item.options_supplied
    prepared = prepare_llm_invocation(
        item, instance.protocol, instance.endpoint, {"vendor": {"level": 0}}
    )
    assert prepared.extra_body == {
        "max_tokens": budget,
        "vendor": {"keep": [budget], "level": 0},
    }
    assert prepared.options_supplied is True
    updated = prepare_llm_invocation(item, instance.protocol, instance.endpoint, {"max_tokens": 32})
    assert updated.extra_body["max_tokens"] == 32
    assert item.extra_body == {"max_tokens": budget, "vendor": {"keep": [budget], "level": 1}}


@pytest.mark.parametrize("budget", [0, True, None, -1, 0.5, "64"])
def test_anthropic_rejects_invalid_override(budget: object) -> None:
    item = LLMInvocation("primary", "same", {"max_tokens": 64})
    with pytest.raises(OptionError, match="max_tokens"):
        prepare_llm_invocation(item, "anthropic", "messages", {"max_tokens": budget})


@pytest.mark.parametrize("body", [{}, {"max_tokens": 0}, {"max_tokens": True}])
def test_anthropic_override_cannot_repair_invalid_defaults(body: dict[str, object]) -> None:
    item = LLMInvocation("primary", "same", body)
    with pytest.raises(OptionError, match="max_tokens"):
        prepare_llm_invocation(item, "anthropic", "messages", {"max_tokens": 64})


@pytest.mark.parametrize(
    ("protocol", "endpoint", "fields"),
    [
        ("openai", "chat_completions", ("model", "messages")),
        (
            "openai",
            "responses",
            (
                "model",
                "input",
                "instructions",
                "conversation",
                "previous_response_id",
                "background_options",
            ),
        ),
        ("anthropic", "messages", ("model", "system", "messages")),
        (
            "gemini",
            "interactions",
            (
                "model",
                "input",
                "system_instruction",
                "previous_interaction_id",
                "continuation_token",
                "agent",
            ),
        ),
    ],
)
def test_protected_fields_rejected_even_when_equal(
    protocol: str, endpoint: str, fields: tuple[str, ...]
) -> None:
    item = LLMInvocation("primary", "same", {"max_tokens": 64})
    row = {
        "protocol": protocol,
        "endpoint": endpoint,
        "interface": "web",
        "name": "query",
        "enabled": True,
        "model": "same",
        "extra_body": {"max_tokens": 64},
    }
    table = {"type": "llm", "instances": [row]}
    (provider,) = declare({"providers": {"primary": table}})
    (instance,) = provider.instances
    fake = FakeLLMClient("primary")
    bound = BoundInstance(instance, pooled_test_llm(fake))
    for field in fields:
        with pytest.raises(OptionError):
            prepare_llm_invocation(item, protocol, endpoint, {field: "same"})
        entry = SearchEntry("query", {field: "same"})
        request = SearchRequest(question="q", providers={"primary": (entry,)})
        with pytest.raises(InputFailure) as caught:
            prepare_plan(request, {instance.key: bound})
        assert caught.value.code is ErrorCode.BAD_REQUEST
        assert not fake.text_calls and not fake.json_calls


@pytest.mark.parametrize(
    ("protocol", "endpoint", "fields"),
    [
        ("openai", "responses", ("stream", "store", "background")),
        ("anthropic", "messages", ("stream",)),
        ("gemini", "interactions", ("stream", "store", "background")),
    ],
)
def test_false_only_flags(protocol: str, endpoint: str, fields: tuple[str, ...]) -> None:
    item = LLMInvocation("primary", "same", {"max_tokens": 64})
    for field in fields:
        prepared = prepare_llm_invocation(item, protocol, endpoint, {field: False})
        assert prepared.extra_body[field] is False
        for value in (True, 0, None, "false"):
            with pytest.raises(OptionError):
                prepare_llm_invocation(item, protocol, endpoint, {field: value})


@pytest.mark.parametrize(
    ("protocol", "endpoint"),
    [
        ("openai", "chat_completions"),
        ("openai", "responses"),
        ("anthropic", "messages"),
        ("gemini", "interactions"),
    ],
)
def test_request_and_config_have_independent_validation_and_ownership(
    protocol: str, endpoint: str
) -> None:
    item = LLMInvocation(
        "primary",
        "same",
        {"max_tokens": 64, "vendor": {"credentials": "legacy", "model": ["configured"]}},
    )
    override: dict[str, object] = {"tools": [{"type": "web_search"}], "vendor": {"new": None}}
    first = prepare_llm_invocation(item, protocol, endpoint, override)
    second = prepare_llm_invocation(item, protocol, endpoint, override)
    vendor = first.extra_body["vendor"]
    tools = first.extra_body["tools"]
    assert isinstance(vendor, dict) and isinstance(tools, list)
    vendor["model"].append("changed")
    tools[0]["type"] = "changed"
    assert item.extra_body["vendor"] == {"credentials": "legacy", "model": ["configured"]}
    assert override == {"tools": [{"type": "web_search"}], "vendor": {"new": None}}
    assert second.extra_body == {
        "max_tokens": 64,
        "vendor": {"credentials": "legacy", "model": ["configured"], "new": None},
        "tools": [{"type": "web_search"}],
    }
    for invocation in (item, first, second):
        assert "extra_body" not in repr(invocation)
        assert "options_supplied" not in repr(invocation)
        assert "legacy" not in repr(invocation)
    invalid: list[dict[str, object]] = [
        {"vendor": {"credentials": "legacy"}},
        {"tools": [{"X-Api-Key": "marker"}]},
    ]
    for unsafe in invalid:
        with pytest.raises(OptionError) as error:
            prepare_llm_invocation(item, protocol, endpoint, unsafe)
        assert "marker" not in str(error.value)


@pytest.mark.parametrize(
    ("protocol", "endpoint", "defaults", "invalid"),
    [
        ("openai", "chat_completions", {}, {"model": "other", "messages": []}),
        (
            "openai",
            "responses",
            {"store": False},
            {"input": [], "instructions": "", "stream": 0, "store": True, "background": 1},
        ),
        (
            "anthropic",
            "messages",
            {"max_tokens": 1},
            {"system": "", "messages": [], "stream": True, "max_tokens": True},
        ),
        (
            "gemini",
            "interactions",
            {"background": False},
            {"agent": "", "input": [], "store": 0, "background": True, "stream": "false"},
        ),
    ],
)
def test_processing_instance_and_request_enforce_same_protocol(
    protocol: str, endpoint: str, defaults: dict[str, object], invalid: dict[str, object]
) -> None:
    row = {
        "protocol": protocol,
        "endpoint": endpoint,
        "name": "processing",
        "interface": "processing",
        "enabled": True,
        "model": "fixed",
        "extra_body": defaults,
    }
    table = {"type": "llm", "instances": [row]}
    data = {"providers": {"primary": table}}
    (provider,) = declare(data)
    item = provider.instances[0].invocation
    assert isinstance(item, LLMInvocation)
    assert prepare_llm_invocation(item, protocol, endpoint, {"temperature": 0}).model == "fixed"
    for field, value in {"model": "fixed", **invalid}.items():
        with pytest.raises(OptionError):
            prepare_llm_invocation(item, protocol, endpoint, {field: value})
        row.update(enabled=False, extra_body={**defaults, field: value})
        with pytest.raises(ConfigFailure) as caught:
            declare(data)
        assert f"providers.primary.instances[0].extra_body.{field}" in str(caught.value)


def test_native_depth_limit_applies_to_request_and_effective_body_only() -> None:
    deep: object = "leaf"
    for _ in range(32):
        deep = [deep]
    item = LLMInvocation("primary", "same", {"vendor": deep})
    args = ("openai", "chat_completions")
    untouched = prepare_llm_invocation(item, *args, {})
    assert untouched == item and untouched is not item
    assert untouched.extra_body["vendor"] is not deep
    assert untouched.options_supplied is False
    with pytest.raises(OptionError):
        prepare_llm_invocation(item, *args, {"temperature": 0})
    with pytest.raises(OptionError):
        prepare_llm_invocation(LLMInvocation("primary", "same"), *args, {"vendor": deep})
    replaced = prepare_llm_invocation(item, *args, {"vendor": []})
    assert replaced.extra_body == {"vendor": []}


@pytest.mark.parametrize("model", ["configured", "private-model", None])
def test_search_rejects_request_level_model_even_for_a_named_instance(model: str | None) -> None:
    with pytest.raises(InputFailure, match="instance") as caught:
        parse_search_request(
            {"question": "q", "providers": {"main": [{"instance": "lookup", "model": model}]}}
        )
    assert caught.value.code is ErrorCode.BAD_REQUEST
    assert "private-model" not in repr(caught.value)
    assert caught.value.__context__ is caught.value.__cause__ is None


def test_chat_reserved_defaults_are_revalidated_on_override() -> None:
    item = LLMInvocation("primary", "same", {"model": "other"})
    assert prepare_llm_invocation(item, "openai", "chat_completions", {}) == item
    with pytest.raises(OptionError):
        prepare_llm_invocation(item, "openai", "chat_completions", {"temperature": 0})


@pytest.mark.parametrize("override", [None, False, [], 0, ""])
def test_only_empty_object_counts_as_no_override(override: object) -> None:
    with pytest.raises(OptionError):
        prepare_llm_invocation(LLMInvocation("primary", "m"), "openai", "responses", override)


_WEB_SYSTEM = (
    "Find relevant web results. Return only repeated blocks in this exact "
    "restricted format:\n## Result\nURL: https://example.com/page\n"
    "Abstract: concise non-empty summary\n"
    "Do not use Markdown links or other result formats."
)


@pytest.mark.parametrize(
    ("protocol", "endpoint", "client_type", "tool"),
    [
        pytest.param(
            "openai",
            "chat_completions",
            OpenAIChatCompletionsClient,
            {"type": "function", "function": {"name": "lookup"}},
            id="chat",
        ),
        pytest.param(
            "openai", "responses", OpenAIResponsesClient, {"type": "web_search"}, id="responses"
        ),
        pytest.param(
            "anthropic",
            "messages",
            AnthropicMessagesClient,
            {"type": "web_search_20250305", "name": "web_search"},
            id="anthropic",
        ),
        pytest.param(
            "gemini",
            "interactions",
            GeminiInteractionsClient,
            {"type": "google_search"},
            id="gemini",
        ),
    ],
)
async def test_selected_instance_model_and_private_defaults_survive_protocol_retries(
    protocol: str, endpoint: str, client_type: type[ProtocolLLMClient], tool: dict[str, object]
) -> None:
    marker = "private-option/仅限上游"
    model = "configured/检索"
    extra: dict[str, object] = {"tools": [tool], "vendor": marker}
    if endpoint == "messages":
        extra["max_tokens"] = 64
    alias = {
        "type": "llm",
        "credentials": [{"api_url": "https://llm.test", "api_key_env": "LLM_KEY"}],
        "instances": [
            {
                "interface": "web",
                "protocol": protocol,
                "endpoint": endpoint,
                "name": "default",
                "enabled": True,
                "model": "configured",
                "extra_body": extra,
            },
            {
                "interface": "web",
                "protocol": protocol,
                "endpoint": endpoint,
                "name": "lookup",
                "enabled": True,
                "model": model,
                "extra_body": extra,
            },
        ],
    }
    resolved = resolve_with_postprocessor({"providers": {"main": alias}}, {"LLM_KEY": "fixture"})
    default, selected = resolved.providers[0].instances
    request = SearchRequest(question="what?", providers={"main": (SearchEntry("lookup"),)})
    user = {"role": "user", "content": "what?"}
    expected = {"model": model, **extra}
    block = {"type": "text", "text": marker}
    success: dict[str, object]
    if endpoint == "chat_completions":
        expected.update(messages=[{"role": "system", "content": _WEB_SYSTEM}, user])
        success = {"choices": [{"message": {"content": marker}}]}
    elif endpoint == "responses":
        expected.update(instructions=_WEB_SYSTEM, input="what?", store=False)
        message = {
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": marker}],
        }
        success = {"status": "completed", "output": [message]}
    elif endpoint == "messages":
        expected.update(system=_WEB_SYSTEM, messages=[user])
        success = {
            "type": "message",
            "role": "assistant",
            "stop_reason": "end_turn",
            "content": [block],
        }
    else:
        expected.update(system_instruction=_WEB_SYSTEM, input="what?", store=False)
        step = {"type": "model_output", "content": [block]}
        success = {"status": "completed", "steps": [step]}

    bodies: list[bytes] = []

    def respond(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content)
        if len(bodies) != 2:
            return httpx.Response(200, json={"error": {"code": marker, "message": marker}})
        return httpx.Response(200, json=success)

    logger, stream = structured_test_logger(f"tests.model.{endpoint}")
    policy = RetryPolicy(2, 0, 0, 1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        adapter = client_type(
            name="main",
            api_url="https://service.test",
            secret=SecretValue("fixture"),
            executor=HttpExecutor(http, policy, provider_name="main", logger=logger),
            retry_policy=policy,
            logger=logger,
        )
        pooled = pooled_test_llm(adapter)
        view = {instance.key: BoundInstance(instance, pooled) for instance in (default, selected)}
        (call,) = prepare_plan(request, view).require_calls()
        assert isinstance(call, LLMCall) and call.key == selected.key
        search = partial(
            llm_search_markdown,
            call.client,
            call.invocation,
            call.question,
            call.interface,
            logger=logger,
            monotonic=time.monotonic,
        )
        assert await search() == marker
        with pytest.raises(ProtocolFailure) as rejected:
            await search()
        failure = rejected.value
        assert failure.__cause__ is failure.__context__ is None
        assert marker not in repr((str(failure), failure.args, vars(failure)))
        assert failure.diagnostics["category"] == "provider_response"

    assert [json.loads(body) for body in bodies] == [expected] * 4
    assert len(set(bodies)) == 1
    assert call.invocation.model == model and not call.invocation.options_supplied
    assert call.invocation.private and call.invocation.search_prepared
    assert default.model == "configured" and selected.model == model
    assert marker not in repr(call) + repr(call.invocation) and model not in repr(call.invocation)
    logged = stream.getvalue()
    assert "private-option" not in logged
    assert logged.count("event=provider_retrying") == 2
    assert logged.count("request_body_preview=null") == 4
    assert logged.count("response_body_preview=null") == 4
    assert "extra_body_keys=tools" not in logged
    # Four protocol attempts, two retries and one successful completion.
    assert logged.count("extra_body_keys=-") == 7
