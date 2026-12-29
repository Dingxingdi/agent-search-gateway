"""Integration contracts for the four newly registered Web providers."""

import asyncio
import json
import logging
import tomllib
from collections.abc import Iterator
from functools import partial
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.config.resolve import resolve_config
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.requests import SearchRequest
from agent_search_gateway.credentials.rate_limit import make_rate_gate
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.apify.web_fetch import ApifyWebFetch
from agent_search_gateway.providers.native.apify.web_search import ApifyWebSearch
from agent_search_gateway.providers.native.context_dev.common import ContextDevClient
from agent_search_gateway.providers.native.deepseek.common import DeepSeekClient
from agent_search_gateway.providers.native.doubao.fetch import DoubaoFetch
from agent_search_gateway.providers.native.doubao.web_search import DoubaoWebSearch
from agent_search_gateway.providers.native.keenable.fetch import KeenableFetch
from agent_search_gateway.providers.native.keenable.search import KeenableSearch
from agent_search_gateway.providers.native.langsearch.web_search import LangSearchAdapter
from agent_search_gateway.providers.native.nimble.common import NimbleClient
from agent_search_gateway.providers.native.open_websearch.fetch_web import OpenWebFetch
from agent_search_gateway.providers.native.open_websearch.search import OpenWebSearch
from agent_search_gateway.providers.native.pooled import PooledWebProvider
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.providers.native.valyu.common import ValyuClient
from agent_search_gateway.providers.native.youcom.contents import YouComContents
from agent_search_gateway.providers.native.youcom.search import YouComSearch
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.url_normalization import normalize_url
from tests.runtime.conftest import configured_capacity, only_member
from tests.support.controlled import ManualClock
from tests.support.instance_config import runtime_config, runtime_environment
from tests.support.instance_gateway import CountingAsyncClient, HTTPHandler

_ADAPTERS = {
    "doubao": (DoubaoWebSearch, DoubaoFetch),
    "youcom": (YouComSearch, YouComContents),
    "keenable": (KeenableSearch, KeenableFetch),
    "open_websearch": (OpenWebSearch, OpenWebFetch),
}
_OPERATIONS = {
    "doubao": ("web_search", "fetch"),
    "youcom": ("search", "contents"),
    "keenable": ("search", "fetch"),
    "open_websearch": ("search", "fetch_web"),
    "apify": ("web_search", "web_fetch"),
    "deepseek": ("search", "fetch"),
    "tinyfish": ("search", "fetch"),
    "nimble": ("search", "extract"),
    "context_dev": ("search", "web_scrape"),
    "valyu": ("search", "contents"),
}
_ENDPOINTS = {
    "doubao": ("https://open.feedcoopapi.com/search_api", "/web_search", "/fetch"),
    "youcom": ("https://ydc-index.io", "/v1/search", "/v1/contents"),
    "keenable": ("https://api.keenable.ai", "/v1/search", "/v1/fetch"),
    "open_websearch": ("http://127.0.0.1:3210", "/search", "/fetch-web"),
}
_TARGET = normalize_url("https://example.test/article?q=a%26b&lang=zh")
_BODY = "Runtime integration page body."


def _unexpected_request(request: httpx.Request) -> httpx.Response:
    raise AssertionError("Assembly must not issue HTTP requests")


class _ClientFactory:
    def __init__(self) -> None:
        self.handler: HTTPHandler = _unexpected_request
        self.clients: list[CountingAsyncClient] = []

    def __call__(self, **kwargs: object) -> httpx.AsyncClient:
        client = CountingAsyncClient(self.handler)
        self.clients.append(client)
        return client


@pytest.fixture
def client_factory() -> Iterator[_ClientFactory]:
    factory = _ClientFactory()
    yield factory
    assert all(client.is_closed for client in factory.clients)


def _provider_config(name: str, **options: object) -> dict[str, object]:
    credential: dict[str, object] = {"max_concurrency": 7}
    if name != "open_websearch":
        credential["api_key_env"] = "TEST_WEB"
    for field in (
        "max_concurrency",
        "rate_limits",
        "min_interval_seconds",
        "api_key_env",
        "api_url",
    ):
        if field in options:
            credential[field] = options.pop(field)
    search = options.pop("search", True)
    fetch = options.pop("fetch", True)
    assert isinstance(search, bool) and isinstance(fetch, bool)
    instances: dict[str, list[dict[str, object]]]
    if name == "baiduqianfan":
        assert not fetch
        instances = {
            "instances": [
                {
                    "name": "web_search",
                    "interface": "web",
                    "endpoint": "web_search",
                    "enabled": search,
                },
                {
                    "name": "agentic_search",
                    "interface": "web",
                    "endpoint": "agentic_search",
                    "enabled": search,
                },
            ]
        }
    elif name == "langsearch":
        assert not fetch
        instances = {
            "instances": [
                {
                    "name": "web_search",
                    "interface": "web",
                    "endpoint": "web_search",
                    "enabled": search,
                }
            ]
        }
    else:
        instances = _instances(name, search, fetch)
    if "web_defaults" in options:
        instances["instances"][0]["extra_body"] = options.pop("web_defaults")
    return {**instances, "credentials": [credential], **options}


def _instances(
    name: str, search: bool = True, fetch: bool = True
) -> dict[str, list[dict[str, object]]]:
    if name == "brightdata":
        return {
            "instances": [
                {"endpoint": "request", "interface": "web", "name": "find", "enabled": search},
                {"endpoint": "request", "interface": "fetch", "name": "read", "enabled": fetch},
            ]
        }
    find, read = _OPERATIONS[name]
    return {
        "instances": [
            {"name": find, "endpoint": find, "interface": "web", "enabled": search},
            {"name": read, "endpoint": read, "interface": "fetch", "enabled": fetch},
        ]
    }


def _config(web: dict[str, object]) -> dict[str, object]:
    return {**runtime_config(web), "retry": {"max_attempts": 1}}


def _pair(runtime: Runtime, name: str) -> tuple[PooledWebProvider, PooledWebProvider]:
    find, read = ("find", "read") if name == "brightdata" else _OPERATIONS[name]
    search = runtime.bindings.search_view[InstanceKey(name, find)].target
    fetch = runtime.bindings.fetch_view[InstanceKey(name, read)].target
    assert isinstance(search, PooledWebProvider)
    assert isinstance(fetch, PooledWebProvider)
    assert search is not fetch
    assert search._pool is fetch._pool
    return search, fetch


async def _build_runtime(
    tmp_path: Path,
    web: dict[str, object],
    client_factory: _ClientFactory,
    *,
    order: tuple[str, ...] = (),
    **web_keys: str,
) -> Runtime:
    registry = builtin_definitions()
    resolved = resolve_config(
        {**_config(web), "fetch": {"order": [{"provider": name} for name in order]}},
        registry,
        {**runtime_environment(), "TEST_WEB": "x", **web_keys},
    )
    return await Runtime.build(
        resolved,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=client_factory,
    )


@pytest.mark.parametrize("interval", [60.0, 1e308])
async def test_gate_identity_is_known_before_selection_and_after_release(
    tmp_path: Path,
    client_factory: _ClientFactory,
    caplog: pytest.LogCaptureFixture,
    interval: float,
) -> None:
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    name = "open_websearch"
    config = _provider_config(name)
    config["credentials"] = [
        {
            "api_url": f"http://instance-{n}.test",
            "max_concurrency": 1,
            "min_interval_seconds": interval,
        }
        for n in range(2)
    ]
    runtime = await _build_runtime(tmp_path, {name: config}, client_factory)
    try:
        search, provider = _pair(runtime, name)
        assert isinstance(provider, PooledWebProvider)
        first = await provider.try_reserve_fetch()
        second = await provider.try_reserve_fetch()
        assert first is not None and second is not None
        assert await provider.try_reserve_fetch() is None
        for reserved in (second, first):
            async with reserved.consume() as member:
                rate = member.rate
                assert rate is not None
                await rate.permit(timeout_seconds=1)
                assert rate.next_available_in_seconds() > 0
            await reserved.release()
        blocked = asyncio.create_task(search.search("query"))
        try:
            async with asyncio.timeout(1):
                while not any(
                    getattr(record, "gateway_event", None) == "credential_waiting"
                    for record in caplog.records
                ):
                    await asyncio.sleep(0)
        finally:
            blocked.cancel()
            with pytest.raises(asyncio.CancelledError):
                await blocked
    finally:
        await runtime.aclose()

    def indices(event: str) -> list[int]:
        fields = [
            vars(record)["gateway_fields"]
            for record in caplog.records
            if getattr(record, "gateway_event", None) == event
        ]
        assert all(f["provider"] == name and f["namespace"] == "native" for f in fields)
        return [f["credential_index"] for f in fields]

    assert indices("quota_acquired") == [0, 1]
    assert indices("quota_waiting") == [0, 1]
    assert indices("quota_released") == [1, 0]
    assert indices("rate_gate_acquired") == [1, 0]
    assert set(indices("credential_waiting")) == {0, 1}
    cancelled = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "credential_cancelled"
    ]
    assert cancelled == [
        {"namespace": "native", "provider": name, "interface": "web", "instance": "search"}
    ]


def _response(name: str, *, search: bool) -> httpx.Response:
    if search:
        payloads: dict[str, object] = {
            "apify": {"results": []},
            "doubao": {"Result": {"WebResults": []}},
            "youcom": {"results": {"web": []}},
            "keenable": {"results": []},
            "open_websearch": {"status": "ok", "data": {"results": []}},
        }
    else:
        payloads = {
            "apify": {"url": str(_TARGET), "fetch": {"httpStatusCode": 200}, "markdown": _BODY},
            "doubao": {"Result": {"Data": {"StatusCode": 200, "ContentText": _BODY}}},
            "youcom": [{"url": str(_TARGET), "markdown": _BODY}],
            "keenable": {"url": str(_TARGET), "content": _BODY},
            "open_websearch": {"status": "ok", "data": {"content": _BODY}},
        }
    return httpx.Response(200, json=payloads[name])


@pytest.mark.parametrize("name", _ADAPTERS)
async def test_new_web_provider_shares_pool_and_closes_client_once(
    tmp_path: Path, name: str, client_factory: _ClientFactory
) -> None:
    runtime = await _build_runtime(tmp_path, {name: _provider_config(name)}, client_factory)
    try:
        search, fetch = _pair(runtime, name)
        find, read = _ADAPTERS[name]
        assert isinstance(search._adapter(only_member(search).adapter), find)
        assert isinstance(fetch._adapter(only_member(fetch).adapter), read)
        assert configured_capacity(search).limit == 7
        assert len(client_factory.clients) == 3
        assert not any(client.close_calls for client in client_factory.clients)
    finally:
        await runtime.aclose()
        await runtime.aclose()
    assert all(client.close_calls == 1 for client in client_factory.clients)


@pytest.mark.parametrize("name", _ADAPTERS)
@pytest.mark.parametrize("custom", [False, True], ids=["default-root", "custom-prefix-root"])
async def test_new_web_provider_routes_search_and_fetch_through_configured_executor(
    tmp_path: Path, name: str, custom: bool, client_factory: _ClientFactory
) -> None:
    requests: list[httpx.Request] = []
    default_root, search_path, fetch_path = _ENDPOINTS[name]
    root = "https://gateway.example.test/prefix/" if custom else default_root

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _response(name, search=request.url.path.endswith(search_path))

    client_factory.handler = handler
    options = {"api_url": root} if custom else {}
    runtime = await _build_runtime(
        tmp_path, {name: _provider_config(name, **options)}, client_factory
    )
    try:
        search, fetch = _pair(runtime, name)
        assert await search.search("runtime query") == []
        candidate = await fetch.fetch(_TARGET)
        assert candidate.content == _BODY
        search_request, fetch_request = requests
        assert search_request.method == "POST"
        assert str(search_request.url) == root.rstrip("/") + search_path
        assert str(fetch_request.url.copy_with(query=None)) == root.rstrip("/") + fetch_path
        if name == "keenable":
            assert fetch_request.method == "GET"
            assert list(fetch_request.url.params.multi_items()) == [("url", str(_TARGET))]
            assert fetch_request.content == b""
        else:
            assert fetch_request.method == "POST"
            assert fetch_request.url.query == b""
    finally:
        await runtime.aclose()


@pytest.mark.parametrize("name", _ADAPTERS)
@pytest.mark.parametrize(
    ("search_enabled", "fetch_enabled"),
    [(True, False), (False, True), (False, False)],
    ids=["search-only", "fetch-only", "disabled"],
)
async def test_new_web_provider_obeys_capability_switches(
    tmp_path: Path,
    name: str,
    search_enabled: bool,
    fetch_enabled: bool,
    client_factory: _ClientFactory,
) -> None:
    runtime = await _build_runtime(
        tmp_path,
        {name: _provider_config(name, search=search_enabled, fetch=fetch_enabled)},
        client_factory,
    )
    try:
        find, read = _OPERATIONS[name]
        assert tuple(runtime.bindings.search_view) == (
            *((InstanceKey(name, find),) if search_enabled else ()),
            InstanceKey("secondary", "web"),
        )
        assert tuple(runtime.bindings.fetch_view) == (
            (InstanceKey(name, read),) if fetch_enabled else ()
        )
        assert len(client_factory.clients) == 2 + int(search_enabled or fetch_enabled)
        for key, bound in runtime.bindings.directory.items():
            if key.provider == name:
                assert configured_capacity(bound.target).limit == 7
    finally:
        await runtime.aclose()


async def test_new_web_providers_together_own_four_clients_and_close_each_once(
    tmp_path: Path, client_factory: _ClientFactory
) -> None:
    runtime = await _build_runtime(
        tmp_path, {name: _provider_config(name) for name in _ADAPTERS}, client_factory
    )
    try:
        assert [key.provider for key in runtime.bindings.search_view] == [*_ADAPTERS, "secondary"]
        assert [key.provider for key in runtime.bindings.fetch_view] == list(_ADAPTERS)
        for name in _ADAPTERS:
            _pair(runtime, name)
        assert len(client_factory.clients) == 6
    finally:
        await runtime.aclose()
        await runtime.aclose()
    assert all(client.close_calls == 1 for client in client_factory.clients)


class _SchedulerWaitingHandler(logging.Handler):
    def __init__(self, waiting: asyncio.Event) -> None:
        super().__init__()
        self.waiting = waiting

    def emit(self, record: logging.LogRecord) -> None:
        if getattr(record, "gateway_event", None) == "scheduler_waiting":
            self.waiting.set()


@pytest.mark.parametrize("name", [*_ADAPTERS, "apify"])
async def test_new_web_provider_search_and_fetch_contend_for_runtime_quota(
    tmp_path: Path,
    name: str,
    client_factory: _ClientFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    search_entered = asyncio.Event()
    release_search = asyncio.Event()
    fetch_entered = asyncio.Event()
    scheduler_waiting = asyncio.Event()
    config = _provider_config(name, max_concurrency=1)
    if name == "apify":
        search_path = "/search"
        config["credentials"] = [
            {
                "api_key_env": "TEST_WEB",
                "search_api_url": "https://actor.test/search",
                "fetch_api_url": "https://actor.test/fetch",
                "max_concurrency": 1,
            }
        ]
    else:
        _, search_path, _ = _ENDPOINTS[name]

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "llm-primary.example.test":
            return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": true}'}}]})
        if request.url.path.endswith(search_path):
            search_entered.set()
            await release_search.wait()
            return _response(name, search=True)
        fetch_entered.set()
        return _response(name, search=False)

    client_factory.handler = handler
    runtime = await _build_runtime(tmp_path, {name: config}, client_factory)
    logger = logging.getLogger("agent_search_gateway.fetch.sources")
    caplog.set_level(logging.DEBUG, logger=logger.name)
    waiting_handler = _SchedulerWaitingHandler(scheduler_waiting)
    logger.addHandler(waiting_handler)
    try:
        search_target, fetch_target = _pair(runtime, name)
        gate = configured_capacity(search_target)
        assert configured_capacity(fetch_target) is gate
        async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
            search = tasks.create_task(
                runtime.search_orchestrator.search(
                    SearchRequest(keywords=("runtime query",)), request_id="12345678"
                )
            )
            await search_entered.wait()
            fetch = tasks.create_task(
                runtime.fetch_orchestrator._scheduler.fetch_until_accepted(_TARGET, prepared={})
            )
            await scheduler_waiting.wait()
            assert not fetch_entered.is_set()
            assert gate.in_use == 1
            release_search.set()
            await fetch_entered.wait()
        assert Path(search.result()).is_file()
        assert fetch.result().kind == "accepted"
        assert gate.in_use == 0
        assert gate.max_observed_in_use == 1
    finally:
        release_search.set()
        logger.removeHandler(waiting_handler)
        await runtime.aclose()


async def test_engines_only_config_does_not_retain_request_limit(
    tmp_path: Path, client_factory: _ClientFactory
) -> None:
    parsed = tomllib.loads(
        """
[providers.open_websearch]
credentials = [{max_concurrency = 7}]
[[providers.open_websearch.instances]]
name = "fetch_web"
interface = "fetch"
endpoint = "fetch_web"
enabled = true
[[providers.open_websearch.instances]]
name = "search"
interface = "web"
endpoint = "search"
enabled = true
[providers.open_websearch.instances.extra_body]
engines = ["custom_z", "bing", "custom_z", " custom_a "]
"""
    )
    name = "open_websearch"
    web = parsed["providers"]
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _response("open_websearch", search=request.url.path == "/search")

    client_factory.handler = handler
    runtime = await _build_runtime(tmp_path, web, client_factory)
    try:
        search, fetch = _pair(runtime, name)
        options = search.prepare_options("search", {"limit": 7})
        await search.search("override", effective_options=options)
        await search.search("runtime query")
        await fetch.fetch(_TARGET)
        assert [json.loads(request.content) for request in requests] == [
            {
                "query": "override",
                "engines": ["custom_z", "bing", "custom_z", " custom_a "],
                "limit": 7,
            },
            {
                "query": "runtime query",
                "engines": ["custom_z", "bing", "custom_z", " custom_a "],
            },
            {"url": str(_TARGET)},
        ]
        assert configured_capacity(search).limit == 7
        assert len(client_factory.clients) == 3
    finally:
        await runtime.aclose()


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(
    "engines", [[], "bing,duckduckgo", {}, 1, True, [""], ["   "], ["bing", 1], [None], None]
)
async def test_invalid_engines_fail_before_client_creation(
    tmp_path: Path, engines: object, enabled: bool, client_factory: _ClientFactory
) -> None:
    table = _provider_config(
        "open_websearch",
        search=enabled,
        fetch=enabled,
        web_defaults={"engines": engines},
    )
    with pytest.raises(
        ConfigFailure, match=r"providers\.open_websearch\.instances\[0\]\.extra_body"
    ):
        await _build_runtime(tmp_path, {"open_websearch": table}, client_factory)
    assert client_factory.clients == []


async def test_invalid_web_factory_closes_client(
    tmp_path: Path, client_factory: _ClientFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    def invalid_factory(self: object, **kwargs: object) -> None:
        raise TypeError("invalid factory configuration")

    monkeypatch.setattr(OpenWebSearch, "__init__", invalid_factory)
    with pytest.raises(
        ConfigFailure, match="Invalid configuration for web provider open_websearch"
    ) as caught:
        await _build_runtime(
            tmp_path, {"open_websearch": _provider_config("open_websearch")}, client_factory
        )
    assert isinstance(caught.value.__cause__, TypeError)
    [client] = client_factory.clients
    assert client.is_closed and client.close_calls == 1


async def test_new_web_provider_rejects_unknown_key_even_when_disabled(
    tmp_path: Path, client_factory: _ClientFactory
) -> None:
    with pytest.raises(
        ConfigFailure,
        match=r"^providers\.open_websearch contains an unknown config key$",
    ):
        await _build_runtime(
            tmp_path,
            {
                "open_websearch": _provider_config(
                    "open_websearch", search=False, fetch=False, limit=50
                )
            },
            client_factory,
        )
    assert client_factory.clients == []


@pytest.mark.parametrize("name", _ADAPTERS)
async def test_new_web_provider_builds_with_shared_rate_fields(
    tmp_path: Path,
    name: str,
    client_factory: _ClientFactory,
) -> None:
    runtime = await _build_runtime(
        tmp_path,
        {
            name: _provider_config(
                name,
                rate_limits=[{"requests": 5, "period_seconds": 1}],
                min_interval_seconds=0.1,
            )
        },
        client_factory,
    )
    try:
        search, fetch = _pair(runtime, name)
        find, read = _ADAPTERS[name]
        assert isinstance(search._adapter(only_member(search).adapter), find)
        assert isinstance(fetch._adapter(only_member(fetch).adapter), read)
        assert configured_capacity(search).limit == 7
        gate = only_member(search).rate
        assert gate is not None
        search_http = only_member(search).adapter.require_web(search._adapter_key)._http
        assert only_member(fetch).adapter.require_web(fetch._adapter_key)._http is search_http
        assert isinstance(search_http, HttpExecutor)
        assert search_http._rate_gate is gate
    finally:
        await runtime.aclose()


def _baidu_endpoints(runtime: Runtime) -> tuple[PooledWebProvider, PooledWebProvider]:
    web, agentic, secondary = runtime.bindings.search_view.values()
    assert secondary.resolved.key == InstanceKey("secondary", "web")
    assert web.resolved.key == InstanceKey("baiduqianfan", "web_search")
    assert agentic.resolved.key == InstanceKey("baiduqianfan", "agentic_search")
    assert isinstance(web.target, PooledWebProvider)
    assert isinstance(agentic.target, PooledWebProvider)
    assert web.target._pool is agentic.target._pool
    return web.target, agentic.target


async def test_baiduqianfan_runtime_owns_one_executor_and_gate(
    tmp_path: Path, client_factory: _ClientFactory
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        payload: dict[str, object] = (
            {"references": []}
            if request.url.path.endswith("/web_search")
            else {"web_page_result": {"web_pages": []}}
        )
        return httpx.Response(200, json=payload)

    client_factory.handler = respond
    runtime = await _build_runtime(
        tmp_path,
        {
            "baiduqianfan": _provider_config(
                "baiduqianfan",
                search=True,
                fetch=False,
                rate_limits=[{"requests": 3, "period_seconds": 1}],
            )
        },
        client_factory,
    )
    try:
        search, agentic = _baidu_endpoints(runtime)
        assert not runtime.bindings.fetch_view
        executor = only_member(search).adapter.require_web(("web_search", "web"))._http
        assert only_member(agentic).adapter.require_web(("agentic_search", "web"))._http is executor
        gate = only_member(search).rate
        assert gate is not None
        assert executor._rate_gate is gate
        assert len(client_factory.clients) == 3  # One Web client and two LLM clients.
        assert executor._client is client_factory.clients[0]
        assert await search.search("shared runtime executor") == []
        assert await agentic.search("shared runtime executor") == []
        assert {request.url.path for request in requests} == {
            "/v2/ai_search/web_search",
            "/v2/ai_search/agentic_search",
        }
        assert len(requests) == 2
        assert all(request.method == "POST" for request in requests)
    finally:
        await runtime.aclose()
        await runtime.aclose()
    assert all(client.close_calls == 1 for client in client_factory.clients)


async def test_baiduqianfan_without_rate_limits_has_no_hidden_three_request_window(
    tmp_path: Path, client_factory: _ClientFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock()
    sends: list[float] = []
    monkeypatch.setattr(
        "agent_search_gateway.runtime.resources.make_rate_gate",
        partial(make_rate_gate, monotonic=clock.monotonic, sleep=clock.sleep),
    )

    def respond(request: httpx.Request) -> httpx.Response:
        sends.append(clock.now)
        payload: dict[str, object] = (
            {"references": []}
            if request.url.path.endswith("/web_search")
            else {"web_page_result": {"web_pages": []}}
        )
        return httpx.Response(200, json=payload)

    client_factory.handler = respond
    runtime = await _build_runtime(
        tmp_path,
        {"baiduqianfan": _provider_config("baiduqianfan", fetch=False)},
        client_factory,
    )
    try:
        endpoints = _baidu_endpoints(runtime)
        async with asyncio.timeout(1), asyncio.TaskGroup() as tasks:
            calls = [
                tasks.create_task(endpoint.search(query))
                for endpoint in endpoints
                for query in ("first unlimited query", "second unlimited query")
            ]
        assert [call.result() for call in calls] == [[], [], [], []]
        assert sends == [0, 0, 0, 0]
        assert not clock.sleepers
    finally:
        await runtime.aclose()


@pytest.mark.parametrize("configured", [False, True], ids=["absent", "disabled"])
async def test_inactive_langsearch_skips_runtime_construction(
    tmp_path: Path,
    client_factory: _ClientFactory,
    monkeypatch: pytest.MonkeyPatch,
    configured: bool,
) -> None:
    def forbidden_adapter(*args: object, **kwargs: object) -> None:
        raise AssertionError("Inactive LangSearch adapter must not be constructed")

    monkeypatch.setattr(LangSearchAdapter, "__init__", forbidden_adapter)
    web: dict[str, object] = {}
    if configured:
        web["langsearch"] = {
            "instances": [
                {
                    "name": "web_search",
                    "interface": "web",
                    "endpoint": "web_search",
                    "enabled": False,
                }
            ],
            "credentials": [{"api_key_env": "MISSING"}],
        }
    runtime = await _build_runtime(tmp_path, web, client_factory)
    try:
        assert tuple(runtime.bindings.search_view) == (InstanceKey("secondary", "web"),)
        assert not runtime.bindings.fetch_view
        assert len(client_factory.clients) == 2  # Only the two LLM clients.
    finally:
        await runtime.aclose()
    assert all(client.close_calls == 1 for client in client_factory.clients)


@pytest.mark.parametrize(
    "enable_search, enable_fetch", [(True, True), (True, False), (False, True), (False, False)]
)
async def test_apify_members_share_search_and_fetch(
    tmp_path: Path, client_factory: _ClientFactory, enable_search: bool, enable_fetch: bool
) -> None:
    sends: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sends.append((str(request.url), request.headers["Authorization"]))
        return _response("apify", search=request.url.path == "/query/")

    endpoints = [
        ("https://a.test/query/?actor=1", "https://a.test/page/?actor=2"),
        ("https://b.test/query/?actor=3", "https://b.test/page/?actor=4"),
    ]
    web: dict[str, object] = {
        "open_websearch": _provider_config("open_websearch"),
        "apify": {
            **_instances("apify", enable_search, enable_fetch),
            "credential_strategy": "round_robin",
            "credentials": [
                {
                    "api_key_env": key,
                    "search_api_url": search_url,
                    "fetch_api_url": fetch_url,
                    "max_concurrency": limit,
                    "rate_limits": [{"requests": limit + 2, "period_seconds": 60}],
                }
                for (search_url, fetch_url), key, limit in zip(
                    endpoints, ("FIRST", "SECOND"), (1, 2), strict=True
                )
            ],
        },
    }
    client_factory.handler = respond
    runtime = await _build_runtime(
        tmp_path, web, client_factory, order=("apify",), FIRST="one", SECOND="two"
    )
    try:
        name = "apify"
        find, read = _OPERATIONS[name]
        searches, fetches = runtime.bindings.search_view, runtime.bindings.fetch_view
        assert tuple(searches) == (
            InstanceKey("open_websearch", "search"),
            *((InstanceKey(name, find),) if enable_search else ()),
            InstanceKey("secondary", "web"),
        )
        assert tuple(fetches) == (
            *((InstanceKey(name, read),) if enable_fetch else ()),
            InstanceKey("open_websearch", "fetch_web"),
        )
        assert len(client_factory.clients) == 3 + 2 * (enable_search or enable_fetch)
        if enable_search or enable_fetch:
            facade = (
                searches[InstanceKey(name, find)].target
                if enable_search
                else fetches[InstanceKey(name, read)].target
            )
            assert isinstance(facade, PooledWebProvider)
            first, second = facade._pool._members
            assert first.rate is not second.rate
            for member, limit in ((first, 1), (second, 2)):
                assert member.capacity is not None and member.capacity.limit == limit
                assert member.rate is not None
                assert len(member.adapter.endpoints) == enable_search + enable_fetch
                for adapter in member.adapter.endpoints.values():
                    assert isinstance(adapter, (ApifyWebSearch, ApifyWebFetch))
                    assert isinstance(adapter._http, HttpExecutor)
                    assert adapter._http._rate_gate is member.rate
                    assert adapter._http._client in client_factory.clients
        if enable_search and enable_fetch:
            _pair(runtime, name)
        actions = ["search", "fetch", "fetch", "search"]
        enabled = {"search": enable_search, "fetch": enable_fetch}
        expected = []
        for turn, stage in enumerate(stage for stage in actions if enabled[stage]):
            index = turn % 2
            search_url, fetch_url = endpoints[index]
            auth = ("Bearer one", "Bearer two")[index]
            if stage == "search":
                search = searches[InstanceKey(name, find)].target
                assert isinstance(search, PooledWebProvider)
                assert await search.search("runtime query") == []
                expected.append((search_url, auth))
            else:
                fetch = fetches[InstanceKey(name, read)].target
                assert isinstance(fetch, PooledWebProvider)
                candidate = await fetch.fetch(_TARGET)
                assert candidate.content == _BODY
                expected.append((fetch_url, auth))
        assert sends == expected
    finally:
        await runtime.aclose()
        await runtime.aclose()
    assert all(client.close_calls == 1 for client in client_factory.clients)


@pytest.mark.parametrize(
    "enable_search, enable_fetch", [(True, True), (True, False), (False, True), (False, False)]
)
async def test_deepseek_members_share_search_and_fetch(
    tmp_path: Path,
    client_factory: _ClientFactory,
    monkeypatch: pytest.MonkeyPatch,
    enable_search: bool,
    enable_fetch: bool,
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/v1/tools/search"):
            return httpx.Response(200, json={"results": []})
        assert request.url.path.endswith("/v1/tools/fetch")
        return httpx.Response(200, json={"content": _BODY})

    if not enable_search and not enable_fetch:

        def forbidden_adapter(*args: object, **kwargs: object) -> None:
            raise AssertionError("Disabled DeepSeek adapter must not be constructed")

        monkeypatch.setattr(DeepSeekClient, "__init__", forbidden_adapter)

    endpoints = ("https://first.example.test/gateway/", "https://second.example.test/prefix")
    values = ("one", "two")
    web: dict[str, object] = {
        "open_websearch": _provider_config("open_websearch"),
        "deepseek": {
            **_instances("deepseek", enable_search, enable_fetch),
            "credential_strategy": "round_robin",
            "credentials": [
                {
                    "api_key_env": key,
                    "api_url": api_url,
                    "max_concurrency": limit,
                    "rate_limits": [{"requests": limit + 2, "period_seconds": 60}],
                }
                for api_url, key, limit in zip(endpoints, ("FIRST", "SECOND"), (1, 2), strict=True)
            ],
        },
    }
    client_factory.handler = respond
    environment = {"FIRST": values[0], "SECOND": values[1]} if enable_search or enable_fetch else {}
    runtime = await _build_runtime(
        tmp_path, web, client_factory, order=("deepseek",), **environment
    )
    try:
        name = "deepseek"
        find, read = _OPERATIONS[name]
        searches, fetches = runtime.bindings.search_view, runtime.bindings.fetch_view
        assert tuple(searches) == (
            InstanceKey("open_websearch", "search"),
            *((InstanceKey(name, find),) if enable_search else ()),
            InstanceKey("secondary", "web"),
        )
        assert tuple(fetches) == (
            *((InstanceKey(name, read),) if enable_fetch else ()),
            InstanceKey("open_websearch", "fetch_web"),
        )
        assert len(client_factory.clients) == 3 + 2 * (enable_search or enable_fetch)
        assert not any(client.close_calls for client in client_factory.clients)
        if enable_search or enable_fetch:
            facade = (
                searches[InstanceKey(name, find)].target
                if enable_search
                else fetches[InstanceKey(name, read)].target
            )
            assert isinstance(facade, PooledWebProvider)
            first, second = facade._pool._members
            assert first.capacity is not second.capacity
            assert first.rate is not second.rate
            first_adapter = facade._adapter(first.adapter)
            second_adapter = facade._adapter(second.adapter)
            assert isinstance(first_adapter, DeepSeekClient)
            assert isinstance(second_adapter, DeepSeekClient)
            assert isinstance(first_adapter._http, HttpExecutor)
            assert isinstance(second_adapter._http, HttpExecutor)
            assert first_adapter._http is not second_adapter._http
            assert first_adapter._http._client is not second_adapter._http._client
            for member, api_url, value, limit in zip(
                (first, second), endpoints, values, (1, 2), strict=True
            ):
                assert member.capacity is not None and member.capacity.limit == limit
                assert member.rate is not None
                adapter = facade._adapter(member.adapter)
                assert isinstance(adapter, DeepSeekClient)
                assert adapter.name == "deepseek"
                assert adapter._api_url == api_url
                assert adapter._secret.reveal() == value
                assert isinstance(adapter._http, HttpExecutor)
                assert adapter._http._rate_gate is member.rate
                assert adapter._http._client in client_factory.clients
        if enable_search and enable_fetch:
            _pair(runtime, name)
        actions = ["search", "fetch", "fetch", "search"]
        enabled = {"search": enable_search, "fetch": enable_fetch}
        expected = []
        for turn, stage in enumerate(stage for stage in actions if enabled[stage]):
            index = turn % 2
            if stage == "search":
                search = searches[InstanceKey(name, find)].target
                assert isinstance(search, PooledWebProvider)
                assert await search.search("runtime query") == []
                payload = {"query": "runtime query"}
            else:
                fetch = fetches[InstanceKey(name, read)].target
                assert isinstance(fetch, PooledWebProvider)
                candidate = await fetch.fetch(_TARGET)
                assert candidate.raw_content == candidate.content == _BODY
                payload = {"url": str(_TARGET)}
            expected.append(
                (
                    "POST",
                    endpoints[index].rstrip("/") + f"/v1/tools/{stage}",
                    f"Bearer {values[index]}",
                    payload,
                )
            )
        assert [
            (
                request.method,
                str(request.url),
                request.headers["Authorization"],
                json.loads(request.content),
            )
            for request in requests
        ] == expected
    finally:
        await runtime.aclose()
        await runtime.aclose()
    assert all(client.close_calls == 1 for client in client_factory.clients)


async def test_rest_web_members_share_each_pool_and_respect_fetch_order(
    tmp_path: Path, client_factory: _ClientFactory
) -> None:
    names = ("nimble", "context_dev", "valyu")
    web: dict[str, object] = {}
    for name in names:
        web[name] = {
            **_instances(name),
            "use_proxy": False,
            "credential_strategy": "fill_first",
            "credentials": [
                {"api_key_env": "TEST_WEB", "api_url": f"https://first-{name}.test"},
                {
                    "api_key_env": "TEST_SECOND",
                    "api_url": f"https://next-{name}.test",
                    "max_concurrency": 2,
                    "rate_limits": [{"requests": 2, "period_seconds": 60}],
                },
            ],
        }
    runtime = await _build_runtime(
        tmp_path, web, client_factory, order=("valyu",), TEST_SECOND="other"
    )
    try:
        assert [key.provider for key in runtime.bindings.search_view] == [*names, "secondary"]
        assert [key.provider for key in runtime.bindings.fetch_view] == [
            "valyu",
            "nimble",
            "context_dev",
        ]
        for name in names:
            provider, fetch = _pair(runtime, name)
            first, second = provider._pool._members
            assert first.capacity is None
            assert first.rate is not None and first.rate.next_available_in_seconds() == 0
            assert second.capacity is not None and second.capacity.limit == 2
            assert second.rate is not None
            for member, prefix in ((first, "first"), (second, "next")):
                adapter = provider._adapter(member.adapter)
                assert isinstance(adapter, (NimbleClient, ContextDevClient, ValyuClient))
                other = fetch._adapter(member.adapter)
                assert isinstance(other, (NimbleClient, ContextDevClient, ValyuClient))
                assert other._http is adapter._http
                assert adapter._api_url == f"https://{prefix}-{provider.name}.test"
                assert isinstance(adapter._http, HttpExecutor)
                assert adapter._http._rate_gate is member.rate
                assert adapter._http._client in client_factory.clients
    finally:
        await runtime.aclose()


async def test_langsearch_runtime_injects_the_member_executor_and_rate_gate(
    tmp_path: Path, client_factory: _ClientFactory
) -> None:
    endpoint = "https://langsearch.example.test/gateway"
    runtime = await _build_runtime(
        tmp_path,
        {
            "langsearch": _provider_config(
                "langsearch",
                fetch=False,
                api_url=endpoint,
                rate_limits=[{"requests": 5, "period_seconds": 1}],
            )
        },
        client_factory,
    )
    try:
        search = runtime.bindings.search_view[InstanceKey("langsearch", "web_search")].target
        assert isinstance(search, PooledWebProvider)
        assert search.name == "langsearch"
        assert not runtime.bindings.fetch_view
        member = only_member(search)
        adapter = member.adapter.require_web(("web_search", "web"))
        assert isinstance(adapter, LangSearchAdapter)
        assert adapter._api_url == endpoint
        assert adapter._secret.reveal() == "x"
        assert isinstance(adapter._http, HttpExecutor)
        assert adapter._http._provider_name == "langsearch"
        assert member.rate is not None
        assert adapter._http._rate_gate is member.rate
        assert adapter._http._client in client_factory.clients
    finally:
        await runtime.aclose()
    assert all(client.close_calls == 1 for client in client_factory.clients)


async def test_langsearch_runtime_rotates_unlimited_credentials_as_one_search_provider(
    tmp_path: Path, client_factory: _ClientFactory
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"code": 200, "data": {"webPages": {"value": []}}})

    client_factory.handler = respond
    web: dict[str, object] = {
        "langsearch": {
            "instances": [
                {
                    "name": "web_search",
                    "interface": "web",
                    "endpoint": "web_search",
                    "enabled": True,
                }
            ],
            "credentials": [
                {"api_url": "https://first.test", "api_key_env": "FIRST"},
                {"api_url": "https://second.test", "api_key_env": "SECOND"},
            ],
        }
    }
    registry = builtin_definitions()
    config = resolve_config(
        _config(web), registry, {**runtime_environment(), "FIRST": "one", "SECOND": "two"}
    )
    [resolved] = (p for p in config.providers if p.name == "langsearch")
    for credential in resolved.http_credentials:
        assert credential.max_concurrency is None
        assert credential.rate_policy.windows == ()
        assert credential.rate_policy.min_interval_seconds is None

    runtime = await Runtime.build(
        config,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=client_factory,
    )
    try:
        search = runtime.bindings.search_view[InstanceKey("langsearch", "web_search")].target
        assert isinstance(search, PooledWebProvider)
        assert search.name == "langsearch"
        assert not runtime.bindings.fetch_view
        for member in search._pool._members:
            assert member.capacity is None
            assert member.rate is not None and member.rate.next_available_in_seconds() == 0
        for query in ("first query", "second query"):
            assert await search.search(query) == []
        assert [(str(r.url), r.headers["authorization"]) for r in requests] == [
            ("https://first.test/v1/web-search", "Bearer one"),
            ("https://second.test/v1/web-search", "Bearer two"),
        ]
    finally:
        await runtime.aclose()
        await runtime.aclose()
    assert all(client.close_calls == 1 for client in client_factory.clients)


def _youcom_mcp_config(**options: object) -> dict[str, object]:
    options.setdefault("api_url", "https://api.you.com/mcp/free")
    config = _provider_config("youcom", **options)
    if "api_key_env" not in options:
        members = config["credentials"]
        assert isinstance(members, list)
        (member,) = members
        assert isinstance(member, dict)
        member.pop("api_key_env")
    return config


async def test_youcom_mcp_runtime_builds_without_secret(
    tmp_path: Path, client_factory: _ClientFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _youcom_mcp_response(request)

    client_factory.handler = handler
    monkeypatch.setenv("YDC_API_KEY", "x")
    registry = builtin_definitions()
    resolved = resolve_config(
        _config({"youcom": _youcom_mcp_config()}),
        registry,
        {**runtime_environment(), "YDC_API_KEY": "x"},
    )
    [provider] = (p for p in resolved.providers if p.name == "youcom")
    assert provider.http_credentials[0].api_key is None
    assert provider.http_credentials[0].api_key_env is None
    runtime = await Runtime.build(
        resolved,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=client_factory,
    )
    try:
        name = "youcom"
        search, fetch = _pair(runtime, name)
        assert isinstance(search._adapter(only_member(search).adapter), YouComSearch)
        assert len(client_factory.clients) == 3
        assert requests == []
        assert await search.search("runtime query") == []
        candidate = await fetch.fetch(_TARGET)
        assert candidate.content == _BODY
        assert len(requests) == 2
        for request in requests:
            assert str(request.url) == "https://api.you.com/mcp/free"
            assert request.method == "POST"
            assert not any(key in request.headers for key in ("authorization", "x-api-key"))
        search_request, fetch_request = (json.loads(request.content) for request in requests)
        assert search_request["params"]["arguments"] == {"query": "runtime query"}
        assert fetch_request["params"]["arguments"] == {"url": str(_TARGET)}
    finally:
        await runtime.aclose()


async def test_youcom_mcp_runtime_shares_executor_and_rate_gate(
    tmp_path: Path, client_factory: _ClientFactory
) -> None:
    runtime = await _build_runtime(
        tmp_path,
        {"youcom": _youcom_mcp_config(rate_limits=[{"requests": 5, "period_seconds": 1}])},
        client_factory,
    )
    try:
        search, fetch = _pair(runtime, "youcom")
        adapter = only_member(search).adapter.require_web(("search", "web"))
        assert isinstance(adapter, YouComSearch)
        assert adapter._secret is None
        executor = adapter._http
        contents = only_member(fetch).adapter.require_web(("contents", "fetch"))
        assert isinstance(contents, YouComContents)
        assert contents._http is executor
        assert isinstance(executor, HttpExecutor)
        assert len(client_factory.clients) == 3
        assert configured_capacity(search).limit == 7
        gate = only_member(search).rate
        assert gate is not None
        assert executor._rate_gate is gate
    finally:
        await runtime.aclose()


@pytest.mark.parametrize(
    ("options", "environment", "message"),
    [
        ({}, {}, "REST requires an API key"),
        (
            {"api_url": "https://api.you.com/mcp/free", "api_key_env": "TEST_WEB"},
            {"TEST_WEB": "x"},
            "free MCP does not accept an API key",
        ),
        (
            {"api_url": "https://api.you.com/mcp/free", "api_key_env": "TEST_WEB"},
            {},
            "environment variable TEST_WEB is required",
        ),
        (
            {"api_url": "https://api.you.com/mcp/free", "api_key_env": "TEST_WEB"},
            {"TEST_WEB": ""},
            "environment variable TEST_WEB is required",
        ),
        (
            {"api_url": "https://api.you.com/mcp/free", "api_key_env": ""},
            {},
            "api_key_env must be a non-empty string",
        ),
        (
            {"api_url": "https://api.you.com/mcp"},
            {},
            "Unsupported You.com MCP endpoint",
        ),
        (
            {"api_url": "https://api.you.com/mcp/free?unsupported=true"},
            {},
            "Unsupported You.com MCP endpoint",
        ),
    ],
    ids=[
        "rest-without-key",
        "free-with-explicit-key",
        "missing-env-value",
        "empty-env-value",
        "empty-env-name",
        "unsupported-mcp",
        "unsupported-free-query",
    ],
)
async def test_youcom_runtime_rejects_invalid_protocol_credentials_before_http(
    tmp_path: Path,
    client_factory: _ClientFactory,
    options: dict[str, object],
    environment: dict[str, str],
    message: str,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise AssertionError("Invalid configuration must not issue HTTP requests")

    client_factory.handler = handler
    try:
        with pytest.raises(ConfigFailure, match=message) as caught:
            resolved = resolve_config(
                _config(
                    {
                        "youcom": {
                            **_instances("youcom"),
                            "credentials": [options],
                        }
                    }
                ),
                builtin_definitions(),
                {**runtime_environment(), **environment},
            )
            await Runtime.build(
                resolved,
                RuntimePaths.from_home(tmp_path),
                http_client_factory=client_factory,
            )
        assert caught.value.code is ErrorCode.CONFIG_ERROR
        assert client_factory.clients == []
        assert requests == []
    finally:
        for client in client_factory.clients:
            await client.aclose()


@pytest.mark.parametrize(
    ("search_enabled", "fetch_enabled"),
    [(True, False), (False, True), (True, True), (False, False)],
    ids=["search-only", "fetch-only", "both", "disabled"],
)
async def test_youcom_mcp_runtime_obeys_capability_switches(
    tmp_path: Path,
    client_factory: _ClientFactory,
    search_enabled: bool,
    fetch_enabled: bool,
) -> None:
    name = "youcom"
    options: dict[str, object] = {}
    if not search_enabled and not fetch_enabled:
        invalid = {"api_key_env": "MISSING", "api_url": "https://api.you.com/mcp/unsupported"}
        with pytest.raises(
            ConfigFailure,
            match=(
                r"^providers\.youcom\.credentials\[0\]\.api_url: "
                r"Unsupported You\.com MCP endpoint$"
            ),
        ):
            await _build_runtime(
                tmp_path,
                {"youcom": _youcom_mcp_config(search=False, fetch=False, **invalid)},
                client_factory,
            )
        assert not client_factory.clients
        options = {"api_key_env": "MISSING", "api_url": "https://ydc-index.io"}
    runtime = await _build_runtime(
        tmp_path,
        {"youcom": _youcom_mcp_config(search=search_enabled, fetch=fetch_enabled, **options)},
        client_factory,
    )
    try:
        find, read = _OPERATIONS[name]
        assert tuple(runtime.bindings.search_view) == (
            *((InstanceKey(name, find),) if search_enabled else ()),
            InstanceKey("secondary", "web"),
        )
        assert tuple(runtime.bindings.fetch_view) == (
            (InstanceKey(name, read),) if fetch_enabled else ()
        )
        assert len(client_factory.clients) == 2 + int(search_enabled or fetch_enabled)
        if not search_enabled and not fetch_enabled:
            assert not runtime.bindings.fetch_view
    finally:
        await runtime.aclose()


async def test_youcom_mcp_runtime_closes_client_once(
    tmp_path: Path, client_factory: _ClientFactory
) -> None:
    runtime = await _build_runtime(tmp_path, {"youcom": _youcom_mcp_config()}, client_factory)
    await runtime.aclose()
    await runtime.aclose()
    assert len(client_factory.clients) == 3
    assert all(client.close_calls == 1 for client in client_factory.clients)


def _youcom_mcp_response(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    tool = body["params"]["name"]
    if tool == "you-search":
        payload: dict[str, object] = {"results": {"web": []}}
    else:
        assert tool == "you-extract"
        payload = {
            "output": {
                "url": str(_TARGET),
                "contents": {"full_page": {"markdown": _BODY}},
            }
        }
    return httpx.Response(
        200,
        json={"jsonrpc": "2.0", "id": body["id"], "result": {"structuredContent": payload}},
    )


async def test_youcom_mcp_search_and_fetch_share_concurrency(
    tmp_path: Path,
    client_factory: _ClientFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    name = "youcom"
    search_entered = asyncio.Event()
    release_search = asyncio.Event()
    fetch_entered = asyncio.Event()
    scheduler_waiting = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "llm-primary.example.test":
            return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": true}'}}]})
        body = json.loads(request.content)
        if body["params"]["name"] == "you-search":
            search_entered.set()
            await release_search.wait()
        else:
            fetch_entered.set()
        return _youcom_mcp_response(request)

    client_factory.handler = handler
    runtime = await _build_runtime(
        tmp_path, {"youcom": _youcom_mcp_config(max_concurrency=1)}, client_factory
    )
    logger = logging.getLogger("agent_search_gateway.fetch.sources")
    caplog.set_level(logging.DEBUG, logger=logger.name)
    waiting_handler = _SchedulerWaitingHandler(scheduler_waiting)
    logger.addHandler(waiting_handler)
    try:
        search_target, fetch_target = _pair(runtime, name)
        gate = configured_capacity(search_target)
        assert configured_capacity(fetch_target) is gate
        async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
            search = tasks.create_task(
                runtime.search_orchestrator.search(
                    SearchRequest(keywords=("runtime query",)), request_id="12345678"
                )
            )
            await search_entered.wait()
            fetch = tasks.create_task(
                runtime.fetch_orchestrator._scheduler.fetch_until_accepted(_TARGET, prepared={})
            )
            await scheduler_waiting.wait()
            assert not fetch_entered.is_set()
            assert gate.in_use == 1
            release_search.set()
            await fetch_entered.wait()
        assert Path(search.result()).is_file()
        assert fetch.result().kind == "accepted"
        assert gate.in_use == 0
        assert gate.max_observed_in_use == 1
    finally:
        release_search.set()
        logger.removeHandler(waiting_handler)
        await runtime.aclose()


@pytest.mark.parametrize("name", ["tinyfish", "brightdata", "youcom"])
async def test_provider_credential_endpoints_and_options(tmp_path: Path, name: str) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if name == "tinyfish":
            return httpx.Response(
                200,
                json={"results": [{"url": str(_TARGET), "text": _BODY}]}
                if request.method == "POST"
                else {"results": []},
            )
        if name == "brightdata":
            if "data_format" in json.loads(request.content):
                return httpx.Response(200, text=_BODY)
            return httpx.Response(200, json={"organic": []})
        if request.url.path == "/mcp/free":
            return _youcom_mcp_response(request)
        return _response("youcom", search=request.url.path.endswith("search"))

    members = []
    for index, env in enumerate(("FIRST", "SECOND")):
        if name == "tinyfish":
            member = {
                "api_key_env": env,
                "search_api_url": f"https://search-{index}.test",
                "fetch_api_url": f"https://fetch-{index}.test",
            }
        elif name == "brightdata":
            member = {
                "api_key_env": env,
                "api_url": f"https://account-{index}.test",
                "search_zone": f"search-{index}",
                "fetch_zone": f"fetch-{index}",
            }
        elif index == 0:
            member = {"api_key_env": env, "api_url": "https://rest.test"}
        else:
            member = {"api_url": "https://api.you.com/mcp/free"}
        members.append(member)
    web: dict[str, object] = {name: {**_instances(name), "credentials": members}}
    registry = builtin_definitions()
    env_values = {**runtime_environment(), "FIRST": "one", "SECOND": "two"}
    config = resolve_config(_config(web), registry, env_values)
    runtime = await Runtime.build(
        config,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        search, fetch = _pair(runtime, name)
        for _ in members:
            assert await search.search("test query") == []
        for _ in members:
            assert (await fetch.fetch(_TARGET)).content == _BODY
        if name == "tinyfish":
            assert [r.url.host for r in requests] == [
                "search-0.test",
                "search-1.test",
                "fetch-0.test",
                "fetch-1.test",
            ]
            assert [r.headers["x-api-key"] for r in requests] == ["one", "two"] * 2
        elif name == "brightdata":
            assert [r.url.host for r in requests] == ["account-0.test", "account-1.test"] * 2
            assert [json.loads(r.content)["zone"] for r in requests] == [
                "search-0",
                "search-1",
                "fetch-0",
                "fetch-1",
            ]
            assert [r.headers["authorization"].split()[-1] for r in requests] == ["one", "two"] * 2
        else:
            assert [r.url.host for r in requests] == ["rest.test", "api.you.com"] * 2
            assert [r.headers.get("x-api-key") for r in requests] == ["one", None] * 2
    finally:
        await runtime.aclose()


def test_disabled_youcom_validates_url_without_loading_environment() -> None:
    declaration = _youcom_mcp_config(
        search=False,
        fetch=False,
        api_key_env="MISSING",
        api_url="not-a-url",
    )
    with pytest.raises(ConfigFailure, match=r"providers\.youcom\.credentials\[0\]\.api_url"):
        resolve_config(
            _config({"youcom": declaration}), builtin_definitions(), runtime_environment()
        )
