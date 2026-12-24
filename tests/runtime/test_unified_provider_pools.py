import asyncio
import json
import logging
import ssl
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import httpx
import pytest

from agent_search_gateway.contracts.execution import LLMInvocation, NativeAdapters
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ExecutionFailure
from agent_search_gateway.provider_config import ProviderSet, resolve_providers
from agent_search_gateway.providers.academic.defaults import (
    build_default_academic_registry,
    build_default_oa_resolver_registry,
)
from agent_search_gateway.providers.defaults import build_default_registry
from agent_search_gateway.runtime import _HTTPAssembly, _HTTPViews, _RuntimeResources
from agent_search_gateway.url_normalization import normalize_url
from tests.support.alphaxiv import read_call, tool_response
from tests.support.controlled import ManualClock


def _providers(**declarations: object) -> ProviderSet:
    return resolve_providers(
        {
            "providers": {
                "model": {
                    "type": "llm",
                    "protocol": "openai",
                    "api_endpoint": "chat_completions",
                    "credentials": [{"api_url": "https://model.test", "api_key_env": "MODEL"}],
                },
                **declarations,
            },
            "fetch_llm": {"providers": [{"provider": "model", "model": "fixture"}]},
        },
        build_default_registry(),
        {"FIRST": "first", "SECOND": "second", "MODEL": "model", "CONTACT": "test@example.test"},
        academic_registry=build_default_academic_registry(),
        oa_resolver_registry=build_default_oa_resolver_registry(),
    )


def _credentials() -> list[dict[str, object]]:
    return [
        {"api_url": f"https://m{i}.test", "api_key_env": env, "max_concurrency": 1}
        for i, env in enumerate(("FIRST", "SECOND"))
    ]


@asynccontextmanager
async def _views(
    providers: ProviderSet,
    respond: Callable[[httpx.Request], httpx.Response],
    *,
    timeout: float = 1,
) -> AsyncIterator[_HTTPViews]:
    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    resources = _RuntimeResources()
    assembly = _HTTPAssembly(resources, factory, None, RetryPolicy(1, 0, 0, timeout))
    try:
        yield await assembly.build_views(providers.providers, request_body_bytes=131072)
    finally:
        await resources.aclose()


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
            "protocol": "openai",
            "api_endpoint": "chat_completions",
            "credentials": [{**shared, "api_url": "https://model.test"}],
        },
        valyu={
            "credentials": credentials,
            "academic": {"enabled": True},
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
        await member.require_academic().search("topic")

    async with _views(providers, respond, timeout=5) as views, asyncio.timeout(2):
        llm = views.llm["model"]
        one, two = await llm.try_reserve(), await llm.try_reserve()
        assert one is not None and two is not None
        gate = one.member.rate
        assert gate is not None
        pool = views.academic["valyu"]._pool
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
            "web": {"enabled": True},
        }
    )
    hosts: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if len(hosts) == 1:
            return httpx.Response(429, headers={"Retry-After": "60"})
        return httpx.Response(200, json={"success": True, "results": []})

    async with _views(providers, respond) as views, asyncio.timeout(2):
        provider = views.web["valyu"]
        await provider.search("fallback")
        await provider.search("next")
    assert hosts == ["m0.test", "m1.test", "m1.test"]


async def test_valyu_rotates_web_academic_and_fetch_on_one_cursor() -> None:
    providers = _providers(
        valyu={
            "credentials": _credentials(),
            "web": {"enabled": True, "extra_body": {"max_num_results": 4}},
            "academic": {"enabled": True, "extra_body": {"max_num_results": 5}},
            "fetch": {"enabled": True, "extra_body": {"max_price": 2}},
        }
    )
    url = normalize_url("https://source.test/article")
    sent: list[tuple[str, str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.host, request.url.path, json.loads(request.content)))
        results = []
        if request.url.path == "/v1/contents":
            results.append({"url": str(url), "status": "success", "content": "text"})
        return httpx.Response(200, json={"success": True, "results": results})

    async with _views(providers, respond) as views:
        assert await views.web["valyu"].search("topic") == []
        assert await views.academic["valyu"].search("paper") == []
        assert (await views.fetch["valyu"].fetch(url)).raw_content == "text"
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
    providers = _providers(
        valyu={
            "credentials": _credentials(),
            "credential_strategy": "fill_first",
            "web": {"enabled": True},
            "academic": {"enabled": True},
            "fetch": {"enabled": True},
        }
    )
    hosts: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return httpx.Response(200, json={"success": True, "results": []})

    async with _views(providers, respond) as views:
        await views.web["valyu"].search("one")
        first = await views.fetch["valyu"].try_reserve_fetch()
        assert first is not None and first.index == 0
        try:
            await views.academic["valyu"].search("two")
        finally:
            await first.release()
        await views.academic["valyu"].search("three")
    assert hosts == ["m0.test", "m1.test", "m0.test"]


async def test_alphaxiv_shares_paper_and_content_cursor_without_web_search() -> None:
    providers = _providers(
        alphaxiv={
            "credentials": _credentials(),
            "academic": {"enabled": True, "extra_body": {"difficulty": 5}},
            "fetch": {"enabled": True},
        }
    )
    calls: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        tool = read_call(request).name
        calls.append((request.url.host, tool))
        if tool == "lookup_paper":
            return tool_response(
                request, "[ID=1] **Paper** (https://www.alphaxiv.org/abs/2401.12345)"
            )
        return tool_response(request, "paper content")

    async with _views(providers, respond) as views:
        assert "alphaxiv" not in views.web
        assert len(await views.academic["alphaxiv"].search("topic")) == 1
        url = normalize_url("https://arxiv.org/abs/2401.12345")
        assert (await views.fetch["alphaxiv"].fetch(url)).raw_content == "paper content"
    assert calls == [("m0.test", "lookup_paper"), ("m1.test", "get_paper_content")]


async def test_resolver_cache_and_postprocessing_only_pool_are_local_to_each_assembly() -> None:
    providers = _providers(
        unpaywall={
            "credentials": [{"contact_email_env": "CONTACT"}],
            "resolve": {"enabled": True},
        }
    )
    sends: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sends.append(request.url.path)
        return httpx.Response(404)

    async with _views(providers, respond) as first, _views(providers, respond) as second:
        for views in (first, second):
            assert not views.web and not views.fetch and not views.academic
            assert views.resolve is not None
            for _ in range(2):
                assert await views.resolve.resolve("10.1234/example") is None
        assert len(sends) == 2
        one = await first.llm["model"].try_reserve()
        two = await second.llm["model"].try_reserve()
        assert one is not None and two is not None
        try:
            assert one.member.rate is not two.member.rate
        finally:
            await one.release()
            await two.release()


async def test_equal_keys_share_quota_but_keep_clients_cursors_and_retry_routes() -> None:
    providers = _providers(
        model={
            "type": "llm",
            "protocol": "openai",
            "api_endpoint": "chat_completions",
            "use_proxy": False,
            "credentials": [
                {**member, "api_url": f"https://llm{i}.test"}
                for i, member in enumerate(_credentials())
            ],
            "web": {"enabled": True, "model": "fixture"},
        },
        valyu={"credentials": _credentials(), "fetch": {"enabled": True}, "web": {"enabled": True}},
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

    resources = _RuntimeResources()
    assembly = _HTTPAssembly(resources, factory, direct, RetryPolicy(2, 0, 0, 1))
    try:
        views = await assembly.build_views(providers.providers, request_body_bytes=131072)
        assert routes == [False, False, True, True]
        llm = views.llm["model"]
        invocation = LLMInvocation("model", "fixture")
        assert await llm.complete_text(invocation, [{"role": "user", "content": "q"}]) == "done"
        await views.web["valyu"].search("topic")
        assert sends == [(0, "llm0.test", True), (0, "llm0.test", True), (2, "m0.test", True)]
        native = await views.fetch["valyu"].try_reserve_fetch()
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
    finally:
        await resources.aclose()


@pytest.mark.parametrize("cancel", [False, True])
async def test_partial_assembly_closes_each_allocated_client_once(cancel: bool) -> None:
    providers = _providers(valyu={"credentials": _credentials(), "web": {"enabled": True}})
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

    resources = _RuntimeResources()
    assembly = _HTTPAssembly(resources, factory, None, RetryPolicy(1, 0, 0, 1))
    task = asyncio.create_task(assembly.build_views(providers.providers, request_body_bytes=131072))
    try:
        if cancel:
            await allocated.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(RuntimeError, match="factory failed"):
                await task
        assert sorted(closed) == [0, 1]
    finally:
        await resources.aclose()
    assert sorted(closed) == [0, 1]
