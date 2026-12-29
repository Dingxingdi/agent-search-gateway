import asyncio
import json
from pathlib import Path
from typing import cast

import httpx
import pytest

from agent_search_gateway.config import resolve_config
from agent_search_gateway.contracts.execution import NativeAdapters, WebAdapter
from agent_search_gateway.contracts.inputs import (
    BoundSearch,
    SearchInputs,
    prefer_terms,
    require_terms,
)
from agent_search_gateway.contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    InstanceKey,
    ProviderDefinition,
)
from agent_search_gateway.contracts.options import OperationPolicy, OptionError, PreparedOptions
from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest
from agent_search_gateway.contracts.results import (
    KeywordSearchHit,
    PaperSearchHit,
    URLFetchCandidate,
)
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.credentials.rate_limit import SelectionBudget
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.providers.native.pooled import PooledAcademicProvider, PooledWebProvider
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.search.plan import WebCall, prepare_plan
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.url_normalization import NormalizedURL, normalize_url
from tests.support.fakes import (
    FakeAcademicSearchProvider,
    FakeKeywordSearchProvider,
    FakeURLFetchProvider,
)


def _config() -> dict[str, object]:
    return {
        "providers": {
            "llm": {
                "type": "llm",
                "credentials": [{"api_url": "https://llm.test", "api_key_env": "LLM"}],
                "instances": [
                    {
                        "protocol": "openai",
                        "endpoint": "chat_completions",
                        "name": "processor",
                        "interface": "processing",
                        "enabled": True,
                        "model": "test",
                    }
                ],
            }
        },
        "fetch_llm": {"providers": [{"provider": "llm", "instance": "processor"}]},
        "retry": {"max_attempts": 1},
    }


async def test_tavily_defaults_reach_pool_but_never_factory_kwargs(tmp_path: Path) -> None:
    raw = _config()
    domains = ["search.test"]
    providers = raw["providers"]
    assert isinstance(providers, dict)
    raw["providers"] = {
        "tavily": {
            "instances": [
                {
                    "name": "search",
                    "interface": "web",
                    "endpoint": "search",
                    "enabled": True,
                    "extra_body": {"include_domains": domains},
                },
                {
                    "name": "extract",
                    "interface": "fetch",
                    "endpoint": "extract",
                    "enabled": True,
                    "extra_body": {"extract_depth": "advanced"},
                },
            ],
            "credential_strategy": "fill_first",
            "credentials": [
                {"api_url": "https://a.test", "api_key_env": "A"},
                {"api_url": "https://b.test", "api_key_env": "B"},
            ],
        },
        **providers,
    }
    resolved = resolve_config(raw, builtin_definitions(), {"A": "one", "B": "two", "LLM": "llm"})
    provider = resolved.providers[0]
    assert [item.interface for item in provider.instances] == ["web", "fetch"]
    assert [member.options for member in provider.http_credentials] == [
        {"api_url": "https://a.test"},
        {"api_url": "https://b.test"},
    ]
    assert "search.test" not in repr(provider)
    domains.append("source-mutated.test")
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "a.test":
            return httpx.Response(401, json={})
        if request.url.path == "/search":
            return httpx.Response(200, json={"results": []})
        return httpx.Response(
            200, json={"results": [{"url": "https://target.test/", "raw_content": "body"}]}
        )

    runtime = await Runtime.build(
        resolved,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        search = runtime.bindings.search_view[InstanceKey("tavily", "search")].target
        fetch = runtime.bindings.fetch_view[InstanceKey("tavily", "extract")].target
        assert isinstance(search, PooledWebProvider)
        assert isinstance(fetch, PooledWebProvider)
        assert search is not fetch and search._pool is fetch._pool
        provider.instances[0].defaults["include_domains"] = ["resolved-mutated.test"]
        assert await search.search("query") == []
        assert (await fetch.fetch(normalize_url("https://target.test/"))).raw_content == "body"
        assert [req.url.host for req in requests] == ["a.test", "b.test"] * 2
        auth = [req.headers["authorization"] for req in requests]
        assert auth == ["Bearer one", "Bearer two"] * 2
        assert [json.loads(req.content) for req in requests] == [
            {"query": "query", "include_domains": ["search.test"]},
            {"query": "query", "include_domains": ["search.test"]},
            {"urls": ["https://target.test/"], "extract_depth": "advanced"},
            {"urls": ["https://target.test/"], "extract_depth": "advanced"},
        ]
    finally:
        await runtime.aclose()


async def test_endpoint_purpose_and_deepseek_primary_limit_are_independent(tmp_path: Path) -> None:
    raw = _config()
    providers = raw["providers"]
    assert isinstance(providers, dict)
    raw["providers"] = {
        "tinyfish": {
            "instances": [
                {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
            ],
            "credentials": [
                {
                    "api_key_env": key,
                    "search_api_url": f"https://{key}.test/search?{query}",
                    "fetch_api_url": f"https://{key}.test/fetch",
                }
                for key, query in (("a", "tenant=a"), ("b", "purp%6Fse="))
            ],
        },
        "deepseek": {
            "instances": [
                {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
            ],
            "credentials": [{"api_key_env": "d", "api_url": "https://d.test"}],
        },
        **providers,
    }
    resolved = resolve_config(raw, builtin_definitions(), dict(a="a", b="b", d="d", LLM="llm"))
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"results": []})

    runtime = await Runtime.build(
        resolved,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        tinyfish = runtime.bindings.search_view[InstanceKey("tinyfish", "search")].target
        deepseek = runtime.bindings.search_view[InstanceKey("deepseek", "search")].target
        assert isinstance(tinyfish, PooledWebProvider)
        assert isinstance(deepseek, PooledWebProvider)
        inputs = SearchInputs("g" * 129, "goal")
        tiny = tinyfish.bind_prepared_search(inputs, tinyfish.prepare_search_options(None))
        assert tiny == BoundSearch("g" * 129, PreparedOptions({}, False))
        with pytest.raises(OptionError, match="Protected"):
            tinyfish.bind_prepared_search(
                inputs, tinyfish.prepare_search_options({"purpose": "override"})
            )
        long = deepseek.bind_prepared_search(inputs, deepseek.prepare_search_options(None))
        valid = deepseek.bind_prepared_search(
            SearchInputs("g" * 128, "goal"), deepseek.prepare_search_options(None)
        )
        assert valid is not None and long is not None
        assert requests == []
        success, failure = await asyncio.gather(
            tinyfish.search(tiny.query, effective_options=tiny.options),
            deepseek.search(long.query, effective_options=long.options),
            return_exceptions=True,
        )
        assert success == [] and isinstance(failure, ExecutionFailure)
        [first] = requests
        assert first.url.query == b"tenant=a&query=" + b"g" * 129
        assert await deepseek.search(valid.query, effective_options=valid.options) == []
        assert await tinyfish.search(tiny.query, effective_options=tiny.options) == []
        _, second, third = requests
        assert json.loads(second.content) == {"query": "g" * 128, "ori_question": "goal"}
        assert third.url.query == b"purp%6Fse=&query=" + b"g" * 129
    finally:
        await runtime.aclose()


async def test_preflight_checks_all_query_endpoints_before_reservation(tmp_path: Path) -> None:
    raw = _config()
    providers = raw["providers"]
    assert isinstance(providers, dict)
    raw["providers"] = {
        "tinyfish": {
            "instances": [
                {"name": "search", "interface": "web", "endpoint": "search", "enabled": True},
                {
                    "name": "fetch",
                    "interface": "fetch",
                    "endpoint": "fetch",
                    "enabled": True,
                    "extra_body": {"tenant": {"nested": True}},
                },
            ],
            "credentials": [
                {
                    "api_key_env": key,
                    "search_api_url": f"https://{key}.test/search?{query}",
                    "fetch_api_url": f"https://{key}.test/fetch?region=west",
                }
                for key, query in (
                    ("a", "zone=a"),
                    ("b", "ten%61nt=bound&flag&tag=a%2Bb&tag=b"),
                )
            ],
        },
        **providers,
    }
    providers = raw["providers"]
    assert isinstance(providers, dict)
    providers.update(
        {
            "semantic_scholar": {
                "instances": [
                    {
                        "name": "paper_search",
                        "interface": "academic",
                        "endpoint": "paper_search",
                        "enabled": True,
                    }
                ],
                "credentials": [{"api_url": "https://academic.test/root?group+name=alpha"}],
            }
        }
    )
    resolved = resolve_config(
        raw,
        builtin_definitions(),
        {"a": "a", "b": "b", "LLM": "llm"},
    )
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"results": [], "data": []})

    runtime = await Runtime.build(
        resolved,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        view = runtime.bindings.search_view
        assert list(view) == [
            InstanceKey("tinyfish", "search"),
            InstanceKey("semantic_scholar", "paper_search"),
        ]
        web = view[InstanceKey("tinyfish", "search")].target
        papers = view[InstanceKey("semantic_scholar", "paper_search")].target
        assert isinstance(web, PooledWebProvider) and isinstance(papers, PooledAcademicProvider)
        invalid: tuple[
            tuple[PooledWebProvider | PooledAcademicProvider, dict[str, object]], ...
        ] = (
            (web, {"tenant": "x"}),
            (web, {"flag": ""}),
            (papers, {"group name": "override"}),
            (web, {"filter": "雪" * 7300}),
        )
        for target, fields in invalid:
            with pytest.raises(OptionError):
                target.prepare_search_options(fields)
            with pytest.raises(InputFailure) as rejected:
                prepare_plan(
                    SearchRequest(
                        question="graph", providers={target.name: (SearchEntry(extra_body=fields),)}
                    ),
                    view,
                )
            assert rejected.value.code == ErrorCode.BAD_REQUEST
        assert requests == []
        entry = SearchEntry("search", {"region": "雪 +%&"})
        request = SearchRequest(question="graph", providers={"tinyfish": (entry,)})
        [call] = prepare_plan(request, view).require_calls()
        assert isinstance(call, WebCall)
        assert await web.search("graph") == []
        assert (
            await call.provider.search(call.binding.query, effective_options=call.binding.options)
            == []
        )
        assert await papers.search("graph") == []
        first, second, paper = requests
        assert first.url.query == b"zone=a&query=graph"
        assert second.url.query == (
            b"ten%61nt=bound&flag&tag=a%2Bb&tag=b&query=graph&region=%E9%9B%AA+%2B%25%26"
        )
        assert paper.url.path == "/root/paper/search"
        assert paper.url.params.multi_items()[:2] == [("group name", "alpha"), ("query", "graph")]
    finally:
        await runtime.aclose()


@pytest.mark.parametrize("reverse", [False, True])
async def test_zenrows_validates_independent_endpoints_without_merging_queries(
    tmp_path: Path, reverse: bool
) -> None:
    raw = _config()
    endpoints = [
        ("automatic", "mo%64e=%61uto&tag&tag=a%2bb&tag="),
        ("manual", "premium_proxy=&js_render=false&tag=1&tag=2"),
    ]
    if reverse:
        endpoints.reverse()
    providers = raw["providers"]
    assert isinstance(providers, dict)
    raw["providers"] = {
        "zenrows": {
            "instances": [
                {"endpoint": "fetch", "name": "web", "interface": "web", "enabled": True},
                {"endpoint": "fetch", "name": "fetch", "interface": "fetch", "enabled": True},
            ],
            "credential_strategy": "fill_first",
            "credentials": [
                {
                    "api_url": f"https://{key}.test?{query}#mode=bad&js_render",
                    "api_key_env": key,
                }
                for key, query in endpoints
            ],
        },
        **providers,
    }
    environ = {"automatic": "one", "manual": "two", "LLM": "llm"}
    resolved = resolve_config(raw, builtin_definitions(), environ)
    assert resolved.providers[0].transport_kinds == tuple(key for key, _ in endpoints)
    calls: list[tuple[str, bytes]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.host, request.url.query))
        if request.url.host == endpoints[0][0] + ".test":
            return httpx.Response(400)
        if "extract" in request.url.params:
            return httpx.Response(200, json={"parsed": {"organic_results": []}})
        return httpx.Response(200, text="body")

    runtime = await Runtime.build(
        resolved,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        web = runtime.bindings.search_view[InstanceKey("zenrows", "web")].target
        fetch = runtime.bindings.fetch_view[InstanceKey("zenrows", "fetch")].target
        assert isinstance(web, PooledWebProvider) and isinstance(fetch, PooledWebProvider)
        assert web._pool is fetch._pool
        assert await web.search("topic") == []
        assert (await fetch.fetch(normalize_url("https://target.test/"))).content == "body"
        assert calls == [
            (f"{key}.test", f"{query}&apikey={environ[key]}&url={target}".encode())
            for target in (
                "https%3A%2F%2Fwww.google.com%2Fsearch%3Fq%3Dtopic&extract=auto",
                "https%3A%2F%2Ftarget.test%2F&response_type=markdown",
            )
            for key, query in endpoints
        ]
    finally:
        await runtime.aclose()


async def test_unbound_omission_keeps_positional_calls_but_rejects_even_empty_targets() -> None:
    class Legacy:
        name = "legacy"

        async def search(self, query: str) -> list[KeywordSearchHit]:
            return [KeywordSearchHit(query)]

    raw = Legacy()
    # Exercise an external adapter predating the keyword-only contract.
    member = CredentialMember(NativeAdapters({("search", "web"): cast(WebAdapter, raw)}))
    pool = CredentialPool[NativeAdapters]("web", raw.name, [member])
    facade = PooledWebProvider(
        pool, key=InstanceKey("legacy", "search"), adapter_key=("search", "web")
    )
    assert not facade.supports_options("search")
    assert facade.prepare_search_options(None) is None
    with pytest.raises(OptionError):
        facade.prepare_search_options({})
    assert await facade.search("query") == [KeywordSearchHit("query")]
    inputs = SearchInputs("terms", "question?")
    bound = facade.bind_prepared_search(inputs, None)
    assert bound == BoundSearch("question?", None)
    assert await facade.search(bound.query) == [KeywordSearchHit("question?")]


async def test_reserved_fetch_gives_each_member_an_independent_snapshot() -> None:
    class Mutating(FakeURLFetchProvider):
        async def fetch(
            self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
        ) -> URLFetchCandidate:
            await super().fetch(url, effective_options=effective_options)
            assert effective_options is not None
            nested = effective_options.values["nested"]
            assert isinstance(nested, list)
            nested.append("changed")
            raise ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "failed")

    first = Mutating("custom")
    second = FakeURLFetchProvider("custom")
    pool = CredentialPool[NativeAdapters](
        "web",
        "custom",
        [
            CredentialMember(NativeAdapters({("fetch", "fetch"): first})),
            CredentialMember(NativeAdapters({("fetch", "fetch"): second})),
        ],
    )
    provider = PooledWebProvider(
        pool,
        key=InstanceKey("custom", "fetch"),
        adapter_key=("fetch", "fetch"),
        policies={"fetch": OperationPolicy()},
        extra_body={"fetch": {"limit": 3, "format": "plain"}},
    )
    fields = ["one"]
    prepared = provider.prepare_options("fetch", {"nested": fields})
    fields.append("changed")
    reservation = await provider.try_reserve_fetch()
    assert reservation is not None
    try:
        await provider.fetch_reserved(
            normalize_url("https://target.test/"),
            reservation,
            SelectionBudget(1),
            effective_options=prepared,
        )
    finally:
        await reservation.release()
    expected = PreparedOptions({"limit": 3, "format": "plain", "nested": ["one"]}, True)
    assert first.options_calls == second.options_calls == [expected]
    assert prepared == expected
    assert provider.prepare_options("fetch", {}).values == {"limit": 3, "format": "plain"}


async def test_runtime_keeps_web_transports_and_academic_defaults_separate(tmp_path: Path) -> None:
    seen: list[str] = []

    def validate(fields: dict[str, object], kind: str) -> None:
        seen.append(kind)
        if kind == "guest" and fields.get("premium"):
            raise OptionError("Unsupported feature")

    members: list[FakeKeywordSearchProvider] = []

    def make_web(**kwargs: object) -> FakeKeywordSearchProvider:
        assert set(kwargs) <= {"name", "http_executor", "secret"}
        members.append(FakeKeywordSearchProvider("custom"))
        return members[-1]

    papers = FakeAcademicSearchProvider("custom")

    def make_papers(*, executor: object, api_key: object = None) -> FakeAcademicSearchProvider:
        return papers

    definition = ProviderDefinition(
        name="custom",
        authentication="optional",
        required_config_keys=frozenset(),
        allowed_config_keys=frozenset(),
        transport_kind=lambda settings, authenticated: "paid" if authenticated else "guest",
        endpoints={
            "search": EndpointDefinition.single(
                "web",
                EndpointBinding(
                    make_web,
                    OperationPolicy(validate_transport=validate),
                    KeywordSearchHit,
                    bind_search=prefer_terms,
                ),
            ),
            "papers": EndpointDefinition.single(
                "academic",
                EndpointBinding(
                    make_papers, OperationPolicy(), PaperSearchHit, bind_search=require_terms
                ),
            ),
            "reader": EndpointDefinition.single(
                "fetch",
                EndpointBinding(
                    lambda **kwargs: FakeURLFetchProvider("custom"),
                    None,
                    URLFetchCandidate,
                    supports_url=lambda url: str(url).endswith("/allowed"),
                ),
            ),
        },
    )
    raw = _config()
    providers = raw["providers"]
    assert isinstance(providers, dict)
    raw["providers"] = {
        "custom": {
            "instances": [
                {
                    "name": "search",
                    "interface": "web",
                    "endpoint": "search",
                    "enabled": True,
                    "extra_body": {"limit": 4},
                },
                {"name": "reader", "interface": "fetch", "endpoint": "reader", "enabled": True},
                {
                    "name": "papers",
                    "interface": "academic",
                    "endpoint": "papers",
                    "enabled": True,
                    "extra_body": {"limit": 5, "format": "text"},
                },
            ],
            "credentials": [{"api_key_env": "KEY"}, {}],
        },
        **providers,
    }
    config = resolve_config(raw, {"custom": definition}, {"KEY": "one", "LLM": "two"})
    runtime = await Runtime.build(
        config,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(500))
        ),
    )
    try:
        view = runtime.bindings.search_view
        search = view[InstanceKey("custom", "search")].target
        paper = view[InstanceKey("custom", "papers")].target
        fetch = runtime.bindings.fetch_view[InstanceKey("custom", "reader")].target
        assert isinstance(search, PooledWebProvider)
        assert isinstance(paper, PooledAcademicProvider)
        assert isinstance(fetch, PooledWebProvider)
        assert fetch.supports_url(normalize_url("https://example.org/allowed"))
        assert not fetch.supports_url(normalize_url("https://example.org/declined"))
        seen.clear()
        entry = SearchEntry("search", {"premium": True})
        with pytest.raises(InputFailure) as rejected:
            prepare_plan(SearchRequest(question="query", providers={"custom": (entry,)}), view)
        assert rejected.value.code is ErrorCode.BAD_REQUEST
        assert seen == ["paid", "guest"]
        both = SearchInputs("terms", "question?")
        question = SearchInputs(None, "question?")
        seen.clear()
        with pytest.raises(OptionError):
            search.prepare_search_options({"premium": True})
        assert seen == ["paid", "guest"]
        assert search.bind_prepared_search(
            both, search.prepare_search_options(None)
        ) == BoundSearch("terms", PreparedOptions({"limit": 4}, True))
        assert search.bind_prepared_search(
            question, search.prepare_search_options(None)
        ) == BoundSearch("question?", PreparedOptions({"limit": 4}, True))
        assert paper.bind_prepared_search(question, paper.prepare_search_options(None)) is None
        assert paper.bind_prepared_search(both, paper.prepare_search_options(None)) == BoundSearch(
            "terms", PreparedOptions({"limit": 5, "format": "text"}, True)
        )
        assert not any(member.calls for member in members)
        await search.search("query")
        await paper.search("query")
        assert members[0].options_calls == [PreparedOptions({"limit": 4}, True)]
        assert members[1].calls == []
        assert papers.options_calls == [PreparedOptions({"limit": 5, "format": "text"}, True)]
    finally:
        await runtime.aclose()
