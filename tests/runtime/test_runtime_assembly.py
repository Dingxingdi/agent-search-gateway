import asyncio
import json
import logging
import tomllib
from collections.abc import Callable, Mapping
from contextlib import aclosing
from dataclasses import fields, replace
from functools import partial
from pathlib import Path
from time import monotonic
from unittest.mock import AsyncMock

import httpx
import pytest

from agent_search_gateway.academic.cached_resolver import CachedOAResolver
from agent_search_gateway.config.connections import ResolvedProvider, bind_connections
from agent_search_gateway.config.declarations import parse_declarations
from agent_search_gateway.config.references import resolve_fetch_order, resolve_processing_pools
from agent_search_gateway.config.resolve import ResolvedConfig, resolve_config
from agent_search_gateway.contracts.execution import (
    ChatMessage,
    LLMInvocation,
    LLMPair,
    PreparedLLMClient,
)
from agent_search_gateway.contracts.inputs import SearchInputs
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.requests import (
    FetchOverrides,
    SearchEntry,
    SearchRequest,
    URLFetchRequest,
    parse_fetch_request,
)
from agent_search_gateway.credentials.rate_limit import SelectionBudget
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ConfigFailure, ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.fetch.options import FetchPreflight
from agent_search_gateway.llm.prompts import (
    content_clean_messages,
    focus_summary_messages,
    judge_messages,
    llm_search_messages,
    safety_messages,
)
from agent_search_gateway.llm.stages import LLMStages, llm_search_markdown
from agent_search_gateway.providers.agent.runner import AntigravityRunner
from agent_search_gateway.providers.http import HttpExecutor, HttpStatusFailure
from agent_search_gateway.providers.llm.pooled import PooledLLMClient
from agent_search_gateway.providers.native.brightdata.request import (
    BrightDataFetch,
    BrightDataSearch,
)
from agent_search_gateway.providers.native.decodo.scrape import DecodoScrape
from agent_search_gateway.providers.native.decodo.search import DecodoSearch
from agent_search_gateway.providers.native.jina.reader import JinaReaderAdapter
from agent_search_gateway.providers.native.parallel.search import ParallelSearch
from agent_search_gateway.providers.native.pooled import (
    PooledAcademicProvider,
    PooledOAResolver,
    PooledWebProvider,
)
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.providers.native.yuanbao.search_pro import YuanbaoAdapter
from agent_search_gateway.providers.native.zenrows.fetch import ZenRowsFetch, ZenRowsSearch
from agent_search_gateway.providers.native.zhihu.zhihu_search import ZhihuSearch
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.runtime.bindings import bind_processing, build_bindings
from agent_search_gateway.runtime.resources import HTTPPoolBuilder
from agent_search_gateway.search.plan import AcademicCall, LLMCall, prepare_plan
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.url_normalization import normalize_url
from tests.runtime.conftest import configured_capacity, only_member, openalex_response
from tests.support.academic_diagnostics import event_fields
from tests.support.agent_cli import write_fake_cli
from tests.support.alphaxiv import read_call, tool_response
from tests.support.http import llm_text_response
from tests.support.instance_config import (
    PROCESSOR_TOML,
    PUBLIC_POOL_TOML,
    runtime_config,
    runtime_environment,
    unused_web,
)
from tests.support.instance_gateway import CountingAsyncClient, example_runtime
from tests.support.logging import structured_test_logger
from tests.support.provider_option_cases import CASES, PARALLEL_EXAMPLE_FETCH
from tests.support.search_markdown import web_markdown
from tests.support.unified_quotas import (
    MIGRATION_ENV,
    QuotaClock,
    QuotaTraffic,
    migration_example,
    quota_runtime,
)


async def test_runtime_binds_ten_instances_without_any_upstream_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spawn = AsyncMock(side_effect=AssertionError("unexpected Agent launch"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    requests: list[httpx.Request] = []

    def reject(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise AssertionError("unexpected upstream request")

    async with example_runtime(tmp_path, reject) as runtime:
        views = runtime.bindings
        expected = (
            InstanceKey("tavily", "fast"),
            InstanceKey("tavily", "deep"),
            InstanceKey("tavily", "basic"),
            InstanceKey("tavily", "advanced"),
            InstanceKey("valyu", "general"),
            InstanceKey("valyu", "papers"),
            InstanceKey("jina", "reader"),
            InstanceKey("openai_main", "papers"),
            InstanceKey("openai_main", "processor"),
            InstanceKey("antigravity", "general"),
        )
        assert tuple(views.directory) == expected
        assert tuple(views.search_view) == tuple(expected[i] for i in (0, 1, 4, 5, 7, 9))
        assert tuple(views.fetch_view) == tuple(expected[i] for i in (2, 6, 3))
        assert views.directory[expected[8]].resolved.interface == "processing"
        assert views.directory[expected[8]].target is views.directory[expected[7]].target
        assert len(runtime.public_providers) == 5
        assert (
            tuple(
                InstanceKey(provider.name, item.name)
                for provider in runtime.public_providers
                for item in provider.instances
            )
            == expected[:8] + expected[9:]
        )
    assert not requests
    spawn.assert_not_called()


async def test_runtime_selects_one_search_and_processes_ordered_fetch_fallbacks(
    tmp_path: Path,
) -> None:
    url = "https://example.org/article"
    requests: list[httpx.Request] = []
    replies = iter(['{"ok":false}', '{"ok":false}', '{"ok":true}', "clean body", '{"ok":true}'])

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "openai.test":
            return llm_text_response(request, next(replies))
        if request.url.host == "jina.test":
            return httpx.Response(200, text="second body")
        if request.url.path == "/search":
            return httpx.Response(200, json={"results": [{"url": url, "content": "snippet"}]})
        return httpx.Response(200, json={"results": [{"url": url, "raw_content": "article"}]})

    question = "Which studies evaluate retrieval?"
    async with example_runtime(tmp_path, respond) as runtime:
        for index, entry in enumerate(
            (
                SearchEntry("deep", {"max_results": 5}),
                SearchEntry("fast"),
                SearchEntry("deep"),
            )
        ):
            search = SearchRequest(question=question, providers={"tavily": (entry,)})
            assert runtime.option_privacy.is_private(search)
            path = await runtime.search_orchestrator.search(search, request_id=f"{index:08d}")
            assert json.loads(Path(path).read_text()) == {
                "type": "web",
                "url": url,
                "abstract": "snippet",
            }
        assert [json.loads(request.content) for request in requests] == [
            {"query": question, "search_depth": "advanced", "max_results": 5},
            {"query": question, "search_depth": "basic"},
            {"query": question, "search_depth": "advanced"},
        ]
        assert runtime.store.get(normalize_url(url)) is not None
        fetch = parse_fetch_request(
            {
                "url": url,
                "focus": None,
                "options": {
                    "tavily": {
                        "extra_body": {"format": "markdown"},
                        "instances": {"advanced": {"extra_body": {"format": "text"}}},
                    }
                },
            }
        )
        assert runtime.option_privacy.is_private(fetch)
        assert await runtime.fetch_orchestrator.url_fetch(fetch) == "clean body"
        assert await runtime.fetch_orchestrator.url_fetch(URLFetchRequest(url)) == "clean body"
    assert [(r.url.host, r.url.path) for r in requests[:3]] == [("tavily.test", "/search")] * 3
    assert [r.url.host for r in requests[3:]] == [
        "tavily.test",
        "openai.test",
        "jina.test",
        "openai.test",
        "tavily.test",
        "openai.test",
        "openai.test",
        "openai.test",
    ]
    assert json.loads(requests[3].content) == {
        "urls": [url],
        "extract_depth": "basic",
        "format": "markdown",
    }
    assert requests[5].method == "POST" and json.loads(requests[5].content) == {"url": url}
    assert json.loads(requests[7].content) == {
        "urls": [url],
        "extract_depth": "advanced",
        "format": "text",
    }
    assert [json.loads(r.content)["model"] for r in requests if r.url.host == "openai.test"] == [
        "local_model"
    ] * 5


@pytest.mark.parametrize(
    "protocol,endpoint,path",
    [
        ("openai", "chat_completions", "/v1/chat/completions"),
        ("openai", "responses", "/v1/responses"),
        ("anthropic", "messages", "/v1/messages"),
        ("gemini", "interactions", "/v1beta/interactions"),
    ],
)
async def test_processing_binds_protocol_without_probing(
    protocol: str, endpoint: str, path: str
) -> None:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    local = data["providers"]["local"]
    local["instances"].append(unused_web())
    local["instances"][0].update(protocol=protocol, endpoint=endpoint)
    if protocol == "anthropic":
        local["instances"][0]["extra_body"] = {"max_tokens": 64}
    config = resolve_config(data, builtin_definitions(), {"POST_KEY": "synthetic"})
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(401)

    async with aclosing(
        await build_bindings(config, http_client_factory=partial(CountingAsyncClient, respond))
    ) as views:
        key = InstanceKey("local", "A")
        public = InstanceKey("local", "unused-web")
        assert tuple(views.directory) == (key, public)
        assert tuple(views.search_view) == (public,)
        assert not views.fetch_view and not requests
        bound = views.directory[key]
        assert (bound.resolved.protocol, bound.resolved.endpoint) == (protocol, endpoint)
        assert isinstance(bound.target, PooledLLMClient)
        invocation = bound.resolved.invocation
        assert isinstance(invocation, LLMInvocation)
        with pytest.raises(HttpStatusFailure) as error:
            await bound.target.complete_text(invocation, [{"role": "user", "content": "q"}])
        assert error.value.code == ErrorCode.ALL_PROVIDERS_FAILED and error.value.status_code == 401
        assert [request.url.path for request in requests] == [path]


async def test_bound_instance_owns_the_only_protocol_pair(monkeypatch: pytest.MonkeyPatch) -> None:
    search = {
        "name": "find",
        "interface": "web",
        "model": "finder",
        "protocol": "openai",
        "endpoint": "responses",
        "extra_body": {"temperature": 0.1},
    }
    fetch = {
        "name": "read",
        "interface": "fetch",
        "model": "reader",
        "protocol": "anthropic",
        "endpoint": "messages",
        "extra_body": {"max_tokens": 128},
    }
    process = {**search, "name": "clean", "interface": "processing", "model": "cleaner"}
    data = {
        "providers": {
            "local": {
                "type": "llm",
                "instances": [search, fetch, process],
                "credentials": [{"api_url": "https://local.test", "api_key_env": "POST_KEY"}],
            }
        },
        "fetch_llm": {"providers": [{"provider": "local", "instance": "clean"}]},
    }
    declarations = parse_declarations(data, {})
    config = ResolvedConfig(
        providers=bind_connections(data, declarations, {}, {"POST_KEY": "synthetic"}),
        fetch_order=resolve_fetch_order(data, declarations, {}),
        fetch_llm=resolve_processing_pools(data, declarations),
        retry=RetryPolicy(1, 0, 0, 1),
    )
    clients: list[CountingAsyncClient] = []
    sends: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sends.append((request.url.path, json.loads(request.content)["model"]))
        return llm_text_response(request, "## Content\nbody")

    def factory(**kwargs: object) -> CountingAsyncClient:
        clients.append(CountingAsyncClient(respond))
        return clients[-1]

    build_llm = HTTPPoolBuilder.build_llm

    async def missing_fetch(
        builder: HTTPPoolBuilder, provider: ResolvedProvider, request_body_bytes: int
    ) -> Mapping[LLMPair, PooledLLMClient]:
        adapters = dict(await build_llm(builder, provider, request_body_bytes))
        del adapters[("anthropic", "messages")]
        return adapters

    with monkeypatch.context() as patch:
        patch.setattr(HTTPPoolBuilder, "build_llm", missing_fetch)
        with pytest.raises(ConfigFailure, match="Missing LLM adapter"):
            await build_bindings(config, http_client_factory=factory)
    assert len(clients) == 1 and clients[0].is_closed and clients[0].close_calls == 1
    assert not sends

    async with aclosing(await build_bindings(config, http_client_factory=factory)) as views:
        assert len(clients) == 2 and not sends
        [find] = views.search_view.values()
        [read] = views.fetch_view.values()
        assert {field.name for field in fields(find)} == {"resolved", "target"}
        for provider in (*declarations, *config.providers):
            assert {"protocol", "api_endpoint"}.isdisjoint(field.name for field in fields(provider))
        assert find.target is views.directory[InstanceKey("local", "clean")].target
        assert find.target is not read.target

        request = SearchRequest(
            question="q", providers={"local": (SearchEntry("find", {"temperature": 0.5}),)}
        )
        [call] = prepare_plan(request, views.search_view).require_calls()
        assert isinstance(call, LLMCall)
        assert call.invocation.extra_body == {"temperature": 0.5}
        assert find.resolved.defaults == {"temperature": 0.1}
        await call.client.complete_text(call.invocation, llm_search_messages("q"))
        url = normalize_url("https://example.test/")
        preflight = FetchPreflight(views.fetch_view)
        with pytest.raises(InputFailure):
            preflight.prepare_fetch_options(
                {"local": FetchOverrides(extra_body={"system": "x"})}, url=url
            )
        options = preflight.prepare_fetch_options({}, url=url)[read.resolved.key]
        assert options.values == {"max_tokens": 128}
        await read.fetch_provider().fetch(url, effective_options=options)
        scheduler = bind_processing(views.directory, config.fetch_llm, request_timeout_seconds=1)
        await LLMStages(fetch_scheduler=scheduler).content_clean("body")
        assert sends == [
            ("/v1/responses", "finder"),
            ("/v1/messages", "reader"),
            ("/v1/responses", "cleaner"),
        ]
    assert clients[1].is_closed and clients[1].close_calls == 1


async def test_llm_instances_share_members_across_search_fetch_and_processing() -> None:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    local = data["providers"]["local"]
    local["instances"][0]["endpoint"] = "chat_completions"
    local["credentials"] = [
        {"api_url": f"https://member{i}.test", "api_key_env": f"KEY{i}"} for i in range(2)
    ]
    local["instances"].extend(
        [
            {
                "protocol": "openai",
                "endpoint": "chat_completions",
                "interface": "web",
                "name": "cold",
                "enabled": True,
                "model": "same",
                "extra_body": {"temperature": 0},
            },
            {
                "protocol": "openai",
                "endpoint": "chat_completions",
                "interface": "web",
                "name": "warm",
                "enabled": True,
                "model": "same",
                "extra_body": {"temperature": 1},
            },
            {
                "protocol": "openai",
                "endpoint": "chat_completions",
                "name": "fetch",
                "interface": "fetch",
                "enabled": True,
                "model": "reader",
            },
            {
                "protocol": "openai",
                "endpoint": "chat_completions",
                "interface": "web",
                "name": "off",
                "enabled": False,
            },
        ]
    )
    data["input_limits"] = {"llm_request_body_bytes": 4096}
    config = resolve_config(data, builtin_definitions(), {"KEY0": "first", "KEY1": "second"})
    clients: list[CountingAsyncClient] = []
    sends: list[tuple[str, str, int | None]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert len(request.content) <= 4096
        body = json.loads(request.content)
        sends.append((request.url.host, body["model"], body.get("temperature")))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    def factory(**kwargs: object) -> CountingAsyncClient:
        clients.append(CountingAsyncClient(respond))
        return clients[-1]

    async with aclosing(await build_bindings(config, http_client_factory=factory)) as views:
        keys = tuple(InstanceKey("local", name) for name in ("A", "cold", "warm", "fetch"))
        assert tuple(views.directory) == keys
        assert tuple(views.search_view) == keys[1:3] and tuple(views.fetch_view) == keys[3:]
        assert len(clients) == 2 and not sends
        client = views.directory[keys[0]].target
        assert isinstance(client, PooledLLMClient)
        for key in (keys[1], keys[2], keys[3], keys[0]):
            bound = views.directory[key]
            assert bound.target is client
            invocation = bound.resolved.invocation
            assert isinstance(invocation, LLMInvocation)
            assert invocation is not bound.resolved.invocation
            assert await client.complete_text(invocation, judge_messages("界" * 4096)) == "ok"
    assert sends == [
        ("member0.test", "same", 0),
        ("member1.test", "same", 1),
        ("member0.test", "reader", None),
        ("member1.test", "same", None),
    ]
    assert [client.close_calls for client in clients] == [1, 1]


@pytest.mark.parametrize(
    "build_messages",
    [
        content_clean_messages,
        judge_messages,
        safety_messages,
        partial(focus_summary_messages, focus="完整🙂 focus"),
        llm_search_messages,
    ],
)
async def test_runtime_llm_caps_each_stage_request(
    tmp_path: Path, build_messages: Callable[[str], tuple[ChatMessage, ...]]
) -> None:
    cap = 1400
    raw = runtime_config()
    raw["input_limits"] = {"llm_request_body_bytes": cap}
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    registry = builtin_definitions()
    runtime = await Runtime.build(
        resolve_config(raw, registry, runtime_environment()),
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    body = "HEAD" + "前🙂" * 2000 + "OMITTED" + "后" * 2000 + "TAIL"
    messages = build_messages(body)
    instruction, separator, _ = messages[1]["content"].partition(body)
    assert separator
    try:
        for key, bound in runtime.bindings.directory.items():
            client = bound.target
            if not isinstance(client, PooledLLMClient):
                continue
            name = key.provider
            await client.complete_text(LLMInvocation(name, "model", {"temperature": 0.2}), messages)
    finally:
        await runtime.aclose()

    assert len(requests) == 2
    for request in requests:
        sent_bytes = len(request.content)
        assert sent_bytes <= cap
        payload = json.loads(request.content)
        assert set(payload) == {"model", "messages", "temperature"}
        system, user = payload["messages"]
        assert system == messages[0]
        assert set(user) == {"role", "content"} and user["role"] == "user"
        assert user["content"].startswith(instruction + "HEAD")
        assert user["content"].endswith("TAIL")
        assert "[... truncated ...]" in user["content"]
        assert "OMITTED" not in user["content"]


async def test_physical_llm_client_prepares_chat_request(tmp_path: Path) -> None:
    def assert_request_bytes(client: PreparedLLMClient) -> None:
        invocation = LLMInvocation("primary", "model", {"temperature": 0.2})
        prepared = client.prepare_request(invocation, [{"role": "user", "content": "你好"}])
        expected = httpx.Request(
            "POST",
            "https://llm-primary.example.test/v1/chat/completions",
            json={
                "model": "model",
                "messages": [{"role": "user", "content": "你好"}],
                "temperature": 0.2,
            },
        )
        assert prepared.content == expected.content

    runtime = await Runtime.build(
        resolve_config(runtime_config(), builtin_definitions(), runtime_environment()),
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: CountingAsyncClient(),
    )
    try:
        client = runtime.bindings.directory[InstanceKey("primary", "processing")].target
        assert isinstance(client, PooledLLMClient)
        first = await client.try_reserve()
        assert first is not None
        async with first.consume() as member:
            assert_request_bytes(member.adapter[("openai", "chat_completions")])
    finally:
        await runtime.aclose()


async def test_url_fetch_judge_rate_timeout_on_retry_and_pool_selection(tmp_path: Path) -> None:
    raw = runtime_config(
        {
            "jina": {
                "instances": [
                    {"name": "reader", "interface": "fetch", "endpoint": "reader", "enabled": True}
                ],
                "credentials": [{"api_url": "https://jina.test"}],
            }
        }
    )
    llm = raw["providers"]
    assert isinstance(llm, dict)
    llm["primary"]["credentials"][0]["min_interval_seconds"] = 3600
    raw["retry"] = {"max_attempts": 2, "base_delay_seconds": 0.001, "request_timeout_seconds": 0.03}
    sends: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host == "jina.test":
            sends.append("fetch")
            return httpx.Response(200, text="Article body")
        assert request.url.path == "/v1/chat/completions"
        sends.append("judge")
        return httpx.Response(503)

    registry = builtin_definitions()
    runtime = await Runtime.build(
        resolve_config(raw, registry, runtime_environment()),
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    target = normalize_url("https://example.test/article")
    runtime.store.admit(target, "Abstract")
    errors = []
    try:
        for _ in range(2):
            with pytest.raises(ExecutionFailure) as caught:
                await runtime.fetch_orchestrator.url_fetch(URLFetchRequest(target))
            errors.append((caught.value.code, caught.value.reason))
    finally:
        await runtime.aclose()

    assert sends == ["fetch", "judge", "fetch"]
    assert errors == [(ErrorCode.LLM_STAGE_FAILED, "rate_limit_wait_timeout")] * 2


async def test_runtime_search_and_fetch_share_one_rate_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = QuotaClock(monkeypatch)
    raw = runtime_config()
    web = raw["providers"]
    assert isinstance(web, dict)
    web["tavily"]["credentials"][0]["rate_limits"] = [{"requests": 1, "period_seconds": 1}]
    target = normalize_url("https://example.test/paper")
    sends: list[tuple[str, float]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        sends.append((path, clock.now))
        if path == "/extract":
            return httpx.Response(
                200, json={"results": [{"url": str(target), "raw_content": "ok"}]}
            )
        return httpx.Response(200, json={"results": [], "web": {"results": []}})

    registry = builtin_definitions()
    runtime = await Runtime.build(
        resolve_config(raw, registry, runtime_environment()),
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        tavily = runtime.bindings.search_view[InstanceKey("tavily", "search")].target
        brave = runtime.bindings.search_view[InstanceKey("brave", "web_search")].target
        assert isinstance(tavily, PooledWebProvider) and isinstance(brave, PooledWebProvider)
        extract = runtime.bindings.fetch_view[InstanceKey("tavily", "extract")].fetch_provider()
        assert await tavily.search("query") == []
        fetch = asyncio.create_task(extract.fetch(target))
        try:
            await asyncio.wait_for(clock.wait_until_sleeping(1), 1)
            assert await brave.search("query") == []
            assert sends == [("/search", 0), ("/res/v1/web/search", 0)]
            await clock.advance_to(1)
            assert (await asyncio.wait_for(fetch, 1)).raw_content == "ok"
            assert sends[-1] == ("/extract", 1)
        finally:
            fetch.cancel()
            await asyncio.gather(fetch, return_exceptions=True)
    finally:
        await runtime.aclose()


@pytest.mark.parametrize(
    ("second_key", "b_time"),
    [
        pytest.param("shared", 10, id="equal"),
        pytest.param("other", 2, id="different"),
        pytest.param("Shared", 2, id="case-sensitive"),
    ],
)
async def test_separate_env_names_with_equal_keys_share_physical_sends(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    second_key: str,
    b_time: int,
) -> None:
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway.credentials.pool")
    clock = QuotaClock(monkeypatch)
    env = {"KEY_A": "shared", "KEY_B": second_key, "KEY_C": "independent"}
    traffic = QuotaTraffic(clock)
    async with (
        traffic.runtime(tmp_path, env) as runtime,
        asyncio.timeout(3),
        asyncio.TaskGroup() as tasks,
    ):
        views = runtime.bindings.search_view
        a = views[InstanceKey("deepseek", "web")].target
        b = views[InstanceKey("deepseek_llm", "web")].target
        c = views[InstanceKey("valyu", "web")].target
        assert isinstance(a, PooledWebProvider) and isinstance(c, PooledWebProvider)
        assert isinstance(b, PooledLLMClient)
        assert traffic.proxy == [True, False, True]
        search = tasks.create_task(a.search("topic"))
        await clock.wait_until_sleeping(1)
        assert configured_capacity(a).in_use == 1
        assert configured_capacity(b).in_use == (1 if b_time == 10 else 0)
        await clock.advance_to(1)
        assert await search == []

        await clock.advance_to(2)
        completion = tasks.create_task(b.complete_text(LLMInvocation("deepseek_llm", "model"), []))
        assert await c.search("topic") == []
        if b_time == 10:
            await clock.wait_until_sleeping(10)
            await clock.advance_to(9)
            assert not completion.done() and not traffic.times["B"]
            await clock.advance_to(10)
        assert await completion == "ok"

        selected = event_fields(caplog.records, "credential_selected")
        assert sorted(str(call["provider"]) for call in selected) == [
            "deepseek",
            "deepseek_llm",
            "valyu",
        ]
        assert traffic.times == {"A": [0, 1], "B": [b_time], "C": [2]}
        await clock.advance_to(11)
        assert await a.search("next") == []
        assert traffic.times["A"] == [0, 1, 11]


async def test_rebuilt_runtime_with_new_key_leaves_old_shared_cooldown_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = QuotaClock(monkeypatch)
    env = {"KEY_A": "shared", "KEY_B": "shared", "KEY_C": "independent"}
    original = QuotaTraffic(clock, cooldown=True)
    invocation = LLMInvocation("deepseek_llm", "model")
    async with (
        original.runtime(tmp_path, env) as old,
        asyncio.timeout(3),
        asyncio.TaskGroup() as tasks,
    ):
        views = old.bindings.search_view
        a = views[InstanceKey("deepseek", "web")].target
        llm_key = InstanceKey("deepseek_llm", "web")
        b = views[llm_key].target
        c = views[InstanceKey("valyu", "web")].target
        assert isinstance(a, PooledWebProvider) and isinstance(c, PooledWebProvider)
        assert isinstance(b, PooledLLMClient)
        await clock.advance_to(99)

        async def exhaust() -> None:
            with pytest.raises(ExecutionFailure):
                await a.search("topic")

        search = tasks.create_task(exhaust())
        await clock.wait_until_sleeping(100)
        await clock.advance_to(100)
        await search
        assert original.times["A"] == [99, 100]

        await clock.advance_to(101)
        env["KEY_B"] = "replacement"
        rebuilt = QuotaTraffic(clock)
        async with rebuilt.runtime(tmp_path, env) as new:
            fresh = new.bindings.search_view[llm_key].target
            assert isinstance(fresh, PooledLLMClient)
            assert await fresh.complete_text(invocation, []) == "ok"
            assert rebuilt.times["B"] == [101]
        pending = tasks.create_task(b.complete_text(invocation, []))
        await clock.wait_until_sleeping(120)
        assert await c.search("other") == []
        await clock.advance_to(119)
        assert not original.times["B"]
        await clock.advance_to(120)
        assert await pending == "ok"
        assert original.times == {"A": [99, 100], "B": [120], "C": [101]}


async def test_duplicate_members_rotate_without_resetting_search_fetch_or_stage_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    toml = """
    [providers.chat]
    type = "llm"
    credential_strategy = "round_robin"
    [[providers.chat.instances]]
    name = "web"
    interface = "web"
    protocol = "openai"
    endpoint = "chat_completions"
    enabled = true
    model = "search"

    [[providers.chat.instances]]
    name = "fetch"
    interface = "fetch"
    protocol = "openai"
    endpoint = "chat_completions"
    enabled = true
    model = "fetch"

    [[providers.chat.instances]]
    name = "processing"
    interface = "processing"
    protocol = "openai"
    endpoint = "chat_completions"
    enabled = true
    model = "clean"

    [[providers.chat.credentials]]
    api_url = "https://first.test"
    api_key_env = "ONE"
    rate_limits = [{ requests = 1, period_seconds = 1 }]
    [[providers.chat.credentials]]
    api_url = "https://second.test"
    api_key_env = "TWO"
    rate_limits = [{ requests = 1, period_seconds = 1 }]

    [fetch_llm]
    providers = [{ provider = "chat", instance = "processing" }]
    """
    env = {"ONE": "shared", "TWO": "shared"}
    clock = QuotaClock(monkeypatch)
    sends: list[tuple[str, str, float]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization") != "Bearer shared":
            raise AssertionError("Unexpected chat authentication")
        model = json.loads(request.content)["model"]
        sends.append((request.url.host, model, clock.now))
        if len(sends) == 1:
            return httpx.Response(401, json={})
        content = {"search": web_markdown(), "fetch": "## Content\nbody", "clean": "done"}[model]
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    def factory(**_: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    async def roles(runtime: Runtime) -> None:
        result = await runtime.search_orchestrator.search(
            SearchRequest(question="topic"), request_id="11223344"
        )
        assert Path(result).is_file()
        url = normalize_url("https://example.test/article")
        fetch = runtime.bindings.fetch_view[InstanceKey("chat", "fetch")].fetch_provider()
        assert (await fetch.fetch(url)).raw_content == "body"
        assert await runtime.fetch_orchestrator._stages.content_clean("body") == "done"
        assert await runtime.fetch_orchestrator._stages.content_clean("again") == "done"

    async with asyncio.timeout(3):
        async with (
            quota_runtime(tmp_path, toml, env, factory) as runtime,
            asyncio.TaskGroup() as tg,
        ):
            tg.create_task(roles(runtime))
            for deadline in (1, 2, 3, 4):
                await clock.wait_until_sleeping(deadline)
                await clock.advance_to(deadline)
        async with quota_runtime(tmp_path, toml, env, factory) as rebuilt:
            assert await rebuilt.fetch_orchestrator._stages.content_clean("fresh") == "done"
    assert sends == [
        ("first.test", "search", 0),
        ("second.test", "search", 1),
        ("first.test", "fetch", 2),
        ("second.test", "clean", 3),
        ("first.test", "clean", 4),
        ("first.test", "clean", 4),
    ]


async def test_alphaxiv_two_tools_spend_two_permits_with_independent_leases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    toml = """
    [providers.alphaxiv]
        instances = [
            {name="discover_papers",interface="academic",endpoint="discover_papers",enabled=true,extra_body.difficulty=5},
            {name="lookup_paper",interface="academic",endpoint="lookup_paper",enabled=true},
            {name="get_paper_content",interface="fetch",endpoint="get_paper_content",enabled=true},
        ]
    [[providers.alphaxiv.credentials]]
    api_url = "https://paper.test/mcp"
    api_key_env = "PAPER"
    max_concurrency = 1
    rate_limits = [{ requests = 1, period_seconds = 1 }]

    [providers.chat]
    type = "llm"
    credentials = [{ api_url = "https://chat.test", api_key_env = "CHAT" }]
    [[providers.chat.instances]]
    name = "processing"
    interface = "processing"
    protocol = "openai"
    endpoint = "chat_completions"
    enabled = true
    model = "model"

    [fetch_llm]
    providers = [{ provider = "chat", instance = "processing" }]
    """
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway.credentials.pool")
    clock = QuotaClock(monkeypatch)
    env = {"PAPER": "academic", "CHAT": "independent"}
    sends: list[tuple[str, float]] = []
    lookup = asyncio.Event()
    release = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization") != "Bearer academic":
            raise AssertionError("Unexpected alphaXiv authentication")
        call = read_call(request)
        sends.append((call.name, clock.now))
        if call.name == "lookup_paper":
            assert call.arguments == {"query": "topic"}
            lookup.set()
            await release.wait()
            return httpx.Response(400, json={})
        assert call.arguments == {"keywords": ["topic"], "question": "why?", "difficulty": 5}
        return tool_response(
            request,
            "[ID=1] **Paper** (https://www.alphaxiv.org/abs/2401.12345). Published 2024-01-01",
        )

    def factory(**_: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    async with (
        quota_runtime(tmp_path, toml, env, factory) as runtime,
        asyncio.timeout(3),
        asyncio.TaskGroup() as tasks,
    ):
        plan = prepare_plan(
            SearchRequest(keywords=("topic",), question="why?"), runtime.bindings.search_view
        )
        discover, second = plan.require_calls()
        assert isinstance(discover, AcademicCall) and isinstance(second, AcademicCall)
        assert discover.key == InstanceKey("alphaxiv", "discover_papers")
        assert second.key == InstanceKey("alphaxiv", "lookup_paper")
        fetch = runtime.bindings.fetch_view[
            InstanceKey("alphaxiv", "get_paper_content")
        ].fetch_provider()
        gate = configured_capacity(discover.provider)
        assert gate is configured_capacity(second.provider) is configured_capacity(fetch)
        papers = await discover.provider.search(
            discover.binding.query, effective_options=discover.binding.options
        )
        assert [paper.title for paper in papers] == ["Paper"]
        assert gate.in_use == 0

        async def rejected_lookup() -> None:
            with pytest.raises(HttpStatusFailure) as caught:
                await second.provider.search(
                    second.binding.query, effective_options=second.binding.options
                )
            assert caught.value.status_code == 400
            assert caught.value.code == ErrorCode.ALL_PROVIDERS_FAILED

        pending = tasks.create_task(rejected_lookup())
        await clock.wait_until_sleeping(1)
        assert len(event_fields(caplog.records, "credential_selected")) == 1
        await clock.advance_to(1)
        await lookup.wait()
        await clock.advance_to(2)
        assert len(event_fields(caplog.records, "credential_selected")) == 2
        assert gate.in_use == 1
        assert await fetch.try_reserve_fetch() is None
        release.set()
        await pending
        assert sends == [("discover_papers", 0), ("lookup_paper", 1)]
        assert gate.in_use == 0 and gate.max_observed_in_use == 1
        reservation = await fetch.try_reserve_fetch()
        assert reservation is not None
        await reservation.release()


async def test_runtime_exhausted_web_rate_allows_separate_llm_and_agent(tmp_path: Path) -> None:
    raw = runtime_config()
    providers = raw["providers"]
    assert isinstance(providers, dict)
    providers["tavily"]["credentials"][0]["min_interval_seconds"] = 3600
    providers["tavily_llm"] = providers.pop("primary")
    raw["fetch_llm"] = {"providers": [{"provider": "tavily_llm", "instance": "processing"}]}
    command = write_fake_cli(
        tmp_path,
        f'print(json.dumps({{"status": "SUCCESS", "response": {web_markdown()!r}}}))',
    )
    providers.update(
        {
            "antigravity": {
                "credentials": [{"command": str(command)}],
                "instances": [{"interface": "web", "name": "web", "enabled": True}],
            }
        }
    )
    registry = builtin_definitions()

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search":
            return httpx.Response(200, json={"results": []})
        assert request.url.path == "/v1/chat/completions"
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    runtime = await Runtime.build(
        resolve_config(raw, registry, runtime_environment()),
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        tavily = runtime.bindings.search_view[InstanceKey("tavily", "search")].target
        client = runtime.bindings.directory[InstanceKey("tavily_llm", "processing")].target
        assert isinstance(tavily, PooledWebProvider)
        assert isinstance(client, PooledLLMClient)
        await tavily.search("query")
        async with asyncio.timeout(3):
            assert await client.complete_text(LLMInvocation("tavily_llm", "m"), []) == "ok"
            result = await runtime.search_orchestrator.search(
                SearchRequest(question="q", providers={"antigravity": (SearchEntry("web"),)}),
                request_id="11111111",
            )
            assert Path(result).is_file()
        gate = only_member(tavily).rate
        assert gate is not None and gate.next_available_in_seconds() > 0
    finally:
        await runtime.aclose()


def test_native_registry_web_and_fetch_capabilities() -> None:
    registry = builtin_definitions()
    assert [
        (
            name,
            any("web" in endpoint.bindings for endpoint in item.endpoints.values()),
            any("fetch" in endpoint.bindings for endpoint in item.endpoints.values()),
        )
        for name, item in registry.items()
    ] == [
        ("tavily", True, True),
        ("zhihu", True, False),
        ("baiduqianfan", True, False),
        ("alphaxiv", False, True),
        ("valyu", True, True),
        ("brightdata", True, True),
        ("zenrows", True, True),
        ("linkup", True, True),
        ("parallel", True, True),
        ("tinyfish", True, True),
        ("youcom", True, True),
        ("deepseek", True, True),
        ("apify", True, True),
        ("arxiv", False, False),
        ("semantic_scholar", False, False),
        ("openalex", False, False),
        ("dblp", False, False),
        ("crossref", False, False),
        ("core", False, False),
        ("unpaywall", False, False),
        ("firecrawl", True, True),
        ("exa", True, True),
        ("anysearch", True, False),
        ("brave", True, False),
        ("epochal", True, True),
        ("decodo", True, True),
        ("scrape_do", True, True),
        ("scraperapi", True, True),
        ("scrapingant", False, True),
        ("scrapingdog", True, True),
        ("scrapegraphai", True, True),
        ("serpapi", True, False),
        ("jina", False, True),
        ("context_dev", True, True),
        ("doubao", True, True),
        ("keenable", True, True),
        ("langsearch", True, False),
        ("nimble", True, True),
        ("open_websearch", True, True),
        ("yuanbao", True, False),
    ]
    parallel_registration = registry.get("parallel")
    assert parallel_registration is not None
    assert parallel_registration.allowed_config_keys == {"api_url"}


async def test_runtime_assembly_builds_enabled_adapters_with_shared_quotas_and_closes_clients(
    tmp_path: Path,
) -> None:
    environment = runtime_environment()
    resolved = resolve_config(runtime_config(), builtin_definitions(), environment)
    clients: list[CountingAsyncClient] = []

    def client_factory(**kwargs: object) -> httpx.AsyncClient:
        client = CountingAsyncClient()
        clients.append(client)
        return client

    _logger, stream = structured_test_logger("agent_search_gateway.runtime")
    runtime = await Runtime.build(
        resolved,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=client_factory,
    )
    views = runtime.bindings
    assert [key.provider for key in views.search_view] == [
        "tavily",
        "brave",
        "parallel",
        "secondary",
    ]
    assert [key.provider for key in views.fetch_view] == ["tavily", "tinyfish", "parallel"]
    for name in ("tavily", "parallel"):
        search = views.search_view[InstanceKey(name, "search")].target
        fetch = views.fetch_view[InstanceKey(name, "extract")].target
        assert only_member(search) is only_member(fetch)
    parallel = views.search_view[InstanceKey("parallel", "search")].target
    assert isinstance(only_member(parallel).adapter.require_web(("search", "web")), ParallelSearch)
    clients_by_name = {
        key.provider: bound.target
        for key, bound in views.directory.items()
        if isinstance(bound.target, PooledLLMClient)
    }
    assert set(clients_by_name) == {"primary", "secondary"}
    assert [configured_capacity(v.target).limit for v in views.fetch_view.values()] == [3, 4, 6]
    assert [configured_capacity(p).limit for p in clients_by_name.values()] == [2, 5]
    assert "RUNTIME_CREDENTIAL_SENTINEL" not in repr(runtime)
    assert "PARALLEL_CREDENTIAL_SENTINEL" not in repr(runtime)

    logged = stream.getvalue()
    assert "event=runtime_built" in logged
    assert "web_provider_count=4" in logged
    assert "web_providers=tavily,brave,tinyfish,parallel" in logged
    assert "llm_provider_count=2" in logged
    assert "llm_providers=primary,secondary" in logged
    assert "RUNTIME_CREDENTIAL_SENTINEL" not in logged
    assert "PARALLEL_CREDENTIAL_SENTINEL" not in logged
    assert "ENV_A" not in logged
    assert "ENV_F" not in logged

    await runtime.aclose()
    assert len(clients) == 6
    assert all(client.close_calls == 1 for client in clients)

    bad = runtime_config()
    web = bad["providers"]
    assert isinstance(web, dict)
    brave = web["brave"]
    assert isinstance(brave, dict)
    brave["instances"] = [{"name": "invalid", "endpoint": "extract", "interface": "fetch"}]
    with pytest.raises(ConfigFailure):
        resolve_config(bad, builtin_definitions(), environment)


@pytest.mark.parametrize(
    ("provider_name", "endpoint", "adapter_type", "default_api_url"),
    [
        ("yuanbao", "search_pro", YuanbaoAdapter, "https://api.wsa.cloud.tencent.com"),
        ("zhihu", "zhihu_search", ZhihuSearch, "https://developer.zhihu.com"),
    ],
)
@pytest.mark.parametrize("api_url", [None, "https://service.example.test/gateway"])
async def test_runtime_assembles_service_key_search_provider_with_owned_resources(
    tmp_path: Path,
    provider_name: str,
    endpoint: str,
    adapter_type: type[YuanbaoAdapter] | type[ZhihuSearch],
    default_api_url: str,
    api_url: str | None,
) -> None:
    registry = builtin_definitions()

    credential: dict[str, object] = {"api_key_env": "SERVICE_KEY", "max_concurrency": 7}
    provider_data: dict[str, object] = {
        "instances": [
            {"name": endpoint, "endpoint": endpoint, "interface": "web", "enabled": True}
        ],
        "credentials": [credential],
    }
    if api_url is not None:
        credential["api_url"] = api_url
    raw = runtime_config({provider_name: provider_data})
    environment = runtime_environment()
    environment["SERVICE_KEY"] = "synthetic-service-value"
    resolved = resolve_config(raw, registry, environment)
    clients: list[CountingAsyncClient] = []

    def client_factory(**kwargs: object) -> httpx.AsyncClient:
        client = CountingAsyncClient()
        clients.append(client)
        return client

    runtime = await Runtime.build(
        resolved,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=client_factory,
    )
    try:
        key = InstanceKey(provider_name, endpoint)
        assert tuple(runtime.bindings.search_view) == (key, InstanceKey("secondary", "web"))
        provider = runtime.bindings.search_view[key].target
        assert isinstance(provider, PooledWebProvider)
        member = only_member(provider)
        adapter = member.adapter.require_web((endpoint, "web"))
        assert isinstance(adapter, adapter_type)
        assert provider.name == provider_name
        assert adapter._api_url == (default_api_url if api_url is None else api_url)
        assert not runtime.bindings.fetch_view
        assert isinstance(adapter._http, HttpExecutor)
        assert adapter._http._client is clients[0]
        assert member.capacity is not None and member.capacity.limit == 7
        llms = {
            key.provider
            for key, item in runtime.bindings.directory.items()
            if isinstance(item.target, PooledLLMClient)
        }
        assert llms == {"primary", "secondary"}
        assert len(clients) == 1 + len(llms)
        assert len({id(client) for client in clients}) == len(clients)
        assert all(not client.is_closed for client in clients)
    finally:
        await runtime.aclose()

    await runtime.aclose()
    assert all(client.is_closed and client.close_calls == 1 for client in clients)


async def test_runtime_assembles_credentialless_jina_fetch_provider(
    tmp_path: Path,
) -> None:
    registry = builtin_definitions()

    raw = runtime_config(
        {
            "jina": {
                "instances": [
                    {"name": "reader", "interface": "fetch", "endpoint": "reader", "enabled": True}
                ],
                "credentials": [{"api_url": "https://reader.example.test/", "max_concurrency": 5}],
            },
        }
    )
    resolved = resolve_config(raw, registry, runtime_environment())
    [jina_config] = (p for p in resolved.providers if p.name == "jina")
    assert jina_config.http_credentials[0].api_key is None
    clients: list[CountingAsyncClient] = []

    def client_factory(**kwargs: object) -> httpx.AsyncClient:
        client = CountingAsyncClient()
        clients.append(client)
        return client

    runtime = await Runtime.build(
        resolved,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=client_factory,
    )

    assert tuple(runtime.bindings.search_view) == (InstanceKey("secondary", "web"),)
    (fetch,) = runtime.bindings.fetch_view.values()
    provider = fetch.fetch_provider()
    member = only_member(provider)
    adapter = member.adapter.require_web(("reader", "fetch"))
    assert isinstance(adapter, JinaReaderAdapter)
    assert provider.name == "jina"
    assert adapter._api_url == "https://reader.example.test"
    assert member.capacity is not None and member.capacity.limit == 5
    assert isinstance(adapter._http, HttpExecutor)
    assert adapter._http._client is clients[0]

    await runtime.aclose()
    assert len(clients) == 3
    assert all(client.close_calls == 1 for client in clients)


async def test_runtime_assembles_brightdata_with_one_shared_executor(
    tmp_path: Path,
) -> None:
    registry = builtin_definitions()

    raw = runtime_config(
        {
            "brightdata": {
                "instances": [
                    {"interface": "web", "endpoint": "request", "name": "find", "enabled": True},
                    {"endpoint": "request", "name": "read", "interface": "fetch", "enabled": True},
                ],
                "credentials": [
                    {
                        "api_key_env": "ENV_BRIGHT",
                        "api_url": "https://bright.example.test",
                        "max_concurrency": 7,
                    }
                ],
                "search_zone": "search-zone",
                "fetch_zone": "fetch-zone",
            },
        }
    )
    environment = runtime_environment()
    environment["ENV_BRIGHT"] = "BRIGHT_CREDENTIAL_SENTINEL"
    resolved = resolve_config(raw, registry, environment)
    clients: list[CountingAsyncClient] = []

    def client_factory(**kwargs: object) -> httpx.AsyncClient:
        client = CountingAsyncClient()
        clients.append(client)
        return client

    _logger, stream = structured_test_logger("agent_search_gateway.runtime")
    runtime = await Runtime.build(
        resolved,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=client_factory,
    )

    search_provider = runtime.bindings.search_view[InstanceKey("brightdata", "find")].target
    fetch_provider = runtime.bindings.fetch_view[InstanceKey("brightdata", "read")].target
    member = only_member(search_provider)
    assert member is only_member(fetch_provider)
    search = member.adapter.require_web(("request", "web"))
    fetch = member.adapter.require_web(("request", "fetch"))
    assert isinstance(search, BrightDataSearch)
    assert isinstance(fetch, BrightDataFetch)
    assert member.capacity is not None and member.capacity.limit == 7
    assert search._api_url == fetch._api_url == "https://bright.example.test"
    assert search._search_zone == fetch._search_zone == "search-zone"
    assert search._fetch_zone == fetch._fetch_zone == "fetch-zone"
    assert isinstance(search._http, HttpExecutor)
    assert search._http is fetch._http
    assert search._http._client is clients[0]
    assert "BRIGHT_CREDENTIAL_SENTINEL" not in repr(runtime)

    logged = stream.getvalue()
    assert "web_providers=brightdata" in logged
    assert "BRIGHT_CREDENTIAL_SENTINEL" not in logged
    assert "ENV_BRIGHT" not in logged

    await runtime.aclose()
    assert len(clients) == 3
    assert all(client.close_calls == 1 for client in clients)


async def test_runtime_maps_invalid_brightdata_zone_to_config_failure(
    tmp_path: Path,
) -> None:
    registry = builtin_definitions()

    raw = runtime_config(
        {
            "brightdata": {
                "instances": [
                    {"interface": "web", "endpoint": "request", "name": "find", "enabled": True},
                    {"endpoint": "request", "name": "read", "interface": "fetch", "enabled": True},
                ],
                "credentials": [
                    {
                        "api_key_env": "ENV_BRIGHT",
                        "api_url": "https://bright.example.test",
                        "max_concurrency": 7,
                    }
                ],
                "search_zone": "   ",
                "fetch_zone": "fetch-zone",
            }
        }
    )
    environment = runtime_environment()
    environment["ENV_BRIGHT"] = "x"
    with pytest.raises(ConfigFailure, match="search_zone must be a non-empty string"):
        resolve_config(raw, registry, environment)


async def test_linkup_pool_binds_depth_per_entry_before_dispatch(tmp_path: Path) -> None:
    raw = runtime_config(
        {
            "linkup": {
                "instances": [
                    {
                        "name": "search",
                        "interface": "web",
                        "endpoint": "search",
                        "enabled": True,
                        "extra_body": {"depth": "standard"},
                    }
                ],
                "credentials": [{"api_key_env": "ENV_A", "api_url": "https://linkup.example.test"}],
            }
        }
    )
    requests: list[dict[str, object]] = []
    completed: list[str] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        if body["depth"] == "fast":
            started.set()
            await release.wait()
        completed.append(body["depth"])
        return httpx.Response(200, json={"results": []})

    config = resolve_config(raw, builtin_definitions(), runtime_environment())
    runtime = await Runtime.build(
        config,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        provider = runtime.bindings.search_view[InstanceKey("linkup", "search")].target
        assert isinstance(provider, PooledWebProvider)
        fast: dict[str, object] = {"depth": "fast"}
        deep: dict[str, object] = {"depth": "deep"}
        question = SearchInputs(None, "question?")
        assert (
            provider.bind_prepared_search(question, provider.prepare_search_options(fast)) is None
        )
        eligible = provider.bind_prepared_search(question, provider.prepare_search_options(deep))
        assert eligible is not None
        assert await provider.search(eligible.query, effective_options=eligible.options) == []
        assert requests == [{"q": "question?", "depth": "deep", "outputType": "searchResults"}]

        both = SearchInputs("terms", "question?")
        first = provider.bind_prepared_search(both, provider.prepare_search_options(fast))
        second = provider.bind_prepared_search(both, provider.prepare_search_options(deep))
        assert first is not None and second is not None
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            task = group.create_task(provider.search(first.query, effective_options=first.options))
            await started.wait()
            assert await provider.search(second.query, effective_options=second.options) == []
            release.set()
        assert task.result() == []
        assert requests[1:] == [
            {"q": "terms", "depth": "fast", "outputType": "searchResults"},
            {"q": "question?", "depth": "deep", "outputType": "searchResults"},
        ]
        assert completed == ["deep", "deep", "fast"]
    finally:
        await runtime.aclose()


def test_invalid_parallel_options_fail_before_runtime_assembly() -> None:
    raw = runtime_config()
    web = raw["providers"]
    assert isinstance(web, dict)
    web["parallel"]["instances"][0]["extra_body"]["mode"] = "invalid"
    with pytest.raises(ConfigFailure, match=r"providers.parallel.instances\[0\].extra_body"):
        resolve_config(raw, builtin_definitions(), runtime_environment())


async def test_parallel_pool_overrides_one_call_without_changing_defaults(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []
    target = normalize_url("https://example.com/parallel")

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/v1/search":
            return httpx.Response(200, json={"results": []})
        result = {"url": str(target), "full_content": "body"}
        return httpx.Response(200, json={"results": [result], "errors": []})

    config = resolve_config(runtime_config(), builtin_definitions(), runtime_environment())
    parallel = next(provider for provider in config.providers if provider.name == "parallel")
    assert {item.interface for item in parallel.instances} == {"web", "fetch"}
    assert parallel.http_credentials[0].options == {"api_url": "https://parallel.example.test"}
    runtime = await Runtime.build(
        config,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: CountingAsyncClient(respond),
    )
    try:
        provider = runtime.bindings.search_view[InstanceKey("parallel", "search")].target
        fetch = runtime.bindings.fetch_view[InstanceKey("parallel", "extract")].fetch_provider()
        assert isinstance(provider, PooledWebProvider)
        case = CASES["parallel", "search", "web"]
        options = provider.prepare_options("search", case.override.fields)
        assert await provider.search("retrieval", effective_options=options) == []
        assert await provider.search("retrieval") == []
        assert (await fetch.fetch(target)).content == "body"
        assert [request.headers.get_list("x-api-key") for request in requests] == [
            ["PARALLEL_CREDENTIAL_SENTINEL"]
        ] * 3
        assert [json.loads(request.content) for request in requests] == [
            case.override.expected,
            case.configured.expected,
            PARALLEL_EXAMPLE_FETCH,
        ]
    finally:
        await runtime.aclose()


@pytest.mark.parametrize("reserved_key", ["name", "http_executor", "secret"])
async def test_runtime_rejects_reserved_web_adapter_kwargs(
    tmp_path: Path,
    reserved_key: str,
) -> None:
    registry = dict(builtin_definitions())
    registry["custom"] = replace(
        registry["tavily"],
        name="custom",
        allowed_config_keys=frozenset({"name", "http_executor", "secret"}),
        required_config_keys=frozenset(),
        validate_config=None,
    )

    custom: dict[str, object] = {
        "instances": [
            {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
        ],
        "credentials": [{"api_key_env": "ENV_CUSTOM"}],
        reserved_key: "override",
    }
    raw = runtime_config({"custom": custom})
    env = {**runtime_environment(), "ENV_CUSTOM": "value-ENV_CUSTOM"}
    if reserved_key == "secret":
        with pytest.raises(
            ConfigFailure,
            match=r"providers\.custom\.secret is not allowed.*credentials\[\]\.api_key_env",
        ):
            resolve_config(raw, registry, env)
        del custom[reserved_key]
    resolved = resolve_config(raw, registry, env)
    if reserved_key == "secret":
        # Also verify the runtime guard when a custom registration supplies this option.
        first, *rest = resolved.providers
        member = replace(first.http_credentials[0], options={reserved_key: "override"})
        resolved = replace(resolved, providers=(replace(first, credentials=(member,)), *rest))

    client = CountingAsyncClient()
    with pytest.raises(ConfigFailure, match="Reserved config key") as caught:
        await Runtime.build(
            resolved, RuntimePaths.from_home(tmp_path), http_client_factory=lambda **_: client
        )
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert "override" not in str(caught.value)
    assert client.close_calls == 1 and client.is_closed


async def test_runtime_assembles_all_academic_providers_resolver_and_closes_once(
    tmp_path: Path,
) -> None:
    raw = runtime_config()
    providers = raw["providers"]
    assert isinstance(providers, dict)
    providers.update(
        {
            "arxiv": {
                "instances": [
                    {"name": "query", "interface": "academic", "endpoint": "query", "enabled": True}
                ],
                "credentials": [{}],
            },
            "semantic_scholar": {
                "instances": [
                    {
                        "name": "paper_search",
                        "interface": "academic",
                        "endpoint": "paper_search",
                        "enabled": True,
                    }
                ],
                "credentials": [{}],
            },
            "openalex": {
                "instances": [
                    {"name": "works", "interface": "academic", "endpoint": "works", "enabled": True}
                ],
                "credentials": [{"api_key_env": "PAPER_KEY"}],
            },
            "dblp": {
                "instances": [
                    {
                        "name": "search_publ",
                        "interface": "academic",
                        "endpoint": "search_publ",
                        "enabled": True,
                    }
                ],
                "credentials": [{}],
            },
            "crossref": {
                "instances": [
                    {"name": "works", "interface": "academic", "endpoint": "works", "enabled": True}
                ],
                "credentials": [{}],
            },
            "core": {
                "instances": [
                    {
                        "name": "search_works",
                        "interface": "academic",
                        "endpoint": "search_works",
                        "enabled": True,
                    }
                ],
                "credentials": [{"api_key_env": "ENV_CORE", "max_concurrency": 4}],
            },
        }
    )
    providers.update(
        {
            "unpaywall": {
                "instances": [
                    {"name": "doi", "interface": "resolve", "endpoint": "doi", "enabled": True}
                ],
                "credentials": [{"contact_email_env": "OA_CONTACT"}],
            }
        }
    )
    environment = {
        "ENV_A": "value-ENV_A",
        "ENV_B": "value-ENV_B",
        "ENV_C": "value-ENV_C",
        "ENV_D": "value-ENV_D",
        "ENV_E": "value-ENV_E",
        "ENV_F": "value-ENV_F",
        "ENV_CORE": "value-ENV_CORE",
        "PAPER_KEY": "paper-fixture",
        "OA_CONTACT": "tester@example.test",
    }
    resolved = resolve_config(raw, builtin_definitions(), environment)
    clients: list[CountingAsyncClient] = []

    def client_factory(**kwargs: object) -> httpx.AsyncClient:
        client = CountingAsyncClient()
        clients.append(client)
        return client

    runtime = await Runtime.build(
        resolved,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=client_factory,
    )
    academic = [
        bound
        for bound in runtime.bindings.search_view.values()
        if isinstance(bound.target, PooledAcademicProvider)
    ]
    assert [bound.resolved.key.provider for bound in academic] == [
        "arxiv",
        "semantic_scholar",
        "openalex",
        "dblp",
        "crossref",
        "core",
    ]
    resolver = runtime.bindings.resolver
    assert isinstance(resolver, CachedOAResolver)
    assert isinstance(resolver._resolver, PooledOAResolver)
    assert runtime.search_orchestrator._paper_resolver is resolver
    assert resolver.name == "unpaywall"
    assert runtime.search_orchestrator._search_view is runtime.bindings.search_view
    assert runtime.search_orchestrator._store is runtime.store
    for bound in (*academic, runtime.bindings.directory[InstanceKey("unpaywall", "doi")]):
        member = only_member(bound.target)
        assert member.rate is not None and member.rate.next_available_in_seconds() == 0
        endpoint = bound.resolved.endpoint
        assert endpoint is not None
        adapter = (
            member.adapter.require_resolver((endpoint, "resolve"))
            if bound.target is resolver
            else member.adapter.require_academic((endpoint, "academic"))
        )
        assert adapter._executor._rate_gate is member.rate
    assert only_member(academic[0].target).capacity is None
    assert configured_capacity(academic[-1].target).limit == 4
    assert "tester@example.test" not in repr(runtime)

    await runtime.aclose()
    await runtime.aclose()
    assert len(clients) == 13
    assert all(client.close_calls == 1 for client in clients)


async def _search_markdown(runtime: Runtime, provider: str, question: str) -> str:
    request = SearchRequest(question=question, providers={provider: (SearchEntry("web"),)})
    (call,) = prepare_plan(request, runtime.bindings.search_view).require_calls()
    assert isinstance(call, LLMCall)
    return await llm_search_markdown(
        call.client,
        call.invocation,
        call.question,
        call.interface,
        logger=logging.getLogger(__name__),
        monotonic=monotonic,
    )


async def test_runtime_dispatches_mixed_llm_pairs_per_credential(tmp_path: Path) -> None:
    routes = {
        "legacy": ("openai", "chat_completions", "/v1/chat/completions", "authorization"),
        "shared": ("openai", "responses", "/v1/responses", "authorization"),
        "claude": ("anthropic", "messages", "/v1/messages", "x-api-key"),
        "google": ("gemini", "interactions", "/v1beta/interactions", "x-goog-api-key"),
    }
    providers = {}
    environment = {}
    for name, (protocol, endpoint, _, _) in routes.items():
        credentials = []
        hosts = ("shared-a", "shared-b") if name == "shared" else (name,)
        for host in hosts:
            variable = host.upper().replace("-", "_") + "_KEY"
            environment[variable] = f"fixture-{host}"
            credential: dict[str, object] = {
                "api_url": f"https://{host}.test",
                "api_key_env": variable,
            }
            if name == "shared":
                credential.update(
                    max_concurrency=1, rate_limits=[{"requests": 3, "period_seconds": 3600}]
                )
            credentials.append(credential)
        default: dict[str, object] = {"model": "same"}
        if name == "claude":
            default["extra_body"] = {"max_tokens": 128}
        rows = [
            {
                "protocol": protocol,
                "endpoint": endpoint,
                "interface": "web",
                "name": "web",
                "enabled": True,
                **default,
            }
        ]
        if name == "shared":
            rows.append(
                {
                    "protocol": protocol,
                    "endpoint": endpoint,
                    "name": "processing",
                    "enabled": True,
                    "interface": "processing",
                    "model": "second",
                }
            )
        providers[name] = {
            "type": "llm",
            "credentials": credentials,
            "use_proxy": name != "shared",
            "instances": rows,
        }
    raw = {
        "providers": providers,
        "fetch_llm": {"providers": [{"provider": "shared", "instance": "processing"}]},
        "retry": {"max_attempts": 1, "request_timeout_seconds": 1},
    }
    config = resolve_config(raw, builtin_definitions(), environment)
    answer = '{"ok":true}'
    text_block = {"type": "text", "text": answer}
    responses = {
        "/v1/chat/completions": {"choices": [{"message": {"content": answer}}]},
        "/v1/responses": {
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": answer}],
                }
            ],
        },
        "/v1/messages": {
            "type": "message",
            "role": "assistant",
            "stop_reason": "end_turn",
            "content": [text_block],
        },
        "/v1beta/interactions": {
            "status": "completed",
            "steps": [{"type": "model_output", "content": [text_block]}],
        },
    }
    clients: list[CountingAsyncClient] = []
    requests: list[tuple[int, httpx.Request]] = []
    proxy_modes: list[bool] = []

    def factory(**kwargs: object) -> httpx.AsyncClient:
        index = len(clients)
        proxy_modes.append(kwargs.get("trust_env", True) is True)

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append((index, request))
            return httpx.Response(200, json=responses[request.url.path])

        client = CountingAsyncClient(handler=respond)
        clients.append(client)
        return client

    runtime = await Runtime.build(
        config, RuntimePaths.from_home(tmp_path), http_client_factory=factory
    )
    try:
        view = runtime.bindings.search_view
        assert tuple(view) == tuple(InstanceKey(name, "web") for name in routes)
        assert len(clients) == 5
        shared = view[InstanceKey("shared", "web")].target
        assert shared is runtime.bindings.directory[InstanceKey("shared", "processing")].target
        assert isinstance(shared, PooledLLMClient)
        first = await shared.try_reserve()
        second = await shared.try_reserve()
        assert first is not None and second is not None
        try:
            assert await shared.try_reserve() is None
        finally:
            await first.release()
            await second.release()

        user: ChatMessage = {"role": "user", "content": "question"}
        messages: list[ChatMessage] = [{"role": "system", "content": "rules"}, user]
        bodies: dict[str, dict[str, object]] = {
            "legacy": {"messages": messages},
            "shared": {"instructions": "rules", "input": "question", "store": False},
            "claude": {"system": "rules", "messages": [user], "max_tokens": 128},
            "google": {"system_instruction": "rules", "input": "question", "store": False},
        }
        for bound in view.values():
            invocation = bound.resolved.invocation
            assert isinstance(invocation, LLMInvocation)
            name = invocation.provider
            client = bound.target
            assert isinstance(client, PooledLLMClient)
            start = len(requests)
            assert await client.complete_text(invocation, messages) == answer
            assert await client.complete_json(invocation, messages) == {"ok": True}
            prepared = client.prepare_request(invocation, messages)
            for complete, expected in (
                (client.complete_text_reserved, answer),
                (client.complete_json_reserved, {"ok": True}),
            ):
                reservation = await client.try_reserve()
                assert reservation is not None
                assert (
                    await complete(
                        invocation, messages, prepared, first=reservation, budget=SelectionBudget(1)
                    )
                    == expected
                )
            sends = requests[start:]
            wire_hosts = ["shared-a", "shared-b"] * 2 if name == "shared" else [name] * 4
            assert [req.url.host for _, req in sends] == [f"{host}.test" for host in wire_hosts]
            _, _, path, header = routes[name]
            for (index, req), host in zip(sends, wire_hosts, strict=True):
                assert req.method == "POST" and req.url.path == path
                key = f"fixture-{host}"
                expected_key = "Bearer " + key if header == "authorization" else key
                assert req.headers[header] == expected_key
                assert proxy_modes[index] == (name != "shared")
                assert req.content == prepared.content
                assert json.loads(req.content) == {"model": "same", **bodies[name]}

        fetch = runtime.fetch_orchestrator._stages
        assert await _search_markdown(runtime, "shared", "query") == answer
        assert (await fetch.judge("body")).ok
        assert [(req.url.host, json.loads(req.content)["model"]) for _, req in requests[-2:]] == [
            ("shared-a.test", "same"),
            ("shared-b.test", "second"),
        ]
        assert await shared.try_reserve() is None  # Both credentials spent their three sends.
        assert len({(index, req.url.host) for index, req in requests}) == 5
        assert {index for index, _ in requests} == set(range(len(clients)))
    finally:
        await runtime.aclose()
        await runtime.aclose()
    assert all(client.close_calls == 1 for client in clients)


async def test_runtime_rejects_unknown_resolved_llm_pair(tmp_path: Path) -> None:
    alias = {
        "type": "llm",
        "credentials": [{"api_url": "https://llm.test", "api_key_env": "TEST_TOKEN"}],
        "instances": [
            {
                "name": "processing",
                "protocol": "openai",
                "endpoint": "responses",
                "enabled": True,
                "interface": "processing",
                "model": "m",
            }
        ],
    }
    raw = {
        "providers": {
            "ready": {**alias, "instances": [*alias["instances"], unused_web()]},
            "unknown": alias,
        },
        "fetch_llm": {
            "providers": [
                {"provider": name, "instance": "processing"} for name in ("ready", "unknown")
            ]
        },
    }
    config = resolve_config(raw, builtin_definitions(), {"TEST_TOKEN": "fixture"})
    first, second = config.providers
    (item,) = second.instances
    invalid = replace(second, instances=(replace(item, endpoint="unknown"),))
    broken = replace(config, providers=(first, invalid))
    clients: list[CountingAsyncClient] = []

    def factory(**kwargs: object) -> httpx.AsyncClient:
        client = CountingAsyncClient(lambda _: pytest.fail("unexpected upstream request"))
        clients.append(client)
        return client

    with pytest.raises(ConfigFailure) as caught:
        await Runtime.build(
            broken,
            RuntimePaths.from_home(tmp_path),
            http_client_factory=factory,
        )
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert len(clients) == 1
    assert clients[0].is_closed and clients[0].close_calls == 1


async def test_runtime_search_reuses_members_across_entries_and_fetch(tmp_path: Path) -> None:
    command = write_fake_cli(
        tmp_path,
        f'print(json.dumps({{"status": "SUCCESS", "response": {web_markdown()!r}}}))',
    )
    previous = runtime_config()["providers"]
    assert isinstance(previous, dict)
    raw = runtime_config({"tavily": previous["tavily"]})
    providers = raw["providers"]
    assert isinstance(providers, dict)
    providers["openalex"] = {
        "instances": [
            {"name": "works", "interface": "academic", "endpoint": "works", "enabled": True}
        ],
        "credentials": [{"api_key_env": "PAPER_KEY"}],
    }
    providers["secondary"]["credentials"][0]["max_concurrency"] = 1
    providers["primary"]["instances"][0]["model"] = "fallback"
    providers["secondary"]["instances"] = [
        {
            "protocol": "openai",
            "endpoint": "chat_completions",
            "interface": "web",
            "name": model,
            "enabled": True,
            "model": model,
            "extra_body": {"stop": ["end"]},
        }
        for model in ("default", "override")
    ] + [
        {
            "protocol": "openai",
            "endpoint": "chat_completions",
            "name": "processing",
            "interface": "processing",
            "enabled": True,
            "model": "judge",
        }
    ]
    providers.update(
        {
            "antigravity": {
                "credentials": [
                    {"command": str(command), "max_concurrency": 1, "timeout_seconds": 10}
                ],
                "instances": [
                    {"interface": "web", "name": "web", "enabled": True, "model": "agent-model"}
                ],
            }
        }
    )
    raw["fetch_llm"] = {
        "providers": [{"provider": "primary", "instance": "processing"}],
        "judge": {"providers": [{"provider": "secondary", "instance": "processing"}]},
    }
    config = resolve_config(raw, builtin_definitions(), runtime_environment())
    invocation = next(p.instances[0].invocation for p in config.providers if p.name == "secondary")
    assert isinstance(invocation, LLMInvocation)
    stops = invocation.extra_body["stop"]
    assert isinstance(stops, list)
    target = "https://example.test/article"
    started, release = asyncio.Event(), asyncio.Event()
    sends: list[tuple[int, str, object]] = []
    clients: list[httpx.AsyncClient] = []

    def factory(**_: object) -> httpx.AsyncClient:
        index = len(clients)

        async def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/works":
                return openalex_response("study")
            if request.url.path == "/search":
                return httpx.Response(200, json={"results": [{"url": target, "title": "Article"}]})
            if request.url.path == "/extract":
                return httpx.Response(
                    200, json={"results": [{"url": target, "raw_content": "raw"}]}
                )
            assert request.url.path == "/v1/chat/completions"
            body = json.loads(request.content)
            model = body["model"]
            sends.append((index, model, body.get("stop")))
            if model == "override":
                started.set()
                await release.wait()
                return httpx.Response(401, json={})
            content = {
                "fallback": '{"ok":true}',
                "judge": '{"ok":true}',
                "default": web_markdown("https://example.test/default"),
            }[model]
            return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        clients.append(client)
        return client

    runtime = await Runtime.build(
        config, RuntimePaths.from_home(tmp_path), http_client_factory=factory
    )
    try:
        stops.append("mutated-after-build")
        search, fetch = runtime.search_orchestrator, runtime.fetch_orchestrator
        views = runtime.bindings
        tavily = views.search_view[InstanceKey("tavily", "search")].target
        assert isinstance(tavily, PooledWebProvider)
        assert only_member(tavily) is only_member(
            views.fetch_view[InstanceKey("tavily", "extract")].target
        )
        secondary = views.search_view[InstanceKey("secondary", "default")].target
        assert secondary is views.search_view[InstanceKey("secondary", "override")].target
        assert secondary is views.directory[InstanceKey("secondary", "processing")].target
        assert search._store is fetch._store is runtime.store
        assert len(clients) == 4
        selected = SearchRequest(
            question="topic",
            providers={"secondary": (SearchEntry("default"),)},
            include_others=True,
        )
        path = await search.search(selected, request_id="11111111")
        assert [json.loads(row)["url"] for row in Path(path).read_text().splitlines()] == [
            target,
            "https://example.test/default",
            "https://example.test/web",
            "https://publisher.test/study",
        ]
        runner = views.search_view[InstanceKey("antigravity", "web")].target
        assert isinstance(runner, AntigravityRunner)
        assert configured_capacity(runner).max_observed_in_use == 1
        with pytest.raises(InputFailure) as caught:
            await search.search(
                SearchRequest(question="q", providers={"primary": (SearchEntry("web"),)}),
                request_id="22222222",
            )
        assert caught.value.code is ErrorCode.BAD_REQUEST
        capacity = configured_capacity(secondary)
        request = SearchRequest(
            question="q",
            providers={
                "secondary": (
                    SearchEntry("override"),
                    SearchEntry("default"),
                )
            },
        )
        pending = asyncio.create_task(search.search(request, request_id="33333333"))
        try:
            async with asyncio.timeout(5):
                await started.wait()
                assert capacity.in_use == 1
                assert await fetch.url_fetch(URLFetchRequest(target)) == '{"ok":true}'
        finally:
            release.set()
            result = await pending
        assert json.loads(Path(result).read_text())["url"] == "https://example.test/default"
        assert (await fetch._stages.judge("next")).ok
        assert sends == [
            (2, "default", ["end"]),
            (2, "override", ["end"]),
            (1, "fallback", None),  # Judge, Clean, Safety use the public pool during contention.
            (1, "fallback", None),
            (1, "fallback", None),
            (2, "default", ["end"]),
            (2, "judge", None),
        ]
        assert capacity.in_use == 0 and capacity.max_observed_in_use == 1
    finally:
        await runtime.aclose()
    assert len(clients) == 4 and all(client.is_closed for client in clients)


async def test_runtime_wires_one_shared_llm_client_into_fetch_pools_and_search(
    tmp_path: Path,
) -> None:
    raw = runtime_config({})
    llm = raw["providers"]
    assert isinstance(llm, dict)
    llm["primary"]["credentials"].append(
        {"api_key_env": "ENV_D2", "api_url": "https://llm-primary-2.example.test"}
    )
    shared = {"provider": "primary", "instance": "shared"}
    other = {"provider": "primary", "instance": "other"}
    llm["primary"]["instances"] = [
        {
            "protocol": "openai",
            "endpoint": "chat_completions",
            "interface": "web",
            "name": "web",
            "enabled": True,
            "model": "shared",
        },
        {
            "protocol": "openai",
            "endpoint": "chat_completions",
            "name": "shared",
            "enabled": True,
            "interface": "processing",
            "model": "shared",
        },
        {
            "protocol": "openai",
            "endpoint": "chat_completions",
            "name": "other",
            "enabled": True,
            "interface": "processing",
            "model": "other",
        },
    ]
    llm["secondary"]["instances"] = [
        {
            "protocol": "openai",
            "endpoint": "chat_completions",
            "name": "processing",
            "enabled": True,
            "interface": "processing",
            "model": "only-safety",
        },
    ]
    raw["fetch_llm"] = {
        "providers": [shared, other],
        "judge": {"providers": [shared]},
        "content_clean": {"providers": [other]},
        "safety": {"providers": [{"provider": "secondary", "instance": "processing"}]},
    }
    registry = builtin_definitions()
    config = resolve_config(raw, registry, {**runtime_environment(), "ENV_D2": "synthetic-second"})
    clients: list[httpx.AsyncClient] = []
    sends: list[tuple[int, str, str]] = []

    def factory(**_: object) -> httpx.AsyncClient:
        index = len(clients)

        def respond(request: httpx.Request) -> httpx.Response:
            model = json.loads(request.content)["model"]
            sends.append((index, request.url.host, model))
            return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok":true}'}}]})

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        clients.append(client)
        return client

    runtime = await Runtime.build(
        config, RuntimePaths.from_home(tmp_path), http_client_factory=factory
    )
    try:
        fetch = runtime.fetch_orchestrator._stages
        assert await _search_markdown(runtime, "primary", "find") == '{"ok":true}'
        assert (await fetch.judge("body")).ok
        assert await fetch.content_clean("body") == '{"ok":true}'
        assert (await fetch.safety("body")).ok
        assert await fetch.focus_summary("body", "focus") == '{"ok":true}'
        assert len(clients) == 3
        assert sends == [
            (0, "llm-primary.example.test", "shared"),
            (1, "llm-primary-2.example.test", "shared"),
            (0, "llm-primary.example.test", "other"),
            (2, "llm-secondary.example.test", "only-safety"),
            (1, "llm-primary-2.example.test", "shared"),
        ]
    finally:
        await runtime.aclose()
    assert all(client.is_closed for client in clients)


@pytest.mark.parametrize("gate", ["capacity", "rate"])
async def test_runtime_rebuild_starts_fresh_fetch_cursor_and_shared_gates(
    tmp_path: Path, gate: str
) -> None:
    raw = runtime_config({})
    llm = raw["providers"]
    assert isinstance(llm, dict)
    llm["primary"]["credentials"][0]["max_concurrency"] = 1
    if gate == "rate":
        llm["primary"]["credentials"][0]["rate_limits"] = [{"requests": 1, "period_seconds": 3600}]
    llm["primary"]["instances"][0]["model"] = "public-a"
    llm["secondary"]["instances"].append(
        {
            "protocol": "openai",
            "endpoint": "chat_completions",
            "name": "processing",
            "enabled": True,
            "interface": "processing",
            "model": "public-b",
        }
    )
    raw["fetch_llm"] = {
        "providers": [
            {"provider": "primary", "instance": "processing"},
            {"provider": "secondary", "instance": "processing"},
        ]
    }
    raw["retry"] = {"max_attempts": 1}
    config = resolve_config(raw, builtin_definitions(), runtime_environment())
    paths = RuntimePaths.from_home(tmp_path)
    sends: list[tuple[int, str, str]] = []

    class Client(httpx.AsyncClient):
        def __init__(self, index: int) -> None:
            def respond(request: httpx.Request) -> httpx.Response:
                model = json.loads(request.content)["model"]
                sends.append((index, request.url.host, model))
                if index == 1:
                    return httpx.Response(401, json={"error": {"message": "synthetic failure"}})
                content = "## Result\nURL: https://example.com/result\nAbstract: Result"
                return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

            super().__init__(transport=httpx.MockTransport(respond))
            self.close_calls = 0

        async def aclose(self) -> None:
            self.close_calls += 1
            await super().aclose()

    clients: list[Client] = []

    def factory(**kwargs: object) -> httpx.AsyncClient:
        client = Client(len(clients))
        clients.append(client)
        return client

    first = await Runtime.build(config, paths, http_client_factory=factory)
    rebuilt: Runtime | None = None
    reservation = None
    try:
        with pytest.raises(ExecutionFailure) as failed_search:
            await first.search_orchestrator.search(
                SearchRequest(question="find"), request_id="10101010"
            )
        assert failed_search.value.code is ErrorCode.ALL_PROVIDERS_FAILED
        assert await first.fetch_orchestrator._stages.content_clean("body")
        old_client = first.bindings.directory[InstanceKey("primary", "processing")].target
        assert isinstance(old_client, PooledLLMClient)
        reservation = await old_client.try_reserve()
        if gate == "capacity":
            assert reservation is not None
            assert await old_client.try_reserve() is None
        else:
            assert reservation is None
        assert not [path for path in tmp_path.rglob("*") if path.is_file()]
        await first.aclose()

        rebuilt = await Runtime.build(config, paths, http_client_factory=factory)
        async with asyncio.timeout(1):
            assert await rebuilt.fetch_orchestrator._stages.content_clean("body")
            result = Path(
                await rebuilt.search_orchestrator.search(
                    SearchRequest(question="find"), request_id="20202020"
                )
            )
            assert await rebuilt.fetch_orchestrator._stages.focus_summary("body", "focus")
        assert result.read_text().splitlines()
        assert sends == [
            (1, "llm-secondary.example.test", "search"),
            (0, "llm-primary.example.test", "public-a"),
            (2, "llm-primary.example.test", "public-a"),
            (3, "llm-secondary.example.test", "search"),
            (3, "llm-secondary.example.test", "public-b"),
        ]
        assert {path for path in tmp_path.rglob("*") if path.is_file()} == {result}
    finally:
        if reservation is not None:
            await reservation.release()
        await first.aclose()
        if rebuilt is not None:
            await rebuilt.aclose()
            await rebuilt.aclose()

    assert len(clients) == 4
    assert all(client.is_closed and client.close_calls == 1 for client in clients)


def _native_endpoints(provider: str, *, search: bool, fetch: bool) -> dict[str, object]:
    web, page = {
        "zenrows": ("fetch", "fetch"),
        "decodo": ("search", "scrape"),
        "deepseek": ("search", "fetch"),
    }[provider]
    return {
        "instances": [
            {"name": "find", "endpoint": web, "interface": "web", "enabled": search},
            {"name": "read", "endpoint": page, "interface": "fetch", "enabled": fetch},
        ]
    }


@pytest.mark.parametrize("provider_name", ["zenrows", "decodo"])
@pytest.mark.parametrize(
    ("search", "fetch"), [(True, False), (False, True), (True, True), (False, False)]
)
async def test_runtime_native_enabled_adapters_share_logical_provider_and_close_clients(
    tmp_path: Path,
    provider_name: str,
    search: bool,
    fetch: bool,
) -> None:
    origins = ("http://first.example.test:8080/gateway", "https://second.example.test/native")
    raw = runtime_config(
        {
            provider_name: {
                **_native_endpoints(provider_name, search=search, fetch=fetch),
                "credential_strategy": "fill_first",
                "use_proxy": False,
                "credentials": [
                    {
                        "api_key_env": "FIRST",
                        "api_url": origins[0],
                        "max_concurrency": 3,
                        "rate_limits": [{"requests": 10, "period_seconds": 1}],
                    },
                    {"api_key_env": "SECOND", "api_url": origins[1], "max_concurrency": 5},
                ],
            }
        }
    )
    environment = runtime_environment()
    if search or fetch:
        environment.update(FIRST="first-fixture", SECOND="second-fixture")
    registry = builtin_definitions()
    resolved = resolve_config(raw, registry, environment)
    clients: list[CountingAsyncClient] = []

    def client_factory(**kwargs: object) -> httpx.AsyncClient:
        client = CountingAsyncClient()
        clients.append(client)
        return client

    runtime = await Runtime.build(
        resolved,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=client_factory,
    )
    try:
        views = runtime.bindings
        assert tuple(views.search_view) == (
            *((InstanceKey(provider_name, "find"),) if search else ()),
            InstanceKey("secondary", "web"),
        )
        assert tuple(views.fetch_view) == ((InstanceKey(provider_name, "read"),) if fetch else ())
        facades = [
            item.target
            for item in views.directory.values()
            if isinstance(item.target, PooledWebProvider)
        ]
        assert len(facades) == int(search) + int(fetch)
        if search or fetch:
            provider = facades[0]
            assert all(facade._pool is provider._pool for facade in facades)
            members = provider._pool._members
            assert len(members) == 2
            for member, origin, client, limit, key in zip(
                members,
                origins,
                clients[:2],
                (3, 5),
                ("first-fixture", "second-fixture"),
                strict=True,
            ):
                adapters = member.adapter.endpoints
                assert len(adapters) == int(search) + int(fetch)
                if search:
                    if provider_name == "zenrows":
                        assert isinstance(adapters[("fetch", "web")], ZenRowsSearch)
                    else:
                        assert isinstance(adapters[("search", "web")], DecodoSearch)
                if fetch:
                    if provider_name == "zenrows":
                        assert isinstance(adapters[("fetch", "fetch")], ZenRowsFetch)
                    else:
                        assert isinstance(adapters[("scrape", "fetch")], DecodoScrape)
                for adapter in adapters.values():
                    assert isinstance(
                        adapter, ZenRowsSearch | ZenRowsFetch | DecodoSearch | DecodoScrape
                    )
                    assert adapter._api_url == origin
                    assert adapter._secret.reveal() == key
                    assert isinstance(adapter._http, HttpExecutor)
                    assert adapter._http._client is client
                assert member.capacity is not None and member.capacity.limit == limit
            assert members[0].rate is not None
            unrestricted_rate = members[1].rate
            assert unrestricted_rate is not None
            assert unrestricted_rate.next_available_in_seconds() == 0
        else:
            assert resolved.providers[0].credentials == ()
        llms = {
            key.provider
            for key, item in views.directory.items()
            if isinstance(item.target, PooledLLMClient)
        }
        assert llms == {"primary", "secondary"}
        assert len(clients) == (2 if search or fetch else 0) + len(llms)
        assert len({id(client) for client in clients}) == len(clients)
        assert all(not client.is_closed for client in clients)
    finally:
        await runtime.aclose()

    await runtime.aclose()
    assert all(client.is_closed and client.close_calls == 1 for client in clients)


@pytest.mark.parametrize("provider_name", ["zenrows", "decodo", "deepseek"])
@pytest.mark.parametrize("missing_member", [0, 1])
async def test_runtime_native_missing_api_url_fails_at_startup_and_closes_clients(
    tmp_path: Path, provider_name: str, missing_member: int
) -> None:
    members = [
        {"api_key_env": "ENV_A", "api_url": "https://first.example.test"},
        {"api_key_env": "ENV_A", "api_url": "https://second.example.test"},
    ]
    del members[missing_member]["api_url"]

    raw = runtime_config(
        {
            provider_name: {
                **_native_endpoints(provider_name, search=True, fetch=True),
                "credentials": members,
            }
        }
    )
    registry = builtin_definitions()
    with pytest.raises(ConfigFailure) as invalid:
        resolve_config(raw, registry, runtime_environment())
    assert f"providers.{provider_name}.credentials[{missing_member}].api_url" in str(invalid.value)

    # Also exercise cleanup if an invalid resolved member reaches the factory.
    members[missing_member]["api_url"] = "https://valid.example.test"
    resolved = resolve_config(raw, registry, runtime_environment())
    first, *rest = resolved.providers
    credentials = list(first.http_credentials)
    credentials[missing_member] = replace(credentials[missing_member], options={})
    resolved = replace(resolved, providers=(replace(first, credentials=tuple(credentials)), *rest))
    assert len(resolved.providers[0].credentials) == 2
    clients: list[CountingAsyncClient] = []

    def client_factory(**kwargs: object) -> httpx.AsyncClient:
        client = CountingAsyncClient()
        clients.append(client)
        return client

    with pytest.raises(
        ConfigFailure, match=f"Invalid configuration for web provider {provider_name}"
    ) as caught:
        runtime = await Runtime.build(
            resolved,
            RuntimePaths.from_home(tmp_path),
            http_client_factory=client_factory,
        )
        await runtime.aclose()

    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert isinstance(caught.value.__cause__, TypeError)
    assert len(clients) == missing_member + 1
    assert all(client.is_closed and client.close_calls == 1 for client in clients)


async def test_runtime_builds_one_pool_per_logical_provider(tmp_path: Path) -> None:
    raw = runtime_config()
    providers = raw["providers"]
    assert isinstance(providers, dict)
    providers["tavily"]["credentials"].append(
        {"api_key_env": "SECOND", "api_url": "https://second.test"}
    )
    providers["primary"]["credentials"].append(
        {"api_key_env": "SECOND", "api_url": "https://second.test"}
    )
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/extract":
            return httpx.Response(
                200, json={"results": [{"url": "https://target.test/", "raw_content": "body"}]}
            )
        if request.url.path == "/search":
            return httpx.Response(200, json={"results": []})
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    registry = builtin_definitions()
    env = {**runtime_environment(), "SECOND": "example"}
    resolved = resolve_config(raw, registry, env)
    runtime = await Runtime.build(
        resolved,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(respond)
        ),
    )
    try:
        web = runtime.bindings.search_view[InstanceKey("tavily", "search")].target
        assert isinstance(web, PooledWebProvider)
        await web.search("query")
        fetch = runtime.bindings.fetch_view[InstanceKey("tavily", "extract")].fetch_provider()
        await fetch.fetch(normalize_url("https://target.test/"))
        client = runtime.bindings.directory[InstanceKey("primary", "processing")].target
        assert isinstance(client, PooledLLMClient)
        await client.complete_text(LLMInvocation("primary", "model-a"), [])
        await client.complete_json(LLMInvocation("primary", "model-b"), [])
        assert [request.url.host for request in requests] == [
            "tavily.example.test",
            "second.test",
            "llm-primary.example.test",
            "second.test",
        ]
        assert [request.headers["authorization"] for request in requests] == [
            "Bearer " + runtime_environment()["ENV_A"],
            "Bearer " + env["SECOND"],
            "Bearer " + runtime_environment()["ENV_D"],
            "Bearer " + env["SECOND"],
        ]
    finally:
        await runtime.aclose()


async def test_runtime_sorts_fetch_only_without_changing_search_order(tmp_path: Path) -> None:
    raw = runtime_config()
    web = raw["providers"]
    assert isinstance(web, dict)
    raw["fetch"] = {"order": [{"provider": "parallel"}]}
    registry = builtin_definitions()
    runtime = await Runtime.build(
        resolve_config(raw, registry, runtime_environment()),
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: CountingAsyncClient(),
    )
    try:
        assert [key.provider for key in runtime.bindings.fetch_view] == [
            "parallel",
            "tavily",
            "tinyfish",
        ]
        assert [key.provider for key in runtime.bindings.search_view] == [
            "tavily",
            "brave",
            "parallel",
            "secondary",
        ]
    finally:
        await runtime.aclose()


@pytest.mark.parametrize("visible", [True, False])
async def test_runtime_public_interfaces(tmp_path: Path, visible: bool) -> None:
    raw = runtime_config(
        {
            "alphaxiv": {
                "instances": [
                    {
                        "name": "get_paper_content",
                        "interface": "fetch",
                        "endpoint": "get_paper_content",
                        "enabled": visible,
                    }
                ],
                "credentials": [{"api_key_env": "PAPER_KEY", "api_url": "https://paper.test/mcp"}],
            },
            "unpaywall": {
                "instances": [
                    {"name": "doi", "interface": "resolve", "endpoint": "doi", "enabled": True}
                ],
                "credentials": [{"contact_email_env": "OA_CONTACT"}],
            },
            "firecrawl": {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": False}
                ]
            },
        }
    )
    providers = raw["providers"]
    assert isinstance(providers, dict)
    model = providers.pop("secondary")
    if visible:
        model["credentials"].append({"api_url": "https://other.test", "api_key_env": "ENV_B"})
        providers["MyModel"] = {
            **model,
            "instances": [
                *model["instances"],
                {
                    "name": "academic",
                    "protocol": "openai",
                    "endpoint": "chat_completions",
                    "interface": "academic",
                    "enabled": True,
                    "model": "paper",
                },
                {
                    "name": "fetch",
                    "protocol": "openai",
                    "endpoint": "chat_completions",
                    "interface": "fetch",
                    "enabled": True,
                    "model": "read",
                },
                {
                    "name": "processing",
                    "protocol": "openai",
                    "endpoint": "chat_completions",
                    "interface": "processing",
                    "enabled": True,
                    "model": "global",
                },
            ],
        }
        raw["fetch_llm"] = {
            "providers": [
                {"provider": "primary", "instance": "processing"},
                {"provider": "MyModel", "instance": "processing"},
            ]
        }
    else:
        providers["primary"]["instances"].append(unused_web())
    config = resolve_config(
        raw, builtin_definitions(), {**runtime_environment(), "OA_CONTACT": "tester@example.test"}
    )
    runtime = await Runtime.build(
        config,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: CountingAsyncClient(
            lambda _: pytest.fail("unexpected upstream request")
        ),
    )
    try:
        expected = (("alphaxiv", ("fetch",)), ("MyModel", ("web", "academic", "fetch")))
        assert tuple(
            (provider.name, tuple(item.interface for item in provider.instances))
            for provider in runtime.public_providers
        ) == (expected if visible else (("primary", ("web",)),))
        resolver = runtime.bindings.directory[InstanceKey("unpaywall", "doi")].target
        assert runtime.search_orchestrator._paper_resolver is runtime.bindings.resolver is resolver
        assert "MyModel" not in repr(runtime)
        with pytest.raises(AttributeError):
            item = runtime.public_providers[0].instances[0]
            item.interface = "web"  # type: ignore[misc]
        with pytest.raises(AttributeError):
            runtime.public_providers = ()  # type: ignore[misc]
    finally:
        await runtime.aclose()


async def test_runtime_assembles_migration_example_in_declaration_order(tmp_path: Path) -> None:
    data, _ = migration_example()
    config = resolve_config(data, builtin_definitions(), MIGRATION_ENV)
    clients: list[CountingAsyncClient] = []

    def factory(**kwargs: object) -> httpx.AsyncClient:
        client = CountingAsyncClient()
        clients.append(client)
        return client

    runtime = await Runtime.build(
        config, RuntimePaths.from_home(tmp_path), http_client_factory=factory
    )
    try:
        assert len(clients) == 3
        assert tuple(
            (provider.name, tuple(item.interface for item in provider.instances))
            for provider in runtime.public_providers
        ) == (
            ("deepseek", ("web", "fetch")),
            ("deepseek_llm", ("web", "academic", "fetch")),
            ("valyu", ("web", "academic", "fetch")),
            ("antigravity", ("web", "academic", "fetch")),
        )
        assert tuple(runtime.search_orchestrator._search_view) == (
            InstanceKey("deepseek", "web"),
            InstanceKey("deepseek_llm", "web"),
            InstanceKey("deepseek_llm", "academic"),
            InstanceKey("valyu", "web"),
            InstanceKey("valyu", "academic"),
            InstanceKey("antigravity", "web"),
            InstanceKey("antigravity", "academic"),
        )
        assert tuple(runtime.bindings.fetch_view) == (
            InstanceKey("valyu", "contents"),
            InstanceKey("deepseek", "fetch"),
            InstanceKey("deepseek_llm", "fetch"),
            InstanceKey("antigravity", "fetch"),
        )
        assert runtime.bindings.resolver is None
    finally:
        await runtime.aclose()
    assert all(client.close_calls == 1 for client in clients)
