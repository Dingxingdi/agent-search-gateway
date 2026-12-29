import asyncio
import json
import logging
import ssl
import tomllib
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing, asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from unittest.mock import AsyncMock

import httpx
import pytest

from agent_search_gateway import runtime
from agent_search_gateway.config.resolve import ResolvedConfig, resolve_config
from agent_search_gateway.contracts.execution import LLMInvocation, NativeAdapters
from agent_search_gateway.contracts.inputs import SearchInputs
from agent_search_gateway.contracts.instances import EndpointBinding, InstanceKey, NativeAdapter
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ConfigFailure, ExecutionFailure
from agent_search_gateway.fetch.sources import FetchScheduler
from agent_search_gateway.llm.stages import LLMStages
from agent_search_gateway.providers.llm.pooled import PooledLLMClient
from agent_search_gateway.providers.native.pooled import PooledAcademicProvider, PooledWebProvider
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime.bindings import bind_processing
from agent_search_gateway.url_normalization import normalize_url
from tests.runtime.conftest import configured_capacity, only_member
from tests.support.alphaxiv import AlphaXivRecorder
from tests.support.controlled import ControlledProvider, ManualClock
from tests.support.http import llm_text_response
from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML, unused_web
from tests.support.instance_gateway import HTTPHandler
from tests.support.mixed_llm import WireCall, mixed_runtime, mixed_toml, wire_bytes
from tests.support.unified_quotas import QuotaClock


def _providers(*, include_web: bool = False, **declarations: object) -> ResolvedConfig:
    return resolve_config(
        {
            "providers": {
                "model": {
                    "type": "llm",
                    "instances": [
                        {
                            "name": "processing",
                            "protocol": "openai",
                            "endpoint": "chat_completions",
                            "interface": "processing",
                            "model": "fixture",
                            "enabled": True,
                        },
                        *([unused_web()] if include_web else []),
                    ],
                    "credentials": [{"api_url": "https://model.test", "api_key_env": "MODEL"}],
                },
                **declarations,
            },
            "fetch_llm": {"providers": [{"provider": "model", "instance": "processing"}]},
        },
        builtin_definitions(),
        {"FIRST": "first", "SECOND": "second", "MODEL": "model", "CONTACT": "test@example.test"},
    )


def _credentials() -> list[dict[str, object]]:
    return [
        {"api_url": f"https://m{i}.test", "api_key_env": env, "max_concurrency": 1}
        for i, env in enumerate(("FIRST", "SECOND"))
    ]


@asynccontextmanager
async def _views(
    providers: ResolvedConfig,
    respond: HTTPHandler,
    *,
    timeout: float = 1,
) -> AsyncIterator[runtime.RuntimeBindings]:
    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    config = replace(providers, retry=RetryPolicy(1, 0, 0, timeout))
    async with aclosing(await runtime.build_bindings(config, http_client_factory=factory)) as views:
        yield views


def _processor(views: runtime.RuntimeBindings) -> PooledLLMClient:
    target = views.directory[InstanceKey("model", "processing")].target
    assert isinstance(target, PooledLLMClient)
    return target


_LLM_ROUTES = (
    ("openai", "chat_completions", "/v1/chat/completions"),
    ("openai", "responses", "/v1/responses"),
    ("anthropic", "messages", "/v1/messages"),
    ("gemini", "interactions", "/v1beta/interactions"),
)


async def test_mixed_llm_routes_send_one_request_per_protocol(tmp_path: Path) -> None:
    messages = [{"role": "system", "content": "Guide"}, {"role": "user", "content": "Question"}]
    expected = iter(_LLM_ROUTES)

    def respond(request: httpx.Request) -> httpx.Response:
        _, endpoint, path = next(expected)
        assert request.url.raw_path == path.encode()
        return llm_text_response(request, f"reply from {endpoint}")

    async with mixed_runtime(tmp_path, mixed_toml(), respond) as (assembled, calls):
        assert not calls
        for index, (protocol, endpoint, path) in enumerate(_LLM_ROUTES):
            name = f"web-{endpoint}"
            bound = assembled.bindings.search_view[InstanceKey("mixed", name)]
            assert (bound.resolved.protocol, bound.resolved.endpoint) == (protocol, endpoint)
            invocation = bound.resolved.invocation
            assert isinstance(invocation, LLMInvocation)
            assert isinstance(bound.target, PooledLLMClient)
            text = await bound.target.complete_text(invocation, messages)
            assert isinstance(text, str) and text == f"reply from {endpoint}"
            assert len(calls) == index + 1
            call = calls[index]
            assert (call.member, call.path) == ("ABAB"[index], path)
            call.check(endpoint, name, messages)
        assert len(calls) == 4


@pytest.mark.parametrize(
    ("protocol", "endpoint"),
    [
        (other, endpoint)
        for protocol, endpoint, _ in _LLM_ROUTES
        for other in ("openai", "anthropic", "gemini")
        if other != protocol
    ],
)
def test_mixed_llm_rejects_mismatched_protocol(protocol: str, endpoint: str) -> None:
    mixed = tomllib.loads(mixed_toml())["providers"]["mixed"]
    row = next(item for item in mixed["instances"] if item["name"] == f"web-{endpoint}")
    row["protocol"] = protocol
    with pytest.raises(ConfigFailure, match="unsupported LLM provider protocol/endpoint"):
        _providers(mixed=mixed)


def test_mixed_llm_observer_rejects_duplicate_model() -> None:
    messages = [{"role": "system", "content": "Guide"}, {"role": "user", "content": "Question"}]
    valid = wire_bytes("responses", "chosen", messages)
    changed = b'{"model":"wrong",' + valid[1:]
    call = WireCall("A", "/v1/responses", frozenset({"authorization"}), changed)
    with pytest.raises(AssertionError, match="duplicate JSON field"):
        call.check("responses", "chosen", messages)


@pytest.mark.parametrize(
    ("strategy", "next_host"), [("round_robin", "m1.test"), ("fill_first", "m0.test")]
)
async def test_mixed_instances_share_round_robin_and_cooldown(
    monkeypatch: pytest.MonkeyPatch, strategy: str, next_host: str
) -> None:
    clock = QuotaClock(monkeypatch)
    first, second = _credentials()
    first["min_interval_seconds"] = 3
    mixed = tomllib.loads(mixed_toml())["providers"]["mixed"]
    mixed.update(credential_strategy=strategy, credentials=[first, second])
    peer = {**mixed, "credentials": [{**first, "api_url": "https://peer.test"}]}
    providers = _providers(mixed=mixed, peer=peer)
    held = ControlledProvider()
    sent: list[tuple[str, str, float]] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.host, request.url.path, clock.now))
        if len(sent) == 1:
            return httpx.Response(429, headers={"Retry-After": "10"})
        reply = llm_text_response(request, "ok")
        return await held.run(reply) if request.url.host == "peer.test" else reply

    async with _views(providers, respond, timeout=30) as views, asyncio.timeout(3):

        async def send(endpoint: str, provider: str = "mixed") -> None:
            bound = views.search_view[InstanceKey(provider, f"web-{endpoint}")]
            invocation = bound.resolved.invocation
            assert isinstance(invocation, LLMInvocation)
            assert isinstance(bound.target, PooledLLMClient)
            messages = [{"role": "user", "content": "q"}]
            assert await bound.target.complete_text(invocation, messages) == "ok"

        await send("chat_completions")
        await clock.advance_to(3)
        async with asyncio.TaskGroup() as group:
            group.create_task(send("messages", "peer"))
            await clock.wait_until_sleeping(10)
            # The ordinary interval expired, but the 429 still blocks the first key.
            await send("responses")
            await _processor(views).complete_text(
                LLMInvocation("model", "fixture"), [{"role": "user", "content": "q"}]
            )
            assert sent == [
                ("m0.test", "/v1/chat/completions", 0),
                ("m1.test", "/v1/chat/completions", 0),
                ("m1.test", "/v1/responses", 3),
                ("model.test", "/v1/chat/completions", 3),
            ]
            await clock.advance_to(10)
            await held.entered.wait()
            await clock.advance_to(13)
            # Only the peer's logical lease now prevents using the first key.
            await send("interactions")
            held.release.set()

        await send("messages")
        async with asyncio.TaskGroup() as group:
            group.create_task(send("responses", "peer"))
            await clock.wait_until_sleeping(16)
            await clock.advance_to(16)
        await clock.advance_to(19)
        # Both keys are now eligible. The last mixed call used the first key.
        await send("responses")
        assert sent[4:] == [
            ("peer.test", "/v1/messages", 10),
            ("m1.test", "/v1beta/interactions", 13),
            ("m0.test", "/v1/messages", 13),
            ("peer.test", "/v1/responses", 16),
            (next_host, "/v1/responses", 19),
        ]
        assert not clock.sleepers


@pytest.mark.parametrize("prior_failure", [False, True])
async def test_shared_quota_race_spends_only_the_remaining_selection_budget(
    prior_failure: bool, caplog: pytest.LogCaptureFixture
) -> None:
    shared = {
        "api_key_env": "FIRST",
        "max_concurrency": 2,
        "rate_limits": [{"requests": 1, "period_seconds": 4}],
    }
    credentials = [{**shared, "api_url": "https://native.test"}]
    if prior_failure:
        credentials.insert(0, _credentials()[1])
    providers = _providers(
        model={
            "type": "llm",
            "instances": [
                {
                    "name": "processing",
                    "protocol": "openai",
                    "endpoint": "chat_completions",
                    "interface": "processing",
                    "model": "fixture",
                    "enabled": True,
                }
            ],
            "credentials": [{**shared, "api_url": "https://model.test"}],
        },
        valyu={
            "credentials": credentials,
            "instances": [
                {"name": "search", "endpoint": "search", "enabled": True, "interface": "academic"}
            ],
        },
    )
    clock = ManualClock()
    sleeping = asyncio.Event()
    selected = asyncio.Event()
    resume = asyncio.Event()
    sent: list[tuple[str, float]] = []

    async def sleep(delay: float) -> None:
        sleeping.set()
        await clock.sleep(delay)

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.host, clock.now))
        if request.url.host == "m1.test":
            return httpx.Response(400, json={})
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "done"}, "finish_reason": "stop"}]}
        )

    async def search(member: NativeAdapters) -> None:
        if not prior_failure or sent:
            selected.set()
            await resume.wait()
        await member.require_academic(("search", "academic")).search("topic")

    async with _views(providers, respond, timeout=5) as views, asyncio.timeout(2):
        llm = _processor(views)
        one, two = await llm.try_reserve(), await llm.try_reserve()
        assert one is not None and two is not None
        gate = one.member.rate
        assert gate is not None
        academic = views.search_view[InstanceKey("valyu", "search")].target
        assert isinstance(academic, PooledAcademicProvider)
        pool = academic._pool
        pool._monotonic = gate._monotonic = clock.monotonic
        pool._sleep = gate._sleep = sleep
        caplog.set_level(logging.DEBUG, logger="agent_search_gateway.providers.http")
        task = asyncio.create_task(pool.invoke(search))
        try:
            await sleeping.wait()
            sleeping.clear()
            await clock.advance_to(3)
            await asyncio.gather(one.release(), two.release())
            await selected.wait()
            await llm.complete_text(
                LLMInvocation("model", "fixture"), [{"role": "user", "content": "q"}]
            )
            resume.set()
            await sleeping.wait()
            assert list(clock.sleepers.values()) == [5]
            await clock.advance_to(5)
            with pytest.raises(ExecutionFailure) as failure:
                await task
            if prior_failure:
                assert "HTTP status 400" in str(failure.value)
            else:
                assert failure.value.reason == "rate_limit_wait_timeout"
            waits = [
                vars(record)["gateway_fields"]
                for record in caplog.records
                if getattr(record, "gateway_event", None) == "rate_limit_wait_timeout"
            ]
            assert [wait["elapsed_ms"] for wait in waits] == [5000]
            assert gate.next_available_in_seconds() == 2
            expected = [("m1.test", 0)] if prior_failure else []
            assert sent == [*expected, ("model.test", 3)]
            assert one.member.capacity is not None and one.member.capacity.in_use == 0
            assert not clock.sleepers
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await asyncio.gather(one.release(), two.release())


async def test_duplicate_key_cannot_bypass_cooldown_but_another_key_can_send() -> None:
    first, other = _credentials()
    providers = _providers(
        valyu={
            "credentials": [first, {**first, "api_url": "https://alias.test"}, other],
            "instances": [
                {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
            ],
        }
    )
    hosts: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if len(hosts) == 1:
            return httpx.Response(429, headers={"Retry-After": "60"})
        return httpx.Response(200, json={"success": True, "results": []})

    async with _views(providers, respond) as views, asyncio.timeout(2):
        provider = views.search_view[InstanceKey("valyu", "search")].target
        assert isinstance(provider, PooledWebProvider)
        await provider.search("fallback")
        await provider.search("next")
    assert hosts == ["m0.test", "m1.test", "m1.test"]


def _native_config(
    *, order: list[dict[str, str]] | None = None, include_web: bool = False, **providers: object
) -> ResolvedConfig:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    data["providers"].update(providers)
    if include_web:
        data["providers"]["local"]["instances"].append(unused_web())
    if order is not None:
        data["fetch"] = {"order": order}
    config = resolve_config(
        data,
        builtin_definitions(),
        {"FIRST": "first", "SECOND": "second", "POST_KEY": "model", "CONTACT": "a@test.org"},
    )
    # Exercise just the Native allocation boundary, excluding the mandatory processor.
    return replace(config, providers=config.providers[1:])


def _valyu_config(strategy: str) -> ResolvedConfig:
    return _native_config(
        valyu={
            "credentials": _credentials(),
            "credential_strategy": strategy,
            "instances": [
                {
                    "name": "search",
                    "interface": "web",
                    "endpoint": "search",
                    "enabled": True,
                    "extra_body": {"max_num_results": 4},
                },
                {
                    "endpoint": "search",
                    "name": "papers",
                    "interface": "academic",
                    "enabled": True,
                    "extra_body": {"max_num_results": 5},
                },
                {
                    "name": "contents",
                    "interface": "fetch",
                    "endpoint": "contents",
                    "enabled": True,
                    "extra_body": {"max_price": 2},
                },
            ],
        }
    )


@asynccontextmanager
async def _valyu_targets(
    config: ResolvedConfig, respond: Callable[[httpx.Request], httpx.Response]
) -> AsyncIterator[tuple[PooledWebProvider, PooledAcademicProvider, PooledWebProvider]]:
    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    async with aclosing(await runtime.build_bindings(config, http_client_factory=factory)) as views:
        web, papers, fetch = (entry.target for entry in views.directory.values())
        assert isinstance(web, PooledWebProvider)
        assert isinstance(papers, PooledAcademicProvider)
        assert isinstance(fetch, PooledWebProvider)
        assert web._pool is papers._pool is fetch._pool
        yield web, papers, fetch


async def test_valyu_rotates_web_academic_and_fetch_on_one_cursor() -> None:
    config = _valyu_config("round_robin")
    url = normalize_url("https://source.test/article")
    sent: list[tuple[str, str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.host, request.url.path, json.loads(request.content)))
        results = []
        if request.url.path == "/v1/contents":
            results.append({"url": str(url), "status": "success", "content": "text"})
        return httpx.Response(200, json={"success": True, "results": results})

    async with _valyu_targets(config, respond) as (web, academic, fetch):
        assert await web.search("topic") == []
        assert await academic.search("paper") == []
        assert (await fetch.fetch(url)).raw_content == "text"
    assert sent == [
        ("m0.test", "/v1/search", {"query": "topic", "search_type": "web", "max_num_results": 4}),
        (
            "m1.test",
            "/v1/search",
            {
                "query": "paper",
                "search_type": "proprietary",
                "included_sources": ["academic"],
                "max_num_results": 5,
            },
        ),
        (
            "m0.test",
            "/v1/contents",
            {
                "urls": [str(url)],
                "summary": False,
                "screenshot": False,
                "async": False,
                "max_price": 2,
            },
        ),
    ]


async def test_fill_first_uses_second_member_only_while_first_is_reserved() -> None:
    config = _valyu_config("fill_first")
    hosts: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return httpx.Response(200, json={"success": True, "results": []})

    async with _valyu_targets(config, respond) as (web, academic, fetch):
        await web.search("one")
        first = await fetch.try_reserve_fetch()
        assert first is not None and first.index == 0
        try:
            await academic.search("two")
        finally:
            await first.release()
        await academic.search("three")
    assert hosts == ["m0.test", "m1.test", "m0.test"]


async def test_alphaxiv_shares_paper_and_content_cursor_without_web_search() -> None:
    config = _native_config(
        alphaxiv={
            "credentials": _credentials(),
            "instances": [
                {
                    "name": "lookup_paper",
                    "interface": "academic",
                    "endpoint": "lookup_paper",
                    "enabled": True,
                },
                {
                    "name": "discover_papers",
                    "interface": "academic",
                    "endpoint": "discover_papers",
                    "enabled": True,
                    "extra_body": {"difficulty": 5},
                },
                {
                    "name": "get_paper_content",
                    "interface": "fetch",
                    "endpoint": "get_paper_content",
                    "enabled": True,
                },
            ],
        }
    )
    recorder = AlphaXivRecorder()

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(recorder))

    async with aclosing(await runtime.build_bindings(config, http_client_factory=factory)) as views:
        lookup, discover = (entry.target for entry in views.search_view.values())
        (fetch,) = (entry.target for entry in views.fetch_view.values())
        assert isinstance(lookup, PooledAcademicProvider)
        assert isinstance(discover, PooledAcademicProvider)
        assert isinstance(fetch, PooledWebProvider)
        inputs = SearchInputs("topic", "Question?", ("topic",))
        assert len(await lookup.search("topic")) == 1
        url = normalize_url("https://arxiv.org/abs/2401.12345")
        assert fetch.supports_url(url) and not fetch.supports_url(normalize_url("https://test.org"))
        assert (await fetch.fetch(url)).raw_content == "Synthetic paper text."
        bound = discover.bind_prepared_search(inputs, discover.prepare_search_options(None))
        assert bound is not None
        assert len(await discover.search(bound.query, effective_options=bound.options)) == 1
    assert [(call.request.url.host, call.name) for call in recorder.calls] == [
        ("m0.test", "lookup_paper"),
        ("m1.test", "get_paper_content"),
        ("m0.test", "discover_papers"),
    ]
    assert recorder.calls[2].arguments == {
        "keywords": ["topic"],
        "question": "Question?",
        "difficulty": 5,
    }


async def test_resolver_cache_and_processing_pool_are_local_to_each_assembly() -> None:
    providers = _providers(
        include_web=True,
        unpaywall={
            "credentials": [{"contact_email_env": "CONTACT"}],
            "instances": [
                {"name": "doi", "interface": "resolve", "endpoint": "doi", "enabled": True}
            ],
        },
    )
    sends: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sends.append(request.url.host)
        return httpx.Response(404)

    async with _views(providers, respond) as first, _views(providers, respond) as second:
        assert not sends
        for views in (first, second):
            assert tuple(views.search_view) == (InstanceKey("model", "unused-web"),)
            assert not views.fetch_view
            assert views.resolver is not None
            for _ in range(2):
                assert await views.resolver.resolve("10.1234/example") is None
        assert sends == ["api.unpaywall.org"] * 2
        one = await _processor(first).try_reserve()
        two = await _processor(second).try_reserve()
        assert one is not None and two is not None
        try:
            assert one.member.rate is not two.member.rate
        finally:
            await one.release()
            await two.release()


async def test_equal_keys_share_quota_but_keep_clients_cursors_and_retry_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    providers = _providers(
        model={
            "type": "llm",
            "use_proxy": False,
            "credentials": [
                {**member, "api_url": f"https://llm{i}.test"}
                for i, member in enumerate(_credentials())
            ],
            "instances": [
                {
                    "name": "web",
                    "interface": "web",
                    "protocol": "openai",
                    "endpoint": "chat_completions",
                    "enabled": True,
                    "model": "fixture",
                },
                {
                    "name": "processing",
                    "protocol": "openai",
                    "endpoint": "chat_completions",
                    "enabled": True,
                    "interface": "processing",
                    "model": "fixture",
                },
            ],
        },
        valyu={
            "credentials": _credentials(),
            "instances": [
                {"name": "contents", "interface": "fetch", "endpoint": "contents", "enabled": True},
                {"name": "search", "interface": "web", "endpoint": "search", "enabled": True},
            ],
        },
    )
    direct = ssl.create_default_context()
    routes: list[bool] = []
    sends: list[tuple[int, str, bool]] = []

    def factory(**kwargs: object) -> httpx.AsyncClient:
        index = len(routes)
        if kwargs.get("trust_env") is False:
            assert kwargs["verify"] is direct
            routes.append(False)
        else:
            assert "verify" not in kwargs
            routes.append(True)

        def respond(request: httpx.Request) -> httpx.Response:
            if index < 2:
                auth_ok = request.headers.get("authorization") == "Bearer first"
                sends.append((index, request.url.host, auth_ok))
                if len(sends) == 1:
                    return httpx.Response(503, json={"error": "retry"})
                return httpx.Response(
                    200,
                    json={
                        "choices": [{"message": {"content": "done"}, "finish_reason": "stop"}],
                    },
                )
            auth_ok = request.headers.get("x-api-key") == "first"
            sends.append((index, request.url.host, auth_ok))
            return httpx.Response(200, json={"success": True, "results": []})

        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    monkeypatch.setattr(runtime.bindings, "_prepare_direct_ssl_context", lambda: direct)
    config = replace(providers, retry=RetryPolicy(2, 0, 0, 1))
    async with aclosing(await runtime.build_bindings(config, http_client_factory=factory)) as views:
        assert routes == [False, False, True, True]
        llm = _processor(views)
        invocation = LLMInvocation("model", "fixture")
        assert await llm.complete_text(invocation, [{"role": "user", "content": "q"}]) == "done"
        web = views.search_view[InstanceKey("valyu", "search")].target
        assert isinstance(web, PooledWebProvider)
        await web.search("topic")
        assert sends == [(0, "llm0.test", True), (0, "llm0.test", True), (2, "m0.test", True)]
        fetch = views.fetch_view[InstanceKey("valyu", "contents")].target
        assert isinstance(fetch, PooledWebProvider)
        native = await fetch.try_reserve_fetch()
        assert native is not None and native.index == 1
        try:
            other = await llm.try_reserve()
            assert other is not None and other.index == 0
            await other.release()
        finally:
            await native.release()
        same = await llm.try_reserve()
        assert same is not None and same.index == 1
        assert same.member.rate is native.member.rate and same.member.rate is not None
        await same.release()


@pytest.mark.parametrize("cancel", [False, True])
async def test_partial_assembly_closes_each_allocated_client_once(cancel: bool) -> None:
    providers = _providers(
        valyu={
            "credentials": _credentials(),
            "instances": [
                {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
            ],
        }
    )
    closed: list[int] = []
    clients: list[httpx.AsyncClient] = []
    allocated = asyncio.Event()

    class Transport(httpx.MockTransport):
        def __init__(self, index: int):
            super().__init__(lambda request: httpx.Response(200))
            self.index = index

        async def aclose(self) -> None:
            closed.append(self.index)

    def factory(**kwargs: object) -> httpx.AsyncClient:
        if len(clients) == 2 and not cancel:
            raise RuntimeError("factory failed")
        client = httpx.AsyncClient(transport=Transport(len(clients)))
        clients.append(client)
        if len(clients) == 2:
            allocated.set()
        return client

    task = asyncio.create_task(runtime.build_bindings(providers, http_client_factory=factory))
    if cancel:
        await allocated.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(RuntimeError, match="factory failed"):
            await task
    assert sorted(closed) == [0, 1]


async def test_tavily_search_and_extract_instances_rotate_one_pool() -> None:
    config = _native_config(
        order=[{"provider": "tavily", "instance": "advanced"}],
        tavily={
            "credentials": _credentials(),
            "instances": [
                {
                    "interface": "web",
                    "endpoint": "search",
                    "name": "fast",
                    "enabled": True,
                    "extra_body": {"search_depth": "basic"},
                },
                {
                    "interface": "web",
                    "endpoint": "search",
                    "name": "deep",
                    "enabled": True,
                    "extra_body": {"search_depth": "advanced"},
                },
                {"interface": "web", "endpoint": "search", "enabled": False, "name": "off"},
                {
                    "interface": "fetch",
                    "endpoint": "extract",
                    "name": "basic",
                    "enabled": True,
                    "extra_body": {"extract_depth": "basic"},
                },
                {
                    "interface": "fetch",
                    "endpoint": "extract",
                    "name": "advanced",
                    "enabled": True,
                    "extra_body": {"extract_depth": "advanced"},
                },
            ],
        },
    )
    url = normalize_url("https://source.test/article")
    sent: list[tuple[int, str, str, object]] = []
    clients: list[httpx.AsyncClient] = []

    def factory(**kwargs: object) -> httpx.AsyncClient:
        index = len(clients)

        def respond(request: httpx.Request) -> httpx.Response:
            sent.append((index, request.url.host, request.url.path, json.loads(request.content)))
            results = (
                [] if request.url.path == "/search" else [{"url": str(url), "raw_content": "text"}]
            )
            return httpx.Response(200, json={"results": results})

        clients.append(httpx.AsyncClient(transport=httpx.MockTransport(respond)))
        return clients[-1]

    bindings = await runtime.build_bindings(config, http_client_factory=factory)
    try:
        assert len(clients) == 2 and not sent
        keys = tuple(InstanceKey("tavily", name) for name in ("fast", "deep", "basic", "advanced"))
        assert tuple(bindings.directory) == keys
        assert tuple(bindings.search_view) == keys[:2]
        assert tuple(bindings.fetch_view) == (keys[3], keys[2])
        for view in (bindings.directory, bindings.fetch_view, bindings.search_view):
            assert isinstance(view, MappingProxyType)
        for key in keys:
            bound = bindings.directory[key]
            assert bound.resolved.key == key
            assert isinstance(bound.target, PooledWebProvider)
            if bound.resolved.interface == "web":
                assert await bound.target.search("q") == []
            else:
                assert (await bound.target.fetch(url)).raw_content == "text"
    finally:
        await bindings.aclose()
    assert all(client.is_closed for client in clients)
    assert sent == [
        (0, "m0.test", "/search", {"query": "q", "search_depth": "basic"}),
        (1, "m1.test", "/search", {"query": "q", "search_depth": "advanced"}),
        (0, "m0.test", "/extract", {"urls": [str(url)], "extract_depth": "basic"}),
        (1, "m1.test", "/extract", {"urls": [str(url)], "extract_depth": "advanced"}),
    ]


async def test_resolver_only_cache_and_cursor_are_local_to_each_build() -> None:
    config = _native_config(
        include_web=True,
        unpaywall={
            "credentials": [
                {"contact_email_env": "CONTACT", "api_url": f"https://oa{i}.test"} for i in range(2)
            ],
            "instances": [
                {"interface": "resolve", "endpoint": "doi", "name": "oa", "enabled": True}
            ],
        },
        tavily={
            "instances": [
                {"name": "search", "interface": "web", "endpoint": "search", "enabled": False}
            ]
        },
    )
    clients: list[httpx.AsyncClient] = []
    sends: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sends.append(request.url.host)
        return httpx.Response(404)

    def factory(**kwargs: object) -> httpx.AsyncClient:
        clients.append(httpx.AsyncClient(transport=httpx.MockTransport(respond)))
        return clients[-1]

    async with (
        aclosing(await runtime.build_bindings(config, http_client_factory=factory)) as first,
        aclosing(await runtime.build_bindings(config, http_client_factory=factory)) as second,
    ):
        assert len(clients) == 4 and not sends
        for views in (first, second):
            assert not views.search_view and not views.fetch_view
            assert views.resolver is not None
            assert views.directory[InstanceKey("unpaywall", "oa")].target is views.resolver
            for _ in range(2):
                assert await views.resolver.resolve("10.1234/example") is None
            await views.aclose()
            if views is first:
                assert [client.is_closed for client in clients] == [True, True, False, False]
    assert sends == ["oa0.test", "oa0.test"]
    assert all(client.is_closed for client in clients)


@pytest.mark.parametrize("failure", ["factory", "adapter", "cancel"])
async def test_native_partial_allocation_preserves_failure_and_closes_once(failure: str) -> None:
    config = _valyu_config("round_robin")
    clients: list[AsyncMock] = []
    original = ValueError("synthetic failure")

    def factory(**kwargs: object) -> httpx.AsyncClient:
        if failure == "factory" and clients:
            raise original
        client = AsyncMock(spec=httpx.AsyncClient)
        client.aclose.side_effect = RuntimeError("close error")
        clients.append(client)
        return client

    provider = config.providers[0]
    search, *others = provider.instances
    binding = search.binding
    assert isinstance(binding, EndpointBinding)

    def adapter(**kwargs: object) -> NativeAdapter:
        if len(clients) == 2:
            if failure == "cancel":
                task = asyncio.current_task()
                assert task is not None
                task.cancel()
            else:
                raise original
        return binding.factory(**kwargs)

    search = replace(search, binding=replace(binding, factory=adapter))
    config = replace(config, providers=(replace(provider, instances=(search, *others)),))
    task = asyncio.create_task(runtime.build_bindings(config, http_client_factory=factory))
    if failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(ValueError) as caught:
            await task
        assert caught.value is original
    assert len(clients) == (1 if failure == "factory" else 2)
    for client in clients:
        client.aclose.assert_awaited_once_with()


async def test_native_key_shares_gates_but_not_clients_or_instance_defaults(
    caplog: pytest.LogCaptureFixture,
) -> None:
    credential = _credentials()[0]
    config = _native_config(
        tavily={
            "credentials": [credential],
            "use_proxy": False,
            "instances": [
                *(
                    {
                        "endpoint": "search",
                        "interface": "web",
                        "enabled": True,
                        "name": name,
                        "extra_body": {"include_domains": [domain]},
                    }
                    for name, domain in (("first", "a.test"), ("second", "b.test"))
                ),
                {"endpoint": "extract", "name": "extract", "interface": "fetch", "enabled": True},
            ],
        },
        valyu={
            "credentials": [credential],
            "instances": [
                {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
            ],
        },
    )
    routes: list[bool] = []

    def factory(**kwargs: object) -> httpx.AsyncClient:
        routes.append(kwargs.get("trust_env") is not False)
        return httpx.AsyncClient(transport=httpx.MockTransport(lambda request: pytest.fail()))

    async with aclosing(await runtime.build_bindings(config, http_client_factory=factory)) as views:
        assert routes == [False, True]
        first, second, fetch, other = (item.target for item in views.directory.values())
        assert isinstance(first, PooledWebProvider)
        assert isinstance(second, PooledWebProvider)
        assert isinstance(fetch, PooledWebProvider)
        assert isinstance(other, PooledWebProvider)
        assert only_member(first) is only_member(second) is only_member(fetch)
        assert only_member(other) is not only_member(first)
        assert configured_capacity(first) is configured_capacity(other)
        assert only_member(first).rate is only_member(other).rate is not None
        endpoints = only_member(first).adapter.endpoints
        assert tuple(endpoints) == (("search", "web"), ("extract", "fetch"))
        assert endpoints["search", "web"]._http is endpoints["extract", "fetch"]._http
        override = first.prepare_options("search", {"max_results": 5})
        assert override.values == {"include_domains": ["a.test"], "max_results": 5}
        domains = override.values["include_domains"]
        assert isinstance(domains, list)
        domains.append("mutation.test")
        assert first.prepare_options("search", {}).values == {"include_domains": ["a.test"]}
        assert second.prepare_options("search", {}).values == {"include_domains": ["b.test"]}
        caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
        ticket = await fetch.try_reserve_fetch()
        assert ticket is not None
        try:
            assert configured_capacity(other).in_use == 1
        finally:
            await ticket.release()
        assert configured_capacity(other).in_use == 0
        (acquired,) = _events(caplog, "quota_acquired")
        (released,) = _events(caplog, "quota_released")
        assert acquired["instance"] == released.get("instance") == "extract"


async def test_shared_key_cooldown_follows_the_actual_instance_across_providers(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock = QuotaClock(monkeypatch)
    shared, independent = _credentials()
    config = _native_config(
        tavily={
            "credentials": [shared],
            "instances": [
                {"endpoint": "search", "interface": "web", "enabled": True, "name": name}
                for name in ("fast", "deep")
            ],
        },
        valyu={
            "credentials": [shared],
            "instances": [
                {"interface": "web", "endpoint": "search", "enabled": True, "name": "peer"}
            ],
        },
        exa={
            "credentials": [independent],
            "instances": [
                {"interface": "web", "endpoint": "search", "enabled": True, "name": "free"}
            ],
        },
    )
    config = replace(config, retry=RetryPolicy(1, 0, 0, 30))
    reading, resume = asyncio.Event(), asyncio.Event()
    sent: list[tuple[str, float]] = []

    class SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            reading.set()
            await resume.wait()
            yield b"{}"

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append((json.loads(request.content)["query"], clock.now))
        if len(sent) == 1:
            return httpx.Response(429, headers={"Retry-After": "10"}, stream=SlowBody())
        return httpx.Response(200, json={"success": True, "results": []})

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    async with aclosing(await runtime.build_bindings(config, http_client_factory=factory)) as views:
        fast, deep, peer, free = (bound.target for bound in views.search_view.values())
        assert isinstance(fast, PooledWebProvider)
        assert isinstance(deep, PooledWebProvider)
        assert isinstance(peer, PooledWebProvider)
        assert isinstance(free, PooledWebProvider)
        async with asyncio.timeout(3), asyncio.TaskGroup() as group:

            async def limited() -> None:
                with pytest.raises(ExecutionFailure, match="429"):
                    await fast.search("first")

            group.create_task(limited())
            await reading.wait()
            await clock.advance_to(1)
            group.create_task(deep.search("second"))
            group.create_task(peer.search("other"))
            await clock.wait_until_sleeping(10)
            await clock.wait_until_sleeping(10)
            await free.search("independent")
            assert sent == [("first", 0), ("independent", 1)]
            await clock.advance_to(10)
            # Both wake up while the body still owns the single shared slot.
            await clock.wait_until_sleeping(31)
            await clock.wait_until_sleeping(31)
            waits = _events(caplog, "credential_waiting")
            resume.set()
        assert sorted(sent[2:]) == [("other", 10), ("second", 10)]
        assert not clock.sleepers
        assert configured_capacity(fast).max_observed_in_use == 1
        assert configured_capacity(fast).in_use == 0

    for reason in ("rate", "capacity"):
        assert sorted(
            (w["provider"], w.get("instance")) for w in waits if w["reason"] == reason
        ) == [("tavily", "deep"), ("valyu", "peer")]


def _events(caplog: pytest.LogCaptureFixture, event: str) -> list[dict[str, object]]:
    return [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == event
    ]


@pytest.mark.parametrize("failure", [408, 429, 503, "transport"])
async def test_retries_precede_member_and_instance_fallback(
    failure: int | str, caplog: pytest.LogCaptureFixture
) -> None:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    data["providers"]["local"]["credentials"][0]["max_concurrency"] = 1
    data["providers"]["tavily"] = {
        "credentials": _credentials(),
        "instances": [
            {"endpoint": "extract", "interface": "fetch", "enabled": True, "name": name}
            for name in ("basic", "advanced")
        ],
    }
    config = resolve_config(
        data, builtin_definitions(), {"FIRST": "a", "SECOND": "b", "POST_KEY": "a"}
    )
    config = replace(config, retry=RetryPolicy(2, 0, 0, 1))
    url = normalize_url("https://example.org/article")
    sent: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.host)
        if len(sent) <= 2:
            if isinstance(failure, str):
                raise httpx.ReadError("interrupted")
            return httpx.Response(failure)
        if len(sent) == 3:
            return httpx.Response(400)
        if len(sent) == 4:
            return httpx.Response(200, json={"results": [{"url": url, "raw_content": "body"}]})
        return llm_text_response(request, '{"ok":true}')

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    async with aclosing(await runtime.build_bindings(config, http_client_factory=factory)) as views:
        processing = bind_processing(views.directory, config.fetch_llm, request_timeout_seconds=1)
        scheduler = FetchScheduler(views.fetch_view, LLMStages(fetch_scheduler=processing))
        async with asyncio.timeout(3):
            outcome = await scheduler.fetch_until_accepted(url, prepared={})
            assert outcome.kind == "accepted"
    assert sent == ["m0.test", "m0.test", "m1.test", "m0.test", "post.test"]
    assert [e.get("instance") for e in _events(caplog, "provider_selected")] == [
        "basic",
        "advanced",
    ]
    assert [e.get("instance") for e in _events(caplog, "http_retrying")] == ["basic"]
    assert [e.get("instance") for e in _events(caplog, "credential_fallback")] == ["basic"]
    assert [
        (e.get("instance"), e["credential_index"]) for e in _events(caplog, "credential_selected")
    ] == [("basic", 0), ("basic", 1), ("advanced", 0), ("A", 0)]
    attempts = _events(caplog, "http_attempt_started")
    assert [(e.get("instance"), e["attempt"]) for e in attempts] == [
        ("basic", 1),
        ("basic", 2),
        ("basic", 1),
        ("advanced", 1),
        ("A", 1),
    ]
    assert [e.get("instance") for e in _events(caplog, "rate_gate_acquired")] == [
        e["instance"] for e in attempts
    ]
