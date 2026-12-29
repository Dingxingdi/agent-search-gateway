import asyncio
import json
import logging
import tomllib
from functools import partial
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.config.resolve import resolve_config
from agent_search_gateway.contracts.inputs import SearchInputs
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest
from agent_search_gateway.credentials.pool import CredentialPool
from agent_search_gateway.credentials.rate_limit import make_rate_gate
from agent_search_gateway.errors import ConfigFailure, ErrorCode, ExecutionFailure
from agent_search_gateway.providers.http import HttpExecutor, HttpStatusFailure
from agent_search_gateway.providers.native.pooled import PooledAcademicProvider, PooledWebProvider
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.providers.native.valyu.search import ValyuProvider
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.url_normalization import normalize_url
from tests.runtime.conftest import configured_capacity, only_member, openalex_response
from tests.support.agent_cli import write_fake_cli
from tests.support.alphaxiv import AlphaXivRecorder, read_call
from tests.support.controlled import ManualClock
from tests.support.instance_config import runtime_config, runtime_environment
from tests.support.instance_gateway import CountingAsyncClient
from tests.support.search_markdown import web_markdown
from tests.support.template_config import resolve_dblp_template
from tests.support.unified_quotas import QuotaClock


@pytest.mark.parametrize(("anonymous", "interval"), [(False, 0.5), (True, 1.0)])
@pytest.mark.parametrize("override", [{"app": "alternate"}, {"h": 5}])
async def test_dblp_overrides_share_credential_timing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    anonymous: bool,
    interval: float,
    override: dict[str, object],
) -> None:
    clock = QuotaClock(monkeypatch)
    sent: list[tuple[float, httpx.QueryParams]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append((clock.now, request.url.params))
        return httpx.Response(200, text="<result><hits /></result>")

    runtime = await Runtime.build(
        resolve_dblp_template(anonymous=anonymous),
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        provider = runtime.bindings.search_view[InstanceKey("dblp", "search_publ")].target
        assert isinstance(provider, PooledAcademicProvider)
        await provider.search("first", effective_options=provider.prepare_options("search", {}))
        options = provider.prepare_options("search", override)
        second = asyncio.create_task(provider.search("second", effective_options=options))
        await asyncio.wait_for(clock.wait_until_sleeping(interval), timeout=2)
        await clock.advance_to(interval - 0.125)
        assert len(sent) == 1 and not second.done()
        await clock.advance_to(interval)
        await asyncio.wait_for(second, timeout=2)
        assert [time for time, _ in sent] == [0, interval]
        assert ("app" in sent[0][1]) is not anonymous
        for key, value in override.items():
            assert sent[1][1][key] == str(value)
    finally:
        await runtime.aclose()


def _provider_example() -> dict[str, object]:
    template = tomllib.loads((Path(__file__).parents[2] / "config.example.toml").read_text())
    providers = template["providers"]
    raw = runtime_config({name: providers[name] for name in ("alphaxiv", "epochal")})
    raw["retry"] = {"max_attempts": 1}
    return raw


@pytest.mark.parametrize(
    ("academic", "fetch"), [(False, False), (True, False), (False, True), (True, True)]
)
@pytest.mark.parametrize(
    ("search", "read"), [(False, False), (True, False), (False, True), (True, True)]
)
async def test_opt_in_service_switches(
    tmp_path: Path, academic: bool, fetch: bool, search: bool, read: bool
) -> None:
    raw = _provider_example()
    web = raw["providers"]
    assert isinstance(web, dict)
    for row in web["alphaxiv"]["instances"]:
        row["enabled"] = fetch if row["interface"] == "fetch" else academic
    for row in web["epochal"]["instances"]:
        row["enabled"] = read if row["interface"] == "fetch" else search
    env = runtime_environment()
    registry = builtin_definitions()
    for active, ref, value in (
        (academic or fetch, "ALPHAXIV_API_KEY", "one"),
        (search or read, "EPOCHAL_API_KEY", "keyless"),
    ):
        if active:
            with pytest.raises(ConfigFailure) as missing:
                resolve_config(raw, registry, env)
            assert missing.value.code is ErrorCode.CONFIG_ERROR
            env[ref] = value

    clients: list[httpx.AsyncClient] = []
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"results": []})

    def client_factory(**kwargs: object) -> httpx.AsyncClient:
        clients.append(httpx.AsyncClient(transport=httpx.MockTransport(respond)))
        return clients[-1]

    resolved = resolve_config(raw, registry, env)
    runtime = await Runtime.build(
        resolved,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=client_factory,
    )
    try:
        assert not requests
        assert list(runtime.bindings.search_view) == [
            *(
                [
                    InstanceKey("alphaxiv", "discover_papers"),
                    InstanceKey("alphaxiv", "lookup_paper"),
                ]
                * academic
            ),
            *([InstanceKey("epochal", "search")] * search),
            InstanceKey("secondary", "web"),
        ]
        assert (
            list(runtime.bindings.fetch_view)
            == [InstanceKey("alphaxiv", "get_paper_content")] * fetch
            + [InstanceKey("epochal", "fetch")] * read
        )
        if search:
            target = runtime.bindings.search_view[InstanceKey("epochal", "search")].target
            assert isinstance(target, PooledWebProvider)
            assert await target.search("query") == []
            assert [r.headers["x-api-key"] for r in requests] == ["keyless"]
    finally:
        await runtime.aclose()
    assert clients and all(client.is_closed for client in clients)


@pytest.mark.parametrize("separate", [False, True])
async def test_alphaxiv_interfaces_reserve_from_one_shared_pool(
    tmp_path: Path, separate: bool
) -> None:
    raw = _provider_example()
    web = raw["providers"]
    assert isinstance(web, dict)
    for row in (*web["alphaxiv"]["instances"], *web["epochal"]["instances"]):
        row["enabled"] = True
    for table in (web["alphaxiv"], web["epochal"]):
        table["credentials"][0]["max_concurrency"] = 1
    if separate:
        web["alphaxiv"]["credentials"].append(
            dict(api_key_env="PAPER", api_url="https://reader.test/mcp/v1", max_concurrency=2)
        )
    env = {
        "ALPHAXIV_API_KEY": "one",
        "PAPER": "two",
        "EPOCHAL_API_KEY": "three",
        **runtime_environment(),
    }
    recorder = AlphaXivRecorder()
    entered, release, busy, resume = (asyncio.Event() for _ in range(4))
    both = asyncio.Event()
    tools: list[str] = []
    epochal_paths: list[str] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.epochal.com":
            epochal_paths.append(request.url.path)
            if request.url.path == "/v1/search":
                busy.set()
                await resume.wait()
                return httpx.Response(200, json={"results": []})
            return httpx.Response(200, json={"status": "success", "content": "page"})
        tool = read_call(request).name
        if tool != "get_paper_content":
            tools.append(tool)
            entered.set()
            if len(tools) == 2:
                both.set()
            await release.wait()
        return await recorder(request)

    config = resolve_config(raw, builtin_definitions(), env)
    runtime = await Runtime.build(
        config,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        views = runtime.bindings
        paper = views.search_view[InstanceKey("alphaxiv", "discover_papers")].target
        lookup = views.search_view[InstanceKey("alphaxiv", "lookup_paper")].target
        reader = views.fetch_view[InstanceKey("alphaxiv", "get_paper_content")].target
        search = views.search_view[InstanceKey("epochal", "search")].target
        epochal = views.fetch_view[InstanceKey("epochal", "fetch")].target
        assert isinstance(paper, PooledAcademicProvider) and isinstance(reader, PooledWebProvider)
        assert isinstance(lookup, PooledAcademicProvider)
        assert isinstance(epochal, PooledWebProvider) and isinstance(search, PooledWebProvider)
        assert epochal._pool is search._pool
        assert reader._pool is paper._pool is lookup._pool
        capacity = reader._pool._members[0].capacity
        assert capacity is not None and capacity.limit == 1
        inputs = SearchInputs("graph", "Which graphs?", ("graph",))
        binding = paper.bind_prepared_search(inputs, paper.prepare_search_options(None))
        lookup_binding = lookup.bind_prepared_search(inputs, lookup.prepare_search_options(None))
        assert binding is not None and lookup_binding is not None
        url = normalize_url("https://arxiv.org/abs/1706.03762")
        async with asyncio.timeout(4), asyncio.TaskGroup() as group:
            result = group.create_task(
                paper.search(binding.query, effective_options=binding.options)
            )
            await entered.wait()
            assert capacity.in_use == 1
            assert tools == ["discover_papers"]
            lookup_result = group.create_task(
                lookup.search(lookup_binding.query, effective_options=lookup_binding.options)
            )
            if separate:
                await both.wait()
                spare = reader._pool._members[1].capacity
                assert spare is not None and spare.in_use == 1
            else:
                assert await reader.try_reserve_fetch() is None
                release.set()
                await result
                await lookup_result
            assert (await reader.fetch(url)).content == "Synthetic paper text."
            assert result.done() is lookup_result.done() is (not separate)
            [call] = recorder.by_tool["get_paper_content"]
            assert call.request.url.host == ("reader.test" if separate else "api.alphaxiv.org")
            assert call.request.headers["authorization"] == (
                "Bearer two" if separate else "Bearer one"
            )
            release.set()
            group.create_task(search.search("question"))
            await busy.wait()
            assert await epochal.try_reserve_fetch() is None
            assert epochal_paths == ["/v1/search"]
            resume.set()
        assert tools == ["discover_papers", "lookup_paper"]
        if separate:
            assert spare is not None and spare.max_observed_in_use == 2
        assert len(result.result()) == len(lookup_result.result()) == 1
        assert (await epochal.fetch(url)).content == "page"
        assert epochal_paths == ["/v1/search", "/v1/fetch"]
        assert all(m.capacity is not None and m.capacity.in_use == 0 for m in paper._pool._members)
        assert configured_capacity(epochal).in_use == 0
    finally:
        await runtime.aclose()


async def test_runtime_instantiates_only_enabled_academic_providers_in_configured_order(
    tmp_path: Path,
) -> None:
    registry = builtin_definitions()
    raw = runtime_config()
    providers = raw["providers"]
    assert isinstance(providers, dict)
    providers.update(
        {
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
            "arxiv": {
                "instances": [
                    {
                        "name": "query",
                        "interface": "academic",
                        "endpoint": "query",
                        "enabled": False,
                    }
                ]
            },
            "openalex": {
                "instances": [
                    {"name": "works", "interface": "academic", "endpoint": "works", "enabled": True}
                ],
                "credentials": [{"api_key_env": "ENV_PAPER", "max_concurrency": 2}],
            },
        }
    )
    resolved = resolve_config(
        raw,
        registry,
        {
            "ENV_A": "value-ENV_A",
            "ENV_B": "value-ENV_B",
            "ENV_C": "value-ENV_C",
            "ENV_D": "value-ENV_D",
            "ENV_E": "value-ENV_E",
            "ENV_F": "value-ENV_F",
            "ENV_CORE": "value-ENV_CORE",
            "ENV_PAPER": "paper",
        },
    )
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
    academic = {
        key: bound.target
        for key, bound in runtime.bindings.search_view.items()
        if bound.resolved.interface == "academic"
    }
    assert list(academic) == [InstanceKey("core", "search_works"), InstanceKey("openalex", "works")]
    assert runtime.bindings.resolver is None
    assert [configured_capacity(p).limit for p in academic.values()] == [4, 2]
    assert runtime.search_orchestrator._search_view is runtime.bindings.search_view
    assert runtime.search_orchestrator._paper_aggregator._priority == {"core": 0, "openalex": 1}
    assert runtime.search_orchestrator._paper_resolver is None
    assert runtime.search_orchestrator._store is runtime.store

    await runtime.aclose()
    assert all(client.close_calls == 1 for client in clients)


@pytest.mark.parametrize(
    ("api_url", "expected_url", "terms", "question", "encoded_query", "status"),
    [
        pytest.param(
            None,
            "https://api.dblp.org/v1/search/publ/api",
            "café & graphs",
            None,
            b"caf%C3%A9+%26+graphs",
            200,
            id="default-encoded-terms",
        ),
        pytest.param(
            "https://dblp.org/search/publ/api",
            "https://dblp.org/search/publ/api",
            "graph methods",
            "Which graphs?",
            b"graph+methods",
            200,
            id="legacy-prefers-terms",
        ),
        pytest.param(
            "https://papers.example.test/prefix/search/publ/api",
            "https://papers.example.test/prefix/search/publ/api",
            None,
            "Which graphs?",
            b"Which+graphs%3F",
            200,
            id="custom-question-only",
        ),
        pytest.param(
            "https://dblp.org/search/publ/api",
            "https://dblp.org/search/publ/api",
            "graphs",
            None,
            b"graphs",
            403,
            id="legacy-rejected",
        ),
        pytest.param(
            "https://papers.example.test/prefix/search/publ/api",
            "https://papers.example.test/prefix/search/publ/api",
            "graphs",
            None,
            b"graphs",
            403,
            id="custom-rejected",
        ),
    ],
)
async def test_dblp_runtime_preserves_selected_endpoint_and_query(
    tmp_path: Path,
    api_url: str | None,
    expected_url: str,
    terms: str | None,
    question: str | None,
    encoded_query: bytes,
    status: int,
) -> None:
    credential = {} if api_url is None else {"api_url": api_url}
    raw = runtime_config(
        {
            "dblp": {
                "instances": [
                    {
                        "name": "search_publ",
                        "interface": "academic",
                        "endpoint": "search_publ",
                        "enabled": True,
                    }
                ],
                "credentials": [credential],
            }
        }
    )
    raw["retry"] = {"max_attempts": 2}
    registry = builtin_definitions()
    resolved = resolve_config(raw, registry, runtime_environment())
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if status == 403:
            return httpx.Response(403, text="<html><body>Access denied</body></html>")
        return httpx.Response(200, text="<result><hits /></result>")

    runtime = await Runtime.build(
        resolved,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        provider = runtime.bindings.search_view[InstanceKey("dblp", "search_publ")].target
        assert isinstance(provider, PooledAcademicProvider)
        assert provider.name == "dblp"
        binding = provider.bind_prepared_search(
            SearchInputs(terms, question), provider.prepare_search_options({"h": 5})
        )
        assert binding is not None
        if status == 403:
            with pytest.raises(HttpStatusFailure) as caught:
                await provider.search(binding.query, effective_options=binding.options)
            assert caught.value.status_code == 403
        else:
            assert await provider.search(binding.query, effective_options=binding.options) == []
        [request] = requests
        assert request.method == "GET"
        assert str(request.url.copy_with(query=None)) == expected_url
        assert request.url.query == b"q=" + encoded_query + b"&format=xml&h=5"
        assert "authorization" not in request.headers
    finally:
        await runtime.aclose()


@pytest.mark.parametrize("web, academic", [(True, False), (False, True), (True, True)])
async def test_valyu_interfaces_select_members_of_one_pool(
    tmp_path: Path, web: bool, academic: bool
) -> None:
    ref = "VALYU_API_KEY"

    def members(category: str) -> list[dict[str, object]]:
        return [
            {
                "api_key_env": f"{ref}_{index}",
                "api_url": f"https://{category}-{index}.test",
                "max_concurrency": 1,
                "rate_limits": [{"requests": 1, "period_seconds": 600}],
            }
            for index in range(2)
        ]

    raw = runtime_config(
        {
            "valyu": {
                "instances": [
                    {"endpoint": "search", "name": "general", "interface": "web", "enabled": web},
                    {
                        "endpoint": "search",
                        "name": "papers",
                        "interface": "academic",
                        "enabled": academic,
                    },
                    {
                        "name": "contents",
                        "interface": "fetch",
                        "endpoint": "contents",
                        "enabled": web,
                    },
                ],
                "credentials": members("web"),
                "credential_strategy": "fill_first",
            }
        }
    )
    raw["retry"] = {"max_attempts": 1}
    calls: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        kind = body["search_type"]
        assert request.method == "POST" and request.url.path == "/v1/search"
        assert body == {
            "query": "topic",
            "search_type": kind,
            **({"included_sources": ["academic"]} if kind == "proprietary" else {}),
        }
        calls.append((request.url.host, kind))
        return httpx.Response(200, json={"success": True, "results": []})

    runtime = await Runtime.build(
        resolve_config(
            raw,
            builtin_definitions(),
            {f"{ref}_0": "first", f"{ref}_1": "second", **runtime_environment()},
        ),
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(respond), **kwargs
        ),
    )
    try:
        assert list(runtime.bindings.search_view) == [
            *([InstanceKey("valyu", "general")] * web),
            *([InstanceKey("valyu", "papers")] * academic),
            InstanceKey("secondary", "web"),
        ]
        assert runtime.bindings.resolver is None
        if web:
            search = runtime.bindings.search_view[InstanceKey("valyu", "general")].target
            assert isinstance(search, PooledWebProvider)
            assert await search.search("topic") == []
            assert calls == [("web-0.test", "web")]
        if academic:
            paper = runtime.bindings.search_view[InstanceKey("valyu", "papers")].target
            assert isinstance(paper, PooledAcademicProvider)
            if web:
                fetch = runtime.bindings.fetch_view[InstanceKey("valyu", "contents")].target
                assert isinstance(fetch, PooledWebProvider)
                assert fetch._pool is paper._pool
                w, a = paper._pool._members
                assert w.rate is not None and a.rate is not None and w.rate is not a.rate
                assert w.capacity is not a.capacity
                assert w.rate.next_available_in_seconds() > 0
                assert a.rate.next_available_in_seconds() == 0
                adapter = a.adapter.require_academic(("search", "academic"))
                assert isinstance(adapter, ValyuProvider)
                assert isinstance(adapter._http, HttpExecutor)
                assert adapter._http._rate_gate is a.rate
                reservation = await fetch.try_reserve_fetch()
                assert reservation is not None
                try:
                    assert reservation.index == 1
                    assert reservation.member.capacity is not None
                    assert reservation.member.capacity.in_use == 1
                    assert await fetch.try_reserve_fetch() is None
                finally:
                    await reservation.release()
            async with asyncio.timeout(2):
                assert await paper.search("topic") == []
            assert calls == ([("web-0.test", "web")] if web else []) + [
                ("web-1.test" if web else "web-0.test", "proprietary")
            ]
    finally:
        await runtime.aclose()


@pytest.mark.parametrize("configured", [False, True])
async def test_academic_and_oa_credential_endpoints_and_contacts(
    tmp_path: Path, configured: bool
) -> None:
    raw = runtime_config({})
    providers = raw["providers"]
    assert isinstance(providers, dict)
    providers.update(
        {
            "crossref": {
                "instances": [
                    {"name": "works", "interface": "academic", "endpoint": "works", "enabled": True}
                ],
                "credentials": [
                    {"api_url": f"https://crossref-{i}.test", "contact_email_env": env}
                    for i, env in enumerate(("FIRST", "SECOND"))
                ],
            }
        }
    )
    providers.update(
        {
            "unpaywall": {
                "instances": [
                    {
                        "name": "doi",
                        "interface": "resolve",
                        "endpoint": "doi",
                        "enabled": True,
                        "extra_body": {"filter": "图 +&"} if configured else {},
                    }
                ],
                "credentials": [
                    {"api_url": f"https://oa-{i}.test", "contact_email_env": env}
                    for i, env in enumerate(("FIRST", "SECOND"))
                ],
            }
        }
    )
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host.startswith("oa-"):
            return httpx.Response(404)
        return httpx.Response(200, json={"message": {"items": []}})

    env = {
        "FIRST": "first@example.test",
        "SECOND": "second@example.test",
        "ENV_D": "example",
        "ENV_E": "example-e",
    }
    config = resolve_config(
        raw,
        builtin_definitions(),
        env,
    )
    runtime = await Runtime.build(
        config,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        provider = runtime.bindings.search_view[InstanceKey("crossref", "works")].target
        assert isinstance(provider, PooledAcademicProvider)
        assert runtime.bindings.resolver is not None
        for doi in ("10.1234/example", "10.1234/another"):
            assert await provider.search("test query") == []
            assert await runtime.bindings.resolver.resolve(f"doi:{doi.upper()}") is None
        assert await runtime.bindings.resolver.resolve("10.1234/example") is None
        assert [r.url.host for r in requests] == [
            "crossref-0.test",
            "oa-0.test",
            "crossref-1.test",
            "oa-1.test",
        ]
        assert [r.url.params.get("email") or r.url.params["mailto"] for r in requests] == [
            env["FIRST"],
            env["FIRST"],
            env["SECOND"],
            env["SECOND"],
        ]
        extra = b"&filter=%E5%9B%BE+%2B%26" if configured else b""
        assert [r.url.raw_path for r in requests[1::2]] == [
            b"/10.1234%2Fexample?email=first%40example.test" + extra,
            b"/10.1234%2Fanother?email=second%40example.test" + extra,
        ]
    finally:
        await runtime.aclose()


@pytest.mark.parametrize("outage", ["unavailable", "timeout"])
async def test_unpaywall_defaults_apply_only_to_cache_misses(tmp_path: Path, outage: str) -> None:
    entered = asyncio.Event()
    joined = asyncio.Event()
    release = asyncio.Event()
    requests: list[httpx.Request] = []

    unavailable = True

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/works":
            return openalex_response("retry")
        requests.append(request)
        if len(requests) == 1:
            entered.set()
            await release.wait()
        if request.url.path.endswith("/missing"):
            return httpx.Response(404)
        if request.url.path.endswith("/retry") and unavailable:
            if outage == "timeout":
                raise httpx.ReadTimeout("fixture timeout", request=request)
            return httpx.Response(503, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"is_oa": True})

    runtime = await build_oa_runtime(
        RuntimePaths.from_home(tmp_path),
        httpx.MockTransport(respond),
        credentials=[{"api_url": "https://oa.test/v2"}],
        resolve_defaults={"fixture_filter": "native value"},
    )
    try:
        resolver = runtime.bindings.resolver
        assert resolver is not None

        async def wait_for_shared_lookup() -> None:
            joined.set()
            await resolver.resolve("doi:10.1234/Example")

        async with asyncio.timeout(3), asyncio.TaskGroup() as group:
            leader = group.create_task(resolver.resolve("https://doi.org/10.1234/EXAMPLE"))
            await entered.wait()
            follower = group.create_task(resolver.resolve("10.1234/example"))
            waiter = group.create_task(wait_for_shared_lookup())
            await joined.wait()
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            release.set()
        result = leader.result()
        assert result is not None and result.is_open_access is True
        assert follower.result() is result
        assert await resolver.resolve("10.1234/example") is result
        assert await resolver.resolve("10.1234/missing") is None
        assert await resolver.resolve("10.1234/MISSING") is None

        path = await runtime.search_orchestrator.search(
            SearchRequest(keywords=("q",)), request_id="11111111"
        )
        [paper] = [json.loads(line) for line in Path(path).read_text().splitlines()]
        assert paper["identifiers"]["doi"] == "10.1234/retry"
        assert paper["is_open_access"] is None
        assert runtime.store.get(normalize_url("https://publisher.test/retry")) is not None
        unavailable = False
        recovered = await resolver.resolve("10.1234/RETRY")
        assert recovered is not None and recovered.is_open_access is True
        assert await resolver.resolve("10.1234/retry") is recovered
        assert [r.url.raw_path.partition(b"?")[0] for r in requests] == [
            b"/v2/10.1234%2Fexample",
            b"/v2/10.1234%2Fmissing",
            *[b"/v2/10.1234%2Fretry"] * 3,
        ]
        for request in requests:
            assert request.method == "GET" and request.url.host == "oa.test"
            assert request.url.params.multi_items() == [
                ("email", "fixture@example.test"),
                ("fixture_filter", "native value"),
            ]
    finally:
        release.set()
        await runtime.aclose()


async def build_oa_runtime(
    paths: RuntimePaths,
    transport: httpx.MockTransport,
    *,
    credentials: list[dict[str, object]],
    command: Path | None = None,
    resolve_defaults: dict[str, object] | None = None,
) -> Runtime:

    raw = runtime_config({})
    providers = raw["providers"]
    assert isinstance(providers, dict)
    providers.update(
        {
            "openalex": {
                "instances": [
                    {"name": "works", "interface": "academic", "endpoint": "works", "enabled": True}
                ],
                "credentials": [{"api_key_env": "ENV_A"}],
            }
        }
    )
    providers.update(
        {
            "unpaywall": {
                "instances": [
                    {
                        "name": "doi",
                        "interface": "resolve",
                        "endpoint": "doi",
                        "enabled": True,
                        "extra_body": resolve_defaults if resolve_defaults is not None else {},
                    }
                ],
                "credentials": [
                    {"contact_email_env": "CONTACT", **credential} for credential in credentials
                ],
            }
        }
    )
    raw["retry"] = {"max_attempts": 2, "request_timeout_seconds": 3}
    if command is not None:
        providers.update(
            {
                "antigravity": {
                    "credentials": [{"command": str(command)}],
                    "instances": [{"interface": "web", "name": "web", "enabled": True}],
                }
            }
        )
    config = resolve_config(
        raw,
        builtin_definitions(),
        {**runtime_environment(), "CONTACT": "fixture@example.test"},
    )
    return await Runtime.build(
        config,
        paths,
        http_client_factory=lambda **_: httpx.AsyncClient(transport=transport),
    )


async def test_runtime_shares_oa_results_across_paper_llm_and_agent_search(tmp_path: Path) -> None:
    names = ("positive", "negative", "complete")

    answer = web_markdown("https://agent.test/web", "Agent result")
    command = write_fake_cli(
        tmp_path,
        f'print(json.dumps({{"status": "SUCCESS", "response": {answer!r}}}))',
    )
    lookups: list[str] = []

    searches = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal searches
        if request.url.path == "/works":
            searches += 1
            response = openalex_response(*names)
            if searches == 1:
                return response
            payload = response.json()
            for item in payload["results"]:
                item["cited_by_count"] = 7
            return httpx.Response(200, json=payload)
        if request.url.path == "/v1/chat/completions":
            content = web_markdown("https://llm.test/web", "LLM result")
            return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})
        lookups.append(request.url.path)
        if request.url.path.endswith("/negative"):
            return httpx.Response(404)
        return httpx.Response(
            200,
            json={
                "is_oa": True,
                "oa_status": "gold",
                "best_oa_location": {
                    "url_for_landing_page": "https://oa.test/alternate",
                    "url_for_pdf": "https://oa.test/paper.pdf",
                    "license": "cc-by",
                },
            },
        )

    runtime = await build_oa_runtime(
        RuntimePaths.from_home(tmp_path),
        httpx.MockTransport(respond),
        credentials=[{"api_url": "https://oa.test"}],
        command=command,
    )
    try:
        for index, kind in enumerate((None, "secondary", "antigravity"), 1):
            providers = {"openalex": (SearchEntry("works"),)}
            if kind:
                providers[kind] = (SearchEntry("web"),)
            path = await runtime.search_orchestrator.search(
                SearchRequest(keywords=("q",), question="q", providers=providers),
                request_id=str(index) * 8,
            )
            rows = [json.loads(line) for line in Path(path).read_text().splitlines()]
            if kind:
                host = "llm" if kind == "secondary" else "agent"
                url = f"https://{host}.test/web"
                assert rows.pop(0) == {
                    "type": "web",
                    "url": url,
                    "abstract": "LLM result" if host == "llm" else "Agent result",
                }
                assert runtime.store.get(normalize_url(url)) is not None
            assert [row["title"] for row in rows] == list(names)
            for row, name in zip(rows, names, strict=True):
                landing = f"https://publisher.test/{name}"
                assert row["type"] == "paper"
                assert row["sources"] == ["openalex"]
                assert row["identifiers"]["doi"] == f"10.1234/{name}"
                assert row["citation_counts"] == ({"openalex": 7} if kind else {})
                assert row["url"] == landing
                assert runtime.store.get(normalize_url(landing)) is not None
            assert [
                (r["pdf_url"], r["is_open_access"], r["oa_status"], r["license"]) for r in rows
            ] == [
                ("https://oa.test/paper.pdf", True, "gold", "cc-by"),
                (None, None, "", ""),
                ("https://publisher.test/complete.pdf", False, "closed", "original"),
            ]
        assert searches == 3
        assert runtime.store.get(normalize_url("https://oa.test/alternate")) is None
        assert runtime.store.get(normalize_url("https://oa.test/paper.pdf")) is None
        assert runtime.store.get(normalize_url("https://publisher.test/complete.pdf")) is None
        assert sorted(lookups) == ["/10.1234/negative", "/10.1234/positive"]
    finally:
        await runtime.aclose()


async def test_oa_retries_and_fallback_precede_cache_admission(tmp_path: Path) -> None:
    sends: list[str] = []
    recovered = False

    def respond(request: httpx.Request) -> httpx.Response:
        sends.append(request.url.host)
        if recovered and request.url.host == "backup.test":
            return httpx.Response(200, json={"is_oa": False})
        return httpx.Response(503, headers={"Retry-After": "0"})

    paths = RuntimePaths.from_home(tmp_path)
    credentials: list[dict[str, object]] = [
        {"api_url": "https://first.test"},
        {"api_url": "https://backup.test"},
    ]
    transport = httpx.MockTransport(respond)
    runtime = await build_oa_runtime(paths, transport, credentials=credentials)
    doi = "10.1234/retry"
    try:
        resolver = runtime.bindings.resolver
        assert resolver is not None
        with pytest.raises(ExecutionFailure):
            await resolver.resolve(doi)
        exhausted = ["first.test"] * 2 + ["backup.test"] * 2
        assert sends == exhausted
        recovered = True
        result = await resolver.resolve(doi)
        assert result is not None and result.is_open_access is False
        assert await resolver.resolve(doi) == result
        successful = ["first.test"] * 2 + ["backup.test"]
        assert sends == exhausted + successful
    finally:
        await runtime.aclose()

    fresh = await build_oa_runtime(paths, transport, credentials=credentials)
    try:
        assert fresh.bindings.resolver is not None
        assert await fresh.bindings.resolver.resolve(doi) == result
        assert sends == exhausted + successful * 2
    finally:
        await fresh.aclose()


@pytest.mark.parametrize("capacity", [1, None])
async def test_oa_enrichment_obeys_configured_capacity(
    tmp_path: Path, capacity: int | None
) -> None:
    names = tuple(f"paper-{i}" for i in range(12))
    lookups: list[str] = []
    entered = asyncio.Event()
    release = asyncio.Event()
    active = 0
    peak = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal active, peak
        if request.url.path == "/works":
            payload = openalex_response(*names, "duplicate").json()
            duplicate = payload["results"][-1]
            duplicate["doi"] = "https://doi.org/10.1234/PAPER-0"
            duplicate["primary_location"]["pdf_url"] = "https://publisher.test/direct.pdf"
            return httpx.Response(200, json=payload)
        lookups.append(request.url.path)
        active += 1
        peak = max(peak, active)
        if active == (capacity or len(names)):
            entered.set()
        try:
            await release.wait()
            return httpx.Response(404)
        finally:
            active -= 1

    credential: dict[str, object] = {"rate_limits": [{"requests": 100000, "period_seconds": 86400}]}
    if capacity is not None:
        credential["max_concurrency"] = capacity
    runtime = await build_oa_runtime(
        RuntimePaths.from_home(tmp_path), httpx.MockTransport(respond), credentials=[credential]
    )
    try:
        gate = only_member(runtime.bindings.resolver).capacity
        async with asyncio.timeout(3), asyncio.TaskGroup() as group:
            search = group.create_task(
                runtime.search_orchestrator.search(
                    SearchRequest(keywords=("q",)), request_id="11111111"
                )
            )
            await entered.wait()
            if capacity is None:
                assert gate is None
            else:
                assert gate is not None and gate.in_use == gate.limit == capacity
            release.set()
        rows = [json.loads(line) for line in Path(search.result()).read_text().splitlines()]
        dois = [f"10.1234/{name}" for name in names]
        assert [row["identifiers"]["doi"] for row in rows] == dois
        assert rows[0]["pdf_url"] == "https://publisher.test/direct.pdf"
        assert sorted(lookups) == sorted(f"/v2/{doi}" for doi in dois)
        assert peak == (capacity or len(names))
        assert active == 0
        assert gate is None or gate.in_use == 0
    finally:
        await runtime.aclose()


@pytest.mark.parametrize("period", [2, 5])
async def test_oa_cache_bypasses_selection_and_rate_budget(
    tmp_path: Path, period: int, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock = ManualClock()
    waiting = asyncio.Event()

    async def sleep(delay: float) -> None:
        waiting.set()
        await clock.sleep(delay)

    monkeypatch.setattr(
        "agent_search_gateway.runtime.resources.CredentialPool",
        partial(CredentialPool, monotonic=clock.monotonic, sleep=sleep),
    )
    monkeypatch.setattr(
        "agent_search_gateway.runtime.resources.make_rate_gate",
        partial(make_rate_gate, monotonic=clock.monotonic, sleep=sleep),
    )
    sends: list[float] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sends.append(clock.now)
        return httpx.Response(404)

    caplog.set_level(logging.DEBUG)
    runtime = await build_oa_runtime(
        RuntimePaths.from_home(tmp_path),
        httpx.MockTransport(respond),
        credentials=[{"rate_limits": [{"requests": 1, "period_seconds": period}]}],
    )
    try:
        resolver = runtime.bindings.resolver
        assert resolver is not None
        member = only_member(resolver)
        assert member.rate is not None
        assert (
            member.adapter.require_resolver(("doi", "resolve"))._executor._rate_gate is member.rate
        )
        async with asyncio.timeout(3):
            assert await resolver.resolve("10.1234/cached") is None
            assert member.rate.next_available_in_seconds() == period
            assert await resolver.resolve("10.1234/cached") is None
            assert not waiting.is_set()
            miss = asyncio.create_task(resolver.resolve("10.1234/miss"))
            try:
                await waiting.wait()
                assert sends == [0]
                await clock.advance_to(min(3, period))
                if period > 3:
                    with pytest.raises(ExecutionFailure) as caught:
                        await miss
                    assert caught.value.reason == "rate_limit_wait_timeout"
                    assert sends == [0]
                    await clock.advance_to(period)
                    assert await resolver.resolve("10.1234/miss") is None
                else:
                    assert await miss is None
            finally:
                miss.cancel()
                await asyncio.gather(miss, return_exceptions=True)
        assert sends == [0, period]
        events = [getattr(record, "gateway_event", "") for record in caplog.records]
        assert events.count("credential_selected") == 2
        assert events.count("rate_gate_acquired") == 2
        assert events.count("http_attempt_completed") == 2
        assert not clock.sleepers
    finally:
        await runtime.aclose()
