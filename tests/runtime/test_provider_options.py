import json
from pathlib import Path
from typing import cast

import httpx
import pytest

from agent_search_gateway import provider_options
from agent_search_gateway.config import resolve_config
from agent_search_gateway.credential_pool import CredentialMember, CredentialPool
from agent_search_gateway.errors import ErrorCode, ExecutionFailure
from agent_search_gateway.paths import RuntimePaths
from agent_search_gateway.provider_options import OperationPolicy, OptionError, PreparedOptions
from agent_search_gateway.providers.academic.defaults import build_default_academic_registry
from agent_search_gateway.providers.academic.registry import (
    AcademicProviderRegistration,
    AcademicProviderRegistry,
)
from agent_search_gateway.providers.contracts import (
    KeywordSearchHit,
    ProviderCapabilities,
    URLFetchCandidate,
    WebAdapter,
)
from agent_search_gateway.providers.defaults import build_default_registry
from agent_search_gateway.providers.pooled import PooledWebProvider
from agent_search_gateway.providers.registry import ProviderRegistry, WebProviderRegistration
from agent_search_gateway.rate_limit import SelectionBudget
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.url_normalization import NormalizedURL, normalize_url
from tests.support.fakes import (
    FakeAcademicSearchProvider,
    FakeKeywordSearchProvider,
    FakeURLFetchProvider,
)


def _config() -> dict[str, object]:
    return {
        "llm_providers": {
            "llm": {
                "protocol": "openai",
                "api_endpoint": "chat_completions",
                "credentials": [{"api_url": "https://llm.test", "api_key_env": "LLM"}],
            }
        },
        "fetch_llm": {"providers": [{"provider": "llm", "model": "test"}]},
        "retry": {"max_attempts": 1},
    }


async def test_tavily_defaults_reach_pool_but_never_factory_kwargs(tmp_path: Path) -> None:
    raw = _config()
    domains = ["search.test"]
    raw["web_providers"] = {
        "tavily": {
            "enable_search": True,
            "enable_fetch": True,
            "credential_strategy": "fill_first",
            "credentials": [
                {"api_url": "https://a.test", "api_key_env": "A"},
                {"api_url": "https://b.test", "api_key_env": "B"},
            ],
            "extra_body": {
                "search": {"include_domains": domains},
                "fetch": {"extract_depth": "advanced"},
            },
        }
    }
    resolved = resolve_config(raw, build_default_registry(), {"A": "one", "B": "two", "LLM": "llm"})
    provider = resolved.web.providers[0]
    assert provider.options == {}
    assert [member.options for member in provider.credentials] == [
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
        search = runtime.web_search_providers[0]
        fetch = runtime.web_fetch_providers[0]
        assert isinstance(search, PooledWebProvider)
        assert search is fetch
        provider.extra_body["search"]["include_domains"] = ["resolved-mutated.test"]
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


async def test_preflight_checks_all_query_endpoints_before_reservation(tmp_path: Path) -> None:
    raw = _config()
    raw["web_providers"] = {
        "tinyfish": {
            "enable_search": True,
            "enable_fetch": True,
            "credentials": [
                {
                    "api_key_env": key,
                    "search_api_url": f"https://{key}.test/search?{query}",
                    "fetch_api_url": f"https://{key}.test/fetch?region=west",
                }
                for key, query in (("a", "zone=a"), ("b", "ten%61nt=bound&flag&tag=a%2Bb&tag=b"))
            ],
            "extra_body": {"fetch": {"tenant": {"nested": True}}},
        }
    }
    raw["academic_providers"] = {
        "semantic_scholar": {
            "enabled": True,
            "credentials": [{"api_url": "https://academic.test/root?group+name=alpha"}],
        }
    }
    resolved = resolve_config(
        raw,
        build_default_registry(),
        {"a": "a", "b": "b", "LLM": "llm"},
        academic_registry=build_default_academic_registry(),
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
        web = runtime.web_search_providers
        papers = runtime.academic_search_providers
        assert [paper.name for paper in papers] == ["semantic_scholar"]
        with pytest.raises(OptionError):
            provider_options.prepare_selected_options(web, "search", {"tinyfish": {"tenant": "x"}})
        with pytest.raises(OptionError):
            provider_options.prepare_selected_options(web, "search", {"tinyfish": {"flag": ""}})
        with pytest.raises(OptionError):
            provider_options.prepare_selected_options(
                papers, "search", {"semantic_scholar": {"group name": "override"}}
            )
        with pytest.raises(OptionError):
            provider_options.prepare_selected_options(
                web, "search", {"tinyfish": {"filter": "雪" * 7300}}
            )
        assert requests == []
        opts: provider_options.OptionsMap = {"tinyfish": {"region": "雪 +%&"}}
        prepared = provider_options.prepare_selected_options(web, "search", opts)
        assert await web[0].search("graph") == []
        assert await web[0].search("graph", effective_options=prepared["tinyfish"]) == []
        assert await papers[0].search("graph") == []
        first, second, paper = requests
        assert first.url.query == b"zone=a&query=graph"
        assert second.url.query == (
            b"ten%61nt=bound&flag&tag=a%2Bb&tag=b&query=graph&region=%E9%9B%AA+%2B%25%26"
        )
        assert paper.url.path == "/root/paper/search"
        assert paper.url.params.multi_items()[:2] == [("group name", "alpha"), ("query", "graph")]
    finally:
        await runtime.aclose()


async def test_unbound_omission_keeps_legacy_calls_but_rejects_even_empty_targets() -> None:
    class Legacy:
        name = "legacy"

        async def search(self, query: str) -> list[KeywordSearchHit]:
            return [KeywordSearchHit(query)]

    raw = Legacy()
    # Exercise an external adapter predating the keyword-only contract.
    member = CredentialMember(cast(WebAdapter, raw))
    pool = CredentialPool[WebAdapter]("web", raw.name, [member])
    facade = PooledWebProvider(pool)
    for target in (raw, facade):
        assert provider_options.prepare_selected_options([target], "search", {}) == {}
        with pytest.raises(OptionError):
            provider_options.prepare_selected_options([target], "search", {"legacy": {}})
    assert await facade.search("query") == [KeywordSearchHit("query")]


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
    pool = CredentialPool[WebAdapter](
        "web", "custom", [CredentialMember(first), CredentialMember(second)]
    )
    provider = PooledWebProvider(
        pool,
        policies={"fetch": OperationPolicy(defaults={"limit": 3})},
        extra_body={"fetch": {"format": "plain"}},
    )
    fields = ["one"]
    prepared = provider_options.prepare_selected_options(
        [provider], "fetch", {"custom": {"nested": fields}}
    )
    fields.append("changed")
    reservation = await provider.try_reserve_fetch()
    assert reservation is not None
    try:
        await provider.fetch_reserved(
            normalize_url("https://target.test/"),
            reservation,
            SelectionBudget(1),
            effective_options=prepared["custom"],
        )
    finally:
        await reservation.release()
    expected = PreparedOptions({"limit": 3, "format": "plain", "nested": ["one"]}, True)
    assert first.options_calls == second.options_calls == [expected]
    assert prepared["custom"] == expected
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

    def make_papers(*, executor: object) -> FakeAcademicSearchProvider:
        return papers

    web = ProviderRegistry()
    web.register(
        WebProviderRegistration(
            "custom",
            ProviderCapabilities(True, False),
            make_web,
            frozenset(),
            requires_api_key=False,
            supports_optional_api_key=True,
            operation_policies={"search": OperationPolicy(validate_transport=validate)},
            transport_kind=lambda settings, authenticated: "paid" if authenticated else "guest",
        )
    )
    academic = AcademicProviderRegistry()
    academic.register(
        AcademicProviderRegistration(
            "custom",
            make_papers,
            operation_policies={"search": OperationPolicy(defaults={"limit": 5})},
        )
    )
    raw = _config()
    raw["web_providers"] = {
        "custom": {
            "enable_search": True,
            "credentials": [{"api_key_env": "KEY"}, {}],
            "extra_body": {"search": {"limit": 4}},
        }
    }
    raw["academic_providers"] = {
        "custom": {
            "enabled": True,
            "credentials": [{}],
            "extra_body": {"search": {"format": "text"}},
        }
    }
    config = resolve_config(raw, web, {"KEY": "one", "LLM": "two"}, academic_registry=academic)
    runtime = await Runtime.build(
        config,
        RuntimePaths.from_home(tmp_path),
        registry=web,
        academic_registry=academic,
        http_client_factory=lambda **_: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(500))
        ),
    )
    try:
        seen.clear()
        with pytest.raises(OptionError):
            provider_options.prepare_selected_options(
                runtime.web_search_providers, "search", {"custom": {"premium": True}}
            )
        assert seen == ["paid", "guest"]
        assert not any(member.calls for member in members)
        await runtime.web_search_providers[0].search("query")
        await runtime.academic_search_providers[0].search("query")
        assert members[0].options_calls == [PreparedOptions({"limit": 4}, True)]
        assert members[1].calls == []
        assert papers.options_calls == [PreparedOptions({"limit": 5, "format": "text"}, True)]
    finally:
        await runtime.aclose()
