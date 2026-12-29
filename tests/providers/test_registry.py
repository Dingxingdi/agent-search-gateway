import json
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path

import pytest

from agent_search_gateway.config.declarations import parse_declarations
from agent_search_gateway.contracts.execution import AgentInvocation
from agent_search_gateway.contracts.inputs import prefer_question, prefer_terms
from agent_search_gateway.contracts.instances import NativeInterface, ProviderDefinition
from agent_search_gateway.contracts.results import KeywordSearchHit, URLFetchCandidate
from agent_search_gateway.errors import ConfigFailure
from agent_search_gateway.providers.native.alphaxiv.get_paper_content import AlphaXivFetchAdapter
from agent_search_gateway.providers.native.anysearch.search import AnySearchAdapter
from agent_search_gateway.providers.native.apify.web_fetch import ApifyWebFetch
from agent_search_gateway.providers.native.apify.web_search import ApifyWebSearch
from agent_search_gateway.providers.native.baiduqianfan.agentic_search import AgenticSearch
from agent_search_gateway.providers.native.baiduqianfan.web_search import WebSearch
from agent_search_gateway.providers.native.brave.web_search import BraveWebSearch
from agent_search_gateway.providers.native.brightdata.request import (
    BrightDataFetch,
    BrightDataSearch,
)
from agent_search_gateway.providers.native.context_dev.search import ContextDevWebSearch
from agent_search_gateway.providers.native.context_dev.web_scrape import ContextDevWebScrape
from agent_search_gateway.providers.native.decodo.scrape import DecodoScrape
from agent_search_gateway.providers.native.decodo.search import DecodoSearch
from agent_search_gateway.providers.native.deepseek.fetch import DeepSeekFetch
from agent_search_gateway.providers.native.deepseek.search import DeepSeekSearch
from agent_search_gateway.providers.native.doubao.fetch import DoubaoFetch
from agent_search_gateway.providers.native.doubao.web_search import DoubaoWebSearch
from agent_search_gateway.providers.native.epochal.fetch import EpochalFetch
from agent_search_gateway.providers.native.epochal.search import EpochalSearch
from agent_search_gateway.providers.native.exa.contents import ExaContents
from agent_search_gateway.providers.native.exa.search import ExaSearch
from agent_search_gateway.providers.native.firecrawl.scrape import FirecrawlScrape
from agent_search_gateway.providers.native.firecrawl.search import FirecrawlSearch
from agent_search_gateway.providers.native.jina.reader import JinaReaderAdapter
from agent_search_gateway.providers.native.keenable.fetch import KeenableFetch
from agent_search_gateway.providers.native.keenable.search import KeenableSearch
from agent_search_gateway.providers.native.langsearch.web_search import LangSearchAdapter
from agent_search_gateway.providers.native.linkup.fetch import LinkupFetch
from agent_search_gateway.providers.native.linkup.search import LinkupSearch
from agent_search_gateway.providers.native.nimble.extract import NimbleExtract
from agent_search_gateway.providers.native.nimble.search import NimbleSearch
from agent_search_gateway.providers.native.open_websearch.fetch_web import OpenWebFetch
from agent_search_gateway.providers.native.open_websearch.search import OpenWebSearch
from agent_search_gateway.providers.native.parallel.extract import ParallelExtract
from agent_search_gateway.providers.native.parallel.search import ParallelSearch
from agent_search_gateway.providers.native.registry import builtin_definitions, definition_map
from agent_search_gateway.providers.native.scrape_do.google_search import ScrapeDoGoogleSearch
from agent_search_gateway.providers.native.scrape_do.scrape import ScrapeDoScrape
from agent_search_gateway.providers.native.scrapegraphai.scrape import ScrapeGraphAIScrape
from agent_search_gateway.providers.native.scrapegraphai.search import ScrapeGraphAISearch
from agent_search_gateway.providers.native.scraperapi.google_search import ScraperAPIGoogleSearch
from agent_search_gateway.providers.native.scraperapi.scrape import ScraperAPIScrape
from agent_search_gateway.providers.native.scrapingant.markdown import ScrapingAntAdapter
from agent_search_gateway.providers.native.scrapingdog.google import ScrapingDogGoogle
from agent_search_gateway.providers.native.scrapingdog.scrape import ScrapingDogScrape
from agent_search_gateway.providers.native.serpapi.search import SerpApiAdapter
from agent_search_gateway.providers.native.tavily.extract import TavilyExtract
from agent_search_gateway.providers.native.tavily.search import TavilySearch
from agent_search_gateway.providers.native.tinyfish.fetch import TinyFishFetch
from agent_search_gateway.providers.native.tinyfish.search import TinyFishSearch
from agent_search_gateway.providers.native.valyu.contents import ValyuContents
from agent_search_gateway.providers.native.valyu.search import ValyuSearch
from agent_search_gateway.providers.native.youcom.contents import YouComContents
from agent_search_gateway.providers.native.youcom.search import YouComSearch
from agent_search_gateway.providers.native.yuanbao.search_pro import YuanbaoAdapter
from agent_search_gateway.providers.native.zenrows.fetch import ZenRowsFetch, ZenRowsSearch
from agent_search_gateway.providers.native.zhihu.global_search import GlobalSearch
from agent_search_gateway.providers.native.zhihu.zhihu_search import ZhihuSearch
from agent_search_gateway.runtime.bindings import RuntimeBindings
from tests.support.endpoint_cases import API_URLS, BINDING_KEYS, FETCH_API_URLS, CaseKey
from tests.support.fakes import FakeKeywordSearchProvider, FakeURLFetchProvider
from tests.support.provider_option_cases import CASES, OperationCase

_WEB_FACTORIES: dict[str, list[tuple[str, NativeInterface, type[object]]]] = {
    "tavily": [("search", "web", TavilySearch), ("extract", "fetch", TavilyExtract)],
    "zhihu": [("zhihu_search", "web", ZhihuSearch), ("global_search", "web", GlobalSearch)],
    "baiduqianfan": [("web_search", "web", WebSearch), ("agentic_search", "web", AgenticSearch)],
    "alphaxiv": [("get_paper_content", "fetch", AlphaXivFetchAdapter)],
    "valyu": [("search", "web", ValyuSearch), ("contents", "fetch", ValyuContents)],
    "brightdata": [("request", "web", BrightDataSearch), ("request", "fetch", BrightDataFetch)],
    "zenrows": [("fetch", "web", ZenRowsSearch), ("fetch", "fetch", ZenRowsFetch)],
    "linkup": [("search", "web", LinkupSearch), ("fetch", "fetch", LinkupFetch)],
    "parallel": [("search", "web", ParallelSearch), ("extract", "fetch", ParallelExtract)],
    "tinyfish": [("search", "web", TinyFishSearch), ("fetch", "fetch", TinyFishFetch)],
    "youcom": [("search", "web", YouComSearch), ("contents", "fetch", YouComContents)],
    "deepseek": [("search", "web", DeepSeekSearch), ("fetch", "fetch", DeepSeekFetch)],
    "apify": [("web_search", "web", ApifyWebSearch), ("web_fetch", "fetch", ApifyWebFetch)],
    "firecrawl": [("search", "web", FirecrawlSearch), ("scrape", "fetch", FirecrawlScrape)],
    "exa": [("search", "web", ExaSearch), ("contents", "fetch", ExaContents)],
    "anysearch": [("search", "web", AnySearchAdapter)],
    "brave": [("web_search", "web", BraveWebSearch)],
    "epochal": [("search", "web", EpochalSearch), ("fetch", "fetch", EpochalFetch)],
    "decodo": [("search", "web", DecodoSearch), ("scrape", "fetch", DecodoScrape)],
    "scrape_do": [
        ("google_search", "web", ScrapeDoGoogleSearch),
        ("scrape", "fetch", ScrapeDoScrape),
    ],
    "scraperapi": [
        ("google_search", "web", ScraperAPIGoogleSearch),
        ("scrape", "fetch", ScraperAPIScrape),
    ],
    "scrapingant": [("markdown", "fetch", ScrapingAntAdapter)],
    "scrapingdog": [("google", "web", ScrapingDogGoogle), ("scrape", "fetch", ScrapingDogScrape)],
    "scrapegraphai": [
        ("search", "web", ScrapeGraphAISearch),
        ("scrape", "fetch", ScrapeGraphAIScrape),
    ],
    "serpapi": [("search", "web", SerpApiAdapter)],
    "jina": [("reader", "fetch", JinaReaderAdapter)],
    "context_dev": [
        ("search", "web", ContextDevWebSearch),
        ("web_scrape", "fetch", ContextDevWebScrape),
    ],
    "doubao": [("web_search", "web", DoubaoWebSearch), ("fetch", "fetch", DoubaoFetch)],
    "keenable": [("search", "web", KeenableSearch), ("fetch", "fetch", KeenableFetch)],
    "langsearch": [("web_search", "web", LangSearchAdapter)],
    "nimble": [("search", "web", NimbleSearch), ("extract", "fetch", NimbleExtract)],
    "open_websearch": [("search", "web", OpenWebSearch), ("fetch_web", "fetch", OpenWebFetch)],
    "yuanbao": [("search_pro", "web", YuanbaoAdapter)],
}


def test_registry_exposes_exact_capabilities_and_contract_types() -> None:
    tavily = builtin_definitions()["tavily"]
    search_only = ProviderDefinition("search", {"search": tavily.endpoints["search"]})
    fetch_only = ProviderDefinition(
        "fetch",
        {"extract": tavily.endpoints["extract"]},
        allowed_config_keys=frozenset(),
        required_config_keys=frozenset(),
    )
    dual = ProviderDefinition("dual", tavily.endpoints)
    registry = definition_map(search_only, fetch_only, dual)
    assert list(registry) == ["search", "fetch", "dual"]
    assert search_only.authentication == "required"
    assert [p.name for p in registry.values() if "search" in p.endpoints] == ["search", "dual"]
    assert [p.name for p in registry.values() if "extract" in p.endpoints] == ["fetch", "dual"]
    assert {k: v.default_interface for k, v in dual.endpoints.items()} == {
        "search": "web",
        "extract": "fetch",
    }

    hit = KeywordSearchHit("https://example.com", "title", "snippet", "raw", "clean")
    candidate = URLFetchCandidate("raw", "clean")
    assert hit.url == "https://example.com"
    assert candidate.raw_content == "raw"

    search_fake = FakeKeywordSearchProvider("fake-search", [hit])
    fetch_fake = FakeURLFetchProvider("fake-fetch", candidate)
    assert search_fake.calls == []
    assert fetch_fake.calls == []

    assert "URLStore" not in str(search_fake.search.__annotations__)
    assert "URLStore" not in str(fetch_fake.fetch.__annotations__)


def test_default_registry_preserves_existing_provider_contracts() -> None:
    catalog = builtin_definitions()
    actual = {
        name: [
            (endpoint, interface, binding.factory)
            for endpoint, definition in provider.endpoints.items()
            for interface, binding in definition.bindings.items()
            if interface in {"web", "fetch"}
        ]
        for name, provider in catalog.items()
    }
    web = {name: rows for name, rows in actual.items() if rows}
    assert len(web) == 33
    assert list(web) == list(_WEB_FACTORIES)
    assert web == _WEB_FACTORIES


@pytest.mark.parametrize("name", _WEB_FACTORIES)
def test_web_endpoint_credentials_and_policies(name: str) -> None:
    definition = builtin_definitions()[name]
    expected = {"api_url"}
    if name in {"tinyfish", "apify"}:
        expected = {"search_api_url", "fetch_api_url"}
    elif name == "brightdata":
        expected.update({"search_zone", "fetch_zone"})
    assert definition.name == name
    assert definition.allowed_config_keys == definition.credential_option_keys == expected
    authentication = {"jina": "none", "open_websearch": "none", "youcom": "optional"}
    assert definition.authentication == authentication.get(name, "required")
    if name in {"zenrows", "decodo", "deepseek"}:
        assert definition.validate_config is None
    for endpoint, interface, _factory in _WEB_FACTORIES[name]:
        binding = definition.endpoints[endpoint].bindings[interface]
        assert binding.policy is not None
        if name == "alphaxiv":
            assert binding.policy == AlphaXivFetchAdapter.fetch_policy
            assert binding.supports_url is AlphaXivFetchAdapter.supports_url
        if name == "epochal":
            assert binding.supports_url is None
            if interface == "web":
                assert binding.bind_search is prefer_question
                assert binding.policy == EpochalSearch.search_policy
            else:
                assert binding.policy == EpochalFetch.fetch_policy


def test_catalog_keeps_both_valyu_search_registrations() -> None:
    catalog = builtin_definitions()
    assert list(catalog).count("valyu") == 1
    endpoints = catalog["valyu"].endpoints
    assert {key: set(target.bindings) for key, target in endpoints.items()} == {
        "search": {"web", "academic"},
        "contents": {"fetch"},
    }
    web = endpoints["search"].bindings["web"]
    academic = endpoints["search"].bindings["academic"]
    assert web.factory is ValyuSearch
    assert web.factory is not academic.factory
    assert web.bind_search is academic.bind_search is prefer_terms
    assert web.policy is not academic.policy


def test_explicit_valyu_rows_select_both_search_bindings() -> None:
    from agent_search_gateway.config.declarations import ProviderDeclaration, parse_declarations

    catalog = builtin_definitions()
    rows = [
        {"name": "papers", "interface": "academic", "endpoint": "search"},
        {"name": "links", "interface": "web", "endpoint": "search"},
    ]
    (provider,) = parse_declarations({"providers": {"valyu": {"instances": rows}}}, catalog)
    assert isinstance(provider, ProviderDeclaration)
    papers, links = provider.instances
    bindings = catalog["valyu"].endpoints["search"].bindings
    assert papers.binding is bindings["academic"]
    assert papers.policy is bindings["academic"].policy
    assert links.binding is bindings["web"]
    assert links.policy is bindings["web"].policy


def test_builtin_agent_exposes_all_public_interfaces_only() -> None:
    entries = [
        {"name": interface, "interface": interface} for interface in ("web", "academic", "fetch")
    ]
    [agent] = parse_declarations(
        {"providers": {"antigravity": {"credentials": [{}], "instances": entries}}},
        builtin_definitions(),
    )
    assert [(item.interface, item.binding) for item in agent.instances] == [
        ("web", AgentInvocation),
        ("academic", AgentInvocation),
        ("fetch", AgentInvocation),
    ]
    with pytest.raises(ConfigFailure, match="interface"):
        parse_declarations(
            {
                "providers": {
                    "antigravity": {"instances": [{"name": "test", "interface": "processing"}]}
                }
            },
            builtin_definitions(),
        )


@pytest.mark.parametrize(
    ("name", "provider_type", "error"),
    [
        ("", "llm", "provider name"),
        ("  ", "llm", "provider name"),
        ("llm:custom", "llm", "provider name"),
        ("valyu", "llm", "reserved"),
        ("arxiv", "llm", "reserved"),
        ("unpaywall", "llm", "reserved"),
        ("antigravity", "llm", "reserved"),
        ("custom", None, r'providers\[0\] must be a known provider or type "llm"'),
        ("custom", "LLM", r'providers\[0\] must be a known provider or type "llm"'),
        ("custom", True, r'providers\[0\] must be a known provider or type "llm"'),
        ("Valyu", "llm", None),
        ("Antigravity", "llm", None),
    ],
)
def test_catalog_validates_custom_llm_declarations(
    name: str, provider_type: object, error: str | None
) -> None:
    table = {
        "type": provider_type,
        "instances": [
            {
                "name": "web",
                "protocol": "openai",
                "endpoint": "chat_completions",
                "enabled": False,
                "interface": "web",
            }
        ],
    }
    raw = {"providers": {name: table}}
    if error is None:
        [custom] = parse_declarations(raw, builtin_definitions())
        assert custom.name == name and custom.kind == "llm"
    else:
        with pytest.raises(ConfigFailure, match=error):
            parse_declarations(raw, builtin_definitions())


def test_catalog_is_a_read_only_snapshot_of_injected_definitions() -> None:
    catalog = builtin_definitions()
    bindings = dict(catalog["valyu"].endpoints)
    shared = ProviderDefinition("shared", bindings)
    resolver = ProviderDefinition("resolver", catalog["unpaywall"].endpoints)
    injected = definition_map(shared, resolver)
    bindings.clear()
    assert list(injected) == ["shared", "resolver"]
    assert list(injected["shared"].endpoints["search"].bindings) == ["web", "academic"]
    assert injected["shared"].endpoints["search"] is catalog["valyu"].endpoints["search"]
    assert injected["resolver"].endpoints["doi"] is catalog["unpaywall"].endpoints["doi"]
    with pytest.raises(TypeError):
        injected["replacement"] = shared  # type: ignore[index]
    with pytest.raises(TypeError):
        shared.endpoints["search"] = resolver.endpoints["doi"]  # type: ignore[index]


async def test_tavily_exposes_only_search_and_extract() -> None:
    from agent_search_gateway.contracts.execution import KeywordSearchProvider, URLFetchProvider
    from agent_search_gateway.contracts.inputs import SearchInputs, prefer_question
    from agent_search_gateway.contracts.options import prepare_options
    from agent_search_gateway.observability import SecretValue
    from agent_search_gateway.providers.native.registry import builtin_definitions
    from agent_search_gateway.url_normalization import normalize_url
    from tests.support.endpoint_cases import ENDPOINT_CASES
    from tests.support.http import RecordingJsonExecutor

    provider = builtin_definitions()["tavily"]
    assert provider.name == "tavily"
    assert provider.authentication == "required"
    assert provider.contact == "none"
    assert provider.allowed_config_keys == provider.credential_option_keys == {"api_url"}
    assert provider.required_config_keys == {"api_url"}
    assert {
        name: (endpoint.default_interface, tuple(endpoint.bindings))
        for name, endpoint in provider.endpoints.items()
    } == {
        case.endpoint: (case.default_interface, case.interfaces)
        for case in ENDPOINT_CASES
        if case.provider == "tavily"
    }
    with pytest.raises(KeyError):
        provider.endpoints["research"]

    search = provider.endpoints["search"].bindings["web"]
    extract = provider.endpoints["extract"].bindings["fetch"]
    assert search.result_type is KeywordSearchHit
    assert extract.result_type is URLFetchCandidate
    assert search.bind_search is prefer_question
    assert extract.bind_search is None and extract.supports_url is None
    assert search.policy is not None and extract.policy is not None

    target = normalize_url("https://example.test/article")
    executor = RecordingJsonExecutor(
        [
            {"results": [{"url": target}]},
            {"results": [{"url": "https://EXAMPLE.test/article", "raw_content": " body "}]},
        ]
    )
    settings = dict(
        name=provider.name,
        api_url="https://tavily.example.test/",
        secret=SecretValue("synthetic"),
        http_executor=executor,
    )
    web = search.factory(**settings)
    fetch = extract.factory(**settings)
    assert isinstance(web, KeywordSearchProvider) and not isinstance(web, URLFetchProvider)
    assert isinstance(fetch, URLFetchProvider) and not isinstance(fetch, KeywordSearchProvider)
    bound = search.bind_search(
        SearchInputs("keywords", "question"),
        prepare_options(search.policy, {"search_depth": "advanced"}, {"max_results": 5}),
        search.policy,
    )
    assert bound is not None
    assert await web.search(bound.query, effective_options=bound.options) == [
        KeywordSearchHit(target)
    ]
    assert len(executor.requests) == 1
    options = prepare_options(extract.policy, {}, {"format": "text"})
    assert await fetch.fetch(target, effective_options=options) == URLFetchCandidate(" body ")
    first, second = executor.requests
    assert first.method == second.method == "POST"
    assert first.headers == second.headers == {"Authorization": "Bearer synthetic"}
    assert first.url == "https://tavily.example.test/search"
    assert first.json_body == {"query": "question", "search_depth": "advanced", "max_results": 5}
    assert second.url == "https://tavily.example.test/extract"
    assert second.json_body == {"urls": [target], "format": "text"}
    assert first.private_options and second.private_options


def test_native_definitions_are_read_only_and_open_to_injection() -> None:
    from dataclasses import replace

    from agent_search_gateway.contracts.instances import EndpointDefinition, ProviderDefinition
    from agent_search_gateway.providers.native.registry import builtin_definitions, definition_map

    builtins = builtin_definitions()
    tavily = builtins["tavily"]
    bindings = dict(tavily.endpoints["search"].bindings)
    endpoints = {"lookup": EndpointDefinition("web", bindings)}
    provider = ProviderDefinition("unfamiliar", endpoints)
    catalog = definition_map(provider, tavily)
    endpoints.clear()
    bindings.clear()

    assert list(catalog) == ["unfamiliar", "tavily"]
    assert "unfamiliar" not in builtin_definitions()
    lookup = catalog["unfamiliar"].endpoints["lookup"]
    assert tuple(lookup.bindings) == ("web",)
    with pytest.raises(TypeError):
        builtins["other"] = provider  # type: ignore[index]
    with pytest.raises(TypeError):
        provider.endpoints["extra"] = lookup  # type: ignore[index]
    with pytest.raises(TypeError):
        lookup.bindings["web"] = lookup.bindings["web"]  # type: ignore[index]
    with pytest.raises(ValueError, match="duplicate provider"):
        definition_map(provider, replace(provider))
    with pytest.raises(ValueError, match="reserved"):
        definition_map(replace(provider, name="antigravity"))


def test_native_endpoints_reject_empty_duplicate_and_inconsistent_bindings() -> None:
    from dataclasses import replace

    from agent_search_gateway.contracts.instances import (
        EndpointDefinition,
        ProviderDefinition,
        endpoint_map,
    )
    from agent_search_gateway.providers.native.registry import builtin_definitions

    endpoints = builtin_definitions()["tavily"].endpoints
    web = endpoints["search"].bindings["web"]
    with pytest.raises(ValueError, match="no endpoints"):
        ProviderDefinition("empty", {})
    with pytest.raises(ValueError, match="duplicate endpoint"):
        endpoint_map(("lookup", endpoints["search"]), ("lookup", endpoints["extract"]))
    with pytest.raises(ValueError, match="no bindings"):
        EndpointDefinition("web", {})
    with pytest.raises(ValueError, match="default interface"):
        EndpointDefinition("fetch", {"web": web})
    with pytest.raises(ValueError, match="result type"):
        EndpointDefinition("fetch", {"fetch": web})
    with pytest.raises(ValueError, match="search binder"):
        EndpointDefinition("web", {"web": replace(web, bind_search=None)})
    with pytest.raises(ValueError, match="URL predicate"):
        EndpointDefinition("web", {"web": replace(web, supports_url=lambda url: True)})


@pytest.mark.parametrize(
    ("endpoint", "interface", "keys"),
    [
        ("search", "web", ("query", "queries")),
        ("extract", "fetch", ("url", "urls")),
    ],
)
def test_tavily_both_option_layers_protect_input_and_callbacks(
    endpoint: str, interface: NativeInterface, keys: tuple[str, ...]
) -> None:
    from agent_search_gateway.contracts.options import OptionError, prepare_options
    from agent_search_gateway.providers.native.registry import builtin_definitions

    target = builtin_definitions()["tavily"].endpoints[endpoint]
    policy = target.bindings[interface].policy
    assert policy is not None
    for key in (*keys, "callback", "actions", "webhook"):
        with pytest.raises(OptionError, match="Protected"):
            prepare_options(policy, {key: []}, {})
        with pytest.raises(OptionError, match="Protected"):
            prepare_options(policy, {}, {key: []})


def test_native_binding_does_not_retain_mutable_policy_metadata() -> None:
    from dataclasses import replace

    from agent_search_gateway.contracts.options import OperationPolicy
    from agent_search_gateway.providers.native.registry import builtin_definitions

    search = builtin_definitions()["tavily"].endpoints["search"].bindings["web"]
    keys = {"old": "new"}
    binding = replace(search, policy=OperationPolicy(removed_config_keys=keys))
    keys.clear()
    assert binding.policy is not None
    with pytest.raises(TypeError):
        binding.policy.removed_config_keys["extra"] = "key"  # type: ignore[index]
    assert binding.policy.removed_config_keys == {"old": "new"}


async def test_valyu_search_uses_two_bindings_in_one_endpoint() -> None:
    from agent_search_gateway.contracts.execution import (
        AcademicSearchProvider,
        KeywordSearchProvider,
    )
    from agent_search_gateway.contracts.inputs import SearchInputs, prefer_terms
    from agent_search_gateway.contracts.options import OptionError, prepare_options
    from agent_search_gateway.contracts.results import PaperSearchHit
    from agent_search_gateway.errors import ProtocolFailure
    from agent_search_gateway.observability import SecretValue
    from agent_search_gateway.providers.native.registry import builtin_definitions
    from tests.support.http import RecordingJsonExecutor

    catalog = builtin_definitions()
    assert "valyu" in catalog
    endpoint = catalog["valyu"].endpoints["search"]
    assert endpoint.default_interface == "web"
    general = endpoint.bindings[endpoint.default_interface]
    papers = endpoint.bindings["academic"]
    assert general.result_type is KeywordSearchHit
    assert papers.result_type is PaperSearchHit
    for binding in (general, papers):
        assert binding.bind_search is prefer_terms
        assert binding.policy is not None
        for key in (
            "query",
            "queries",
            "search_type",
            "sources",
            "included_sources",
            "excluded_sources",
        ):
            with pytest.raises(OptionError, match="Protected"):
                prepare_options(binding.policy, {key: []}, {})
            with pytest.raises(OptionError, match="Protected"):
                prepare_options(binding.policy, {}, {key: []})

    url = "https://example.test/paper"
    paper = {"source_type": "paper", "id": "42", "title": "Study", "url": url}
    executor = RecordingJsonExecutor(
        [
            {"success": True, "results": [{"url": url}]},
            {"success": True, "results": [paper, {"url": url}]},
            {"success": True, "results": {}},
        ]
    )
    secret = SecretValue("synthetic")
    api_url = "https://valyu.example.test"
    web = general.factory(name="valyu", api_url=api_url, secret=secret, http_executor=executor)
    academic = papers.factory(executor, api_url=api_url, api_key=secret)
    assert isinstance(web, KeywordSearchProvider)
    assert isinstance(academic, AcademicSearchProvider)
    assert general.bind_search is not None and papers.bind_search is not None
    terms = general.bind_search(SearchInputs("K", "Q"), None, general.policy)
    question = papers.bind_search(SearchInputs(None, "Q"), None, papers.policy)
    assert terms and question
    assert await web.search(terms.query) == [KeywordSearchHit(url)]
    assert await academic.search(question.query) == [
        PaperSearchHit("valyu", "42", "Study", url=url)
    ]
    with pytest.raises(ProtocolFailure):
        await academic.search("bad envelope")
    first, second, failed = executor.requests
    assert first.url == second.url == api_url + "/v1/search"
    assert first.headers == second.headers == {"X-API-Key": "synthetic"}
    assert first.stage == "search" and second.stage == failed.stage == "paper_search"
    assert first.json_body == {"query": "K", "search_type": "web"}
    assert second.json_body == {
        "query": "Q",
        "search_type": "proprietary",
        "included_sources": ["academic"],
    }


@pytest.mark.parametrize("name", ["valyu", "brightdata", "zenrows"])
def test_shared_native_endpoint_inventory(name: str) -> None:
    from agent_search_gateway.contracts.inputs import prefer_question, prefer_terms
    from agent_search_gateway.providers.native.registry import builtin_definitions
    from tests.support.endpoint_cases import ENDPOINT_CASES

    catalog = builtin_definitions()
    assert name in catalog
    provider = catalog[name]
    assert provider.authentication == "required" and provider.contact == "none"
    keys = {"api_url"}
    if name == "brightdata":
        keys.update({"search_zone", "fetch_zone"})
    assert provider.allowed_config_keys == provider.required_config_keys == keys
    assert provider.credential_option_keys == keys
    assert {
        operation: (endpoint.default_interface, tuple(endpoint.bindings))
        for operation, endpoint in provider.endpoints.items()
    } == {
        case.endpoint: (case.default_interface, case.interfaces)
        for case in ENDPOINT_CASES
        if case.provider == name
    }
    for endpoint in provider.endpoints.values():
        for interface, binding in endpoint.bindings.items():
            assert binding.supports_url is None and binding.policy is not None
            if interface == "fetch":
                assert binding.result_type is URLFetchCandidate and binding.bind_search is None
            else:
                assert binding.bind_search is (prefer_terms if name == "valyu" else prefer_question)


async def test_valyu_contents_only_accepts_synchronous_fetch() -> None:
    from agent_search_gateway.contracts.execution import KeywordSearchProvider, URLFetchProvider
    from agent_search_gateway.contracts.options import OptionError, prepare_options
    from agent_search_gateway.observability import SecretValue
    from agent_search_gateway.providers.native.registry import builtin_definitions
    from agent_search_gateway.url_normalization import normalize_url
    from tests.support.http import RecordingJsonExecutor

    provider = builtin_definitions()["valyu"]
    assert "contents" in provider.endpoints
    binding = provider.endpoints["contents"].bindings["fetch"]
    assert binding.policy is not None
    for key in ("urls", "url", "async", "summary", "screenshot"):
        with pytest.raises(OptionError, match="Protected"):
            prepare_options(binding.policy, {}, {key: True})
    url = normalize_url("https://example.test/paper")
    item = {"status": "success", "url": url, "content": "text"}
    executor = RecordingJsonExecutor([{"success": True, "results": [item]}])
    member = binding.factory(
        name="valyu",
        secret=SecretValue("synthetic"),
        api_url="https://valyu.test",
        http_executor=executor,
    )
    assert isinstance(member, URLFetchProvider) and not isinstance(member, KeywordSearchProvider)
    assert await member.fetch(url) == URLFetchCandidate("text", "text")
    (request,) = executor.requests
    assert request.url == "https://valyu.test/v1/contents"
    assert request.json_body == {
        "urls": [url],
        "summary": False,
        "screenshot": False,
        "async": False,
    }


@pytest.mark.parametrize(
    ("name", "empty", "protected"),
    [
        ("firecrawl", {"success": True, "data": {"web": []}}, "scrapeOptions"),
        ("exa", {"results": []}, "additionalQueries"),
        ("anysearch", {"code": 0, "data": {"results": []}}, "format"),
        ("brave", {"web": {"results": []}}, "q"),
        ("epochal", {"results": []}, "include_text"),
        ("decodo", {"status": "done", "organic": []}, "markdown"),
    ],
)
async def test_web_endpoint_bindings(name: str, empty: object, protected: str) -> None:
    from agent_search_gateway.contracts.execution import KeywordSearchProvider, URLFetchProvider
    from agent_search_gateway.contracts.inputs import SearchInputs, prefer_question
    from agent_search_gateway.contracts.options import OptionError, prepare_options
    from agent_search_gateway.errors import ExecutionFailure
    from agent_search_gateway.observability import SecretValue
    from agent_search_gateway.providers.http import validate_https_config
    from agent_search_gateway.providers.native.registry import builtin_definitions
    from tests.support.endpoint_cases import ENDPOINT_CASES
    from tests.support.http import RecordingJsonExecutor

    catalog = builtin_definitions()
    assert name in catalog
    provider = catalog[name]
    assert provider.authentication == "required" and provider.contact == "none"
    assert provider.allowed_config_keys == provider.required_config_keys == {"api_url"}
    assert provider.credential_option_keys == {"api_url"}
    assert provider.validate_config is (validate_https_config if name == "epochal" else None)
    assert {
        operation: (endpoint.default_interface, tuple(endpoint.bindings))
        for operation, endpoint in provider.endpoints.items()
    } == {
        case.endpoint: (case.default_interface, case.interfaces)
        for case in ENDPOINT_CASES
        if case.provider == name
    }

    executor = RecordingJsonExecutor([empty, []])
    for endpoint in provider.endpoints.values():
        binding = endpoint.bindings[endpoint.default_interface]
        assert binding.policy is not None and binding.supports_url is None
        member = binding.factory(
            name=name,
            api_url="https://api.test",
            secret=SecretValue("fixture"),
            http_executor=executor,
        )
        if endpoint.default_interface == "fetch":
            assert binding.result_type is URLFetchCandidate and binding.bind_search is None
            assert isinstance(member, URLFetchProvider) and not isinstance(
                member, KeywordSearchProvider
            )
            with pytest.raises(OptionError, match="Protected"):
                prepare_options(binding.policy, {}, {"url": "https://other.test/"})
            continue
        assert binding.result_type is KeywordSearchHit and binding.bind_search is prefer_question
        assert isinstance(member, KeywordSearchProvider) and not isinstance(
            member, URLFetchProvider
        )
        with pytest.raises(OptionError, match="Protected"):
            prepare_options(binding.policy, {}, {protected: True})
        options = prepare_options(binding.policy, {}, {})
        bound = binding.bind_search(SearchInputs("terms", "question"), options, binding.policy)
        assert bound is not None and bound.query == "question"
        assert await member.search(bound.query, effective_options=bound.options) == []
        with pytest.raises(ExecutionFailure):
            await member.search(bound.query, effective_options=bound.options)
    assert [request.stage for request in executor.requests] == ["search", "search"]


@pytest.mark.parametrize(
    ("name", "operation", "path", "payload", "body"),
    [
        (
            "exa",
            "contents",
            "/contents",
            {
                "statuses": [{"id": "https://page.test/a", "status": "success"}],
                "results": [{"url": "https://page.test/a", "text": "page"}],
            },
            {"urls": ["https://page.test/a"], "text": True},
        ),
        (
            "epochal",
            "fetch",
            "/v1/fetch",
            {"status": "success", "content": "page"},
            {"url": "https://page.test/a"},
        ),
        (
            "decodo",
            "scrape",
            "/v1/scrape",
            {"results": [{"task_id": "1", "status_code": 200, "content": "page"}]},
            {"url": "https://page.test/a", "markdown": True},
        ),
    ],
)
async def test_fetch_bindings_send_one_request_to_the_selected_endpoint(
    name: str, operation: str, path: str, payload: object, body: dict[str, object]
) -> None:
    import json

    import httpx

    from agent_search_gateway.contracts.execution import URLFetchProvider
    from agent_search_gateway.credentials.retry import RetryPolicy
    from agent_search_gateway.observability import SecretValue
    from agent_search_gateway.providers.http import HttpExecutor
    from agent_search_gateway.providers.native.registry import builtin_definitions
    from agent_search_gateway.url_normalization import normalize_url
    from tests.support.http import recording_response_transport

    binding = builtin_definitions()[name].endpoints[operation].bindings["fetch"]
    transport, requests = recording_response_transport(200, json.dumps(payload).encode())
    async with httpx.AsyncClient(transport=transport) as client:
        member = binding.factory(
            name=name,
            api_url="https://api.test",
            secret=SecretValue("fixture"),
            http_executor=HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name=name),
        )
        assert isinstance(member, URLFetchProvider)
        candidate = await member.fetch(normalize_url("https://page.test/a"))
    assert candidate == URLFetchCandidate("page", "page")
    [request] = requests
    assert request.method == "POST" and str(request.url) == "https://api.test" + path
    assert json.loads(request.content) == body


@pytest.mark.parametrize(
    "name",
    [
        "scrape_do",
        "scraperapi",
        "scrapingant",
        "scrapingdog",
        "scrapegraphai",
        "serpapi",
        "jina",
        "context_dev",
        "doubao",
        "keenable",
        "langsearch",
        "nimble",
        "open_websearch",
        "yuanbao",
    ],
)
async def test_web_endpoint_requests_match_fixtures(name: str) -> None:
    import httpx

    from agent_search_gateway.contracts.execution import KeywordSearchProvider, URLFetchProvider
    from agent_search_gateway.contracts.inputs import SearchInputs, prefer_question
    from agent_search_gateway.contracts.options import OptionError, prepare_options
    from agent_search_gateway.credentials.retry import RetryPolicy
    from agent_search_gateway.observability import SecretValue
    from agent_search_gateway.providers.http import HttpExecutor
    from agent_search_gateway.providers.native.registry import builtin_definitions
    from agent_search_gateway.url_normalization import normalize_url
    from tests.support.endpoint_cases import ENDPOINT_CASES
    from tests.support.http import recording_response_transport
    from tests.support.provider_option_cases import CASES
    from tests.support.search_input_cases import FIXTURES, assert_request

    catalog = builtin_definitions()
    assert name in catalog
    provider = catalog[name]
    anonymous = name in {"jina", "open_websearch"}
    optional_url = name in {"doubao", "keenable", "open_websearch", "yuanbao"}
    assert provider.authentication == ("none" if anonymous else "required")
    assert provider.contact == "none"
    assert provider.allowed_config_keys == {"api_url"}
    assert provider.required_config_keys == (set() if optional_url else {"api_url"})
    assert provider.credential_option_keys == {"api_url"}
    assert {
        operation: (endpoint.default_interface, tuple(endpoint.bindings))
        for operation, endpoint in provider.endpoints.items()
    } == {
        case.endpoint: (case.default_interface, case.interfaces)
        for case in ENDPOINT_CASES
        if case.provider == name
    }

    for operation, endpoint in provider.endpoints.items():
        binding = endpoint.bindings[endpoint.default_interface]
        assert binding.policy is not None and binding.supports_url is None
        search = endpoint.default_interface == "web"
        case = CASES[name, operation, endpoint.default_interface]
        transport, requests = recording_response_transport(
            200, case.response_bytes(FIXTURES / name)
        )
        async with httpx.AsyncClient(transport=transport) as client:
            credentials = {} if anonymous else {"secret": SecretValue("PRIVATE_AUTH")}
            member = binding.factory(
                name=name,
                api_url=case.api_url,
                http_executor=HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name=name),
                **credentials,
            )
            error = "Restricted" if name == "serpapi" else "Protected"
            with pytest.raises(OptionError, match=error):
                prepare_options(binding.policy, {}, case.protected)
            if name == "serpapi":
                with pytest.raises(OptionError, match="Protected"):
                    prepare_options(binding.policy, {"engine": "other"}, {})
            assert not requests
            options = prepare_options(binding.policy, {}, {})
            if search:
                assert binding.result_type is KeywordSearchHit
                assert binding.bind_search is prefer_question
                assert isinstance(member, KeywordSearchProvider)
                assert not isinstance(member, URLFetchProvider)
                inputs = SearchInputs("other", case.target)
                bound = binding.bind_search(inputs, options, binding.policy)
                assert bound is not None and bound.query == case.target
                assert (
                    await member.search(bound.query, effective_options=bound.options) == case.result
                )
            else:
                assert binding.result_type is URLFetchCandidate and binding.bind_search is None
                assert isinstance(member, URLFetchProvider)
                assert not isinstance(member, KeywordSearchProvider)
                target = normalize_url(case.target)
                assert await member.fetch(target, effective_options=options) == case.result
        [request] = requests
        assert_request(request, case, case.baseline)


def test_native_bindings_match_handwritten_inventory_and_wire_cases() -> None:
    _assert_binding_matrix(builtin_definitions())


def _assert_keys(label: str, rows: Iterable[CaseKey], expected: set[CaseKey]) -> None:
    counts = Counter(rows)
    duplicates = sorted(key for key, count in counts.items() if count > 1)
    assert not duplicates, f"duplicate {label}: {duplicates}"
    missing = sorted(expected - counts.keys())
    unexpected = sorted(counts.keys() - expected)
    assert not (missing or unexpected), f"{label}: {missing=}, {unexpected=}"


def _assert_binding_matrix(catalog: Mapping[str, ProviderDefinition]) -> None:
    from agent_search_gateway.contracts.results import OAResolution, PaperSearchHit
    from tests.support.endpoint_cases import ENDPOINT_CASES
    from tests.support.search_input_cases import ACADEMIC_CASES, WEB_CASES

    endpoints = Counter((case.provider, case.endpoint) for case in ENDPOINT_CASES)
    duplicates = sorted(key for key, count in endpoints.items() if count > 1)
    assert not duplicates, f"duplicate endpoint: {duplicates}"
    expected = set(BINDING_KEYS)
    _assert_keys("binding key", BINDING_KEYS, expected)
    _assert_keys(
        "endpoint binding",
        ((row.provider, row.endpoint, kind) for row in ENDPOINT_CASES for kind in row.interfaces),
        expected,
    )
    registered = (
        (name, operation, interface)
        for name, provider in catalog.items()
        for operation, endpoint in provider.endpoints.items()
        for interface in endpoint.bindings
    )
    _assert_keys("Native bindings", registered, expected)
    _assert_keys("wire case", CASES.keys(), expected)
    for kind, rows in (("web", WEB_CASES), ("academic", ACADEMIC_CASES)):
        subset = {key for key in expected if key[2] == kind}
        _assert_keys(f"{kind} input", (row.key for row in rows), subset)

    assert set(catalog) == set(API_URLS)
    assert len(catalog) == 40
    assert len(endpoints) == 65
    assert len(expected) == 68
    assert Counter(interface for _, _, interface in expected) == {
        "web": 32,
        "academic": 9,
        "fetch": 26,
        "resolve": 1,
    }
    result_types = {
        "web": KeywordSearchHit,
        "academic": PaperSearchHit,
        "fetch": URLFetchCandidate,
        "resolve": OAResolution,
    }
    for case in ENDPOINT_CASES:
        endpoint = catalog[case.provider].endpoints[case.endpoint]
        assert endpoint.default_interface == case.default_interface, (
            f"{case.provider}.{case.endpoint} default: "
            f"expected {case.default_interface}, got {endpoint.default_interface}"
        )
        for interface, binding in endpoint.bindings.items():
            key = (case.provider, case.endpoint, interface)
            result_type = result_types[interface]
            message = f"{key} expected {result_type.__name__}"
            assert binding.result_type is result_type, message
            result = CASES[key].result
            if interface in ("web", "academic"):
                assert isinstance(result, list) and result, message
                assert all(type(hit) is result_type for hit in result), message
            else:
                assert type(result) is result_type, message


def test_matrix_detects_wrong_default_with_identical_binding_keys() -> None:
    catalog = builtin_definitions()
    zenrows = catalog["zenrows"]
    wrong = replace(zenrows.endpoints["fetch"], default_interface="web")
    with pytest.raises(AssertionError, match=r"zenrows\.fetch.*default.*expected fetch.*web"):
        _assert_binding_matrix({**catalog, "zenrows": replace(zenrows, endpoints={"fetch": wrong})})


def test_matrix_detects_duplicate_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.support import endpoint_cases

    rows = endpoint_cases.ENDPOINT_CASES
    monkeypatch.setattr(endpoint_cases, "ENDPOINT_CASES", (*rows, rows[0]))
    with pytest.raises(AssertionError, match="duplicate endpoint.*tavily.*search"):
        _assert_binding_matrix(builtin_definitions())


def test_matrix_detects_duplicate_search_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.support import search_input_cases

    rows = search_input_cases.WEB_CASES
    monkeypatch.setattr(search_input_cases, "WEB_CASES", (*rows, rows[0]))
    with pytest.raises(AssertionError, match=f"duplicate web input.*{rows[0].key[0]}"):
        _assert_binding_matrix(builtin_definitions())


def test_matrix_detects_wrong_result_type(monkeypatch: pytest.MonkeyPatch) -> None:
    key: CaseKey = ("valyu", "search", "academic")
    wrong = replace(CASES[key], result=CASES["valyu", "search", "web"].result)
    monkeypatch.setitem(CASES, key, wrong)
    with pytest.raises(AssertionError, match="valyu.*search.*academic.*expected PaperSearchHit"):
        _assert_binding_matrix(builtin_definitions())


def test_native_matrix_reports_missing_and_unexpected_bindings() -> None:
    catalog = builtin_definitions()
    _assert_binding_matrix(catalog)

    # Drop only the secondary interface, keeping the provider and endpoint intact.
    valyu = catalog["valyu"]
    search = valyu.endpoints["search"]
    web_only = replace(search, bindings={"web": search.bindings["web"]})
    partial = replace(valyu, endpoints={**valyu.endpoints, "search": web_only})
    with pytest.raises(AssertionError, match=r"missing=.*\('valyu', 'search', 'academic'\)"):
        _assert_binding_matrix({**catalog, "valyu": partial})
    extra = replace(valyu, endpoints={**valyu.endpoints, "unexpected": web_only})
    with pytest.raises(AssertionError, match=r"unexpected=.*\('valyu', 'unexpected', 'web'\)"):
        _assert_binding_matrix({**catalog, "valyu": extra})


def test_matrix_rejects_extra_authentication_header() -> None:
    import httpx

    from tests.support.search_input_cases import assert_request

    case = CASES["exa", "contents", "fetch"]
    request = httpx.Request(
        "POST",
        case.api_url + case.path,
        headers={**case.headers, "Authorization": "Bearer PRIVATE_AUTH"},
        json=case.baseline,
    )
    with pytest.raises(AssertionError, match="authentication"):
        assert_request(request, case, case.baseline)


@pytest.mark.parametrize(
    ("body", "expected", "reason"),
    [
        (b'{"text":false,"text":true}', True, "duplicate JSON field"),
        (b'{"text":1}', True, "wrong JSON values or types"),
        (b'{"text":1.0}', 1, "wrong JSON values or types"),
    ],
)
def test_matrix_rejects_duplicate_or_wrongly_typed_json(
    body: bytes, expected: bool | int, reason: str
) -> None:
    import httpx

    from tests.support.search_input_cases import assert_request

    case = CASES["exa", "contents", "fetch"]
    request = httpx.Request(
        "POST",
        case.api_url + case.path,
        headers={**case.headers, "Content-Type": "application/json"},
        content=body,
    )
    with pytest.raises(AssertionError, match=reason):
        assert_request(request, case, {"text": expected})


def test_matrix_rejects_duplicate_query_item() -> None:
    import httpx

    from tests.support.search_input_cases import assert_request

    case = CASES["tinyfish", "search", "web"]
    request = httpx.Request(
        "GET",
        case.api_url + case.path,
        headers=case.headers,
        params=[("query", case.target), ("query", case.target)],
    )
    with pytest.raises(AssertionError, match="wrong query items"):
        assert_request(request, case, case.baseline)


def _native_toml(name: str, keys: list[CaseKey]) -> str:
    table = f"providers.{name}"
    lines = ["[retry]", "max_attempts = 1", f"[{table}]"]
    if name == "brightdata":
        lines.extend(['search_zone = "search-zone"', 'fetch_zone = "fetch-zone"'])
    lines.append(f"[[{table}.credentials]]")
    if name in FETCH_API_URLS:
        lines.append(f'search_api_url = "{API_URLS[name]}"')
        lines.append(f'fetch_api_url = "{FETCH_API_URLS[name]}"')
    else:
        lines.append(f'api_url = "{API_URLS[name]}"')
    if name not in {"arxiv", "crossref", "dblp", "jina", "open_websearch", "unpaywall"}:
        lines.append('api_key_env = "KEY"')
    if name in {"unpaywall", "openalex", "crossref"}:
        lines.append('contact_email_env = "CONTACT"')
    for key in keys:
        _, endpoint, interface = key
        lines.extend(
            [
                f"[[{table}.instances]]",
                f'name = "{interface}_{endpoint}"',
                f'endpoint = "{endpoint}"',
                f'interface = "{interface}"',
            ]
        )
        for field, value in CASES[key].required_defaults.items():
            lines.append(f"extra_body.{field} = {json.dumps(value)}")
    return "\n".join(lines)


async def _invoke_native(bindings: RuntimeBindings, key: CaseKey, case: OperationCase) -> None:
    from agent_search_gateway.contracts.inputs import SearchInputs
    from agent_search_gateway.contracts.instances import InstanceKey
    from agent_search_gateway.contracts.results import OAResolution, PaperSearchHit
    from agent_search_gateway.providers.native.pooled import (
        PooledAcademicProvider,
        PooledWebProvider,
    )
    from agent_search_gateway.url_normalization import normalize_url

    name, endpoint, interface = key
    selected = InstanceKey(name, f"{interface}_{endpoint}")
    bound = bindings.directory[selected]
    assert (bound.resolved.endpoint, bound.resolved.interface) == (endpoint, interface)
    assert bound.resolved.defaults == case.required_defaults
    provider = bound.target
    if interface == "resolve":
        assert bindings.resolver is not None and provider is bindings.resolver
        resolution = await bindings.resolver.resolve(case.target)
        assert isinstance(resolution, OAResolution) and resolution == case.result
    elif interface == "fetch":
        assert bindings.fetch_view[selected] is bound
        assert isinstance(provider, PooledWebProvider)
        url = normalize_url(case.target)
        assert provider.supports_url(url)
        options = provider.prepare_options("fetch", {}, target=url)
        candidate = await provider.fetch(url, effective_options=options)
        assert isinstance(candidate, URLFetchCandidate) and candidate == case.result
    else:
        assert bindings.search_view[selected] is bound
        assert isinstance(provider, PooledAcademicProvider | PooledWebProvider)
        question = "Which graphs?" if endpoint == "discover_papers" else None
        inputs = SearchInputs(case.target, question, keywords=(case.target,))
        search = provider.bind_prepared_search(inputs, provider.prepare_search_options(None))
        assert search is not None and search.query == case.target
        hits = await provider.search(search.query, effective_options=search.options)
        hit_type = KeywordSearchHit if interface == "web" else PaperSearchHit
        assert hits and all(isinstance(hit, hit_type) for hit in hits)
        assert hits == case.result


@pytest.mark.parametrize("name", tuple(dict.fromkeys(key[0] for key in BINDING_KEYS)))
async def test_explicit_native_matrix_matches_independent_binding_cases(
    tmp_path: Path, name: str
) -> None:
    from contextlib import aclosing

    import httpx

    from agent_search_gateway.config.loader import load_toml
    from agent_search_gateway.runtime.bindings import build_bindings
    from tests.support.alphaxiv import AlphaXivRecorder
    from tests.support.native_config import resolve_with_postprocessor
    from tests.support.search_input_cases import FIXTURES, assert_request

    catalog = builtin_definitions()
    _assert_binding_matrix(catalog)
    # Keep all sibling interfaces live on the same credential throughout the test.
    keys = [key for key in BINDING_KEYS if key[0] == name]
    path = tmp_path / "config.toml"
    path.write_text(_native_toml(name, keys), encoding="utf-8")
    env = {"KEY": "PRIVATE_AUTH", "CONTACT": "contact@example.test"}
    config = resolve_with_postprocessor(
        load_toml(path), env, catalog=catalog, include_web=name == "unpaywall"
    )
    requests: list[httpx.Request] = []
    rpc = AlphaXivRecorder()
    selected: CaseKey | None = None

    async def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert selected is not None, f"{name} made a request during assembly"
        key = selected
        if name == "alphaxiv":
            return await rpc(request)
        academic = key[2] == "academic" and name != "valyu"
        directory = FIXTURES / "academic" if academic else FIXTURES
        return httpx.Response(200, content=CASES[key].response_bytes(directory / name))

    transport = httpx.MockTransport(respond)
    bindings = await build_bindings(
        config, http_client_factory=lambda **_: httpx.AsyncClient(transport=transport)
    )
    async with aclosing(bindings):
        assert not requests
        for index, key in enumerate(keys):
            selected = key
            await _invoke_native(bindings, key, CASES[key])
            selected = None
            assert len(requests) == index + 1, f"{key} expected one physical request"
            request = requests[index]
            case = CASES[key]
            fields = case.baseline
            if name == "alphaxiv":
                call = rpc.calls[index]
                assert isinstance(call.id, str) and call.id
                assert call.id not in {previous.id for previous in rpc.calls[:index]}
                assert request.headers["MCP-Protocol-Version"] == "2025-11-25"
                fields = {
                    "jsonrpc": "2.0",
                    "id": call.id,
                    "method": "tools/call",
                    "params": {"name": key[1], "arguments": case.baseline},
                }
            base = API_URLS[name]
            if key[2] == "fetch":
                base = FETCH_API_URLS.get(name, base)
            origin = str(httpx.URL(base).copy_with(path=""))
            wire_case = replace(case, path=case.default_path or case.path)
            assert_request(request, wire_case, fields, origin=origin)
        assert len(requests) == len(keys)


@pytest.mark.parametrize(
    ("key", "tool"),
    [
        (("youcom", "search", "web"), "you-search"),
        (("youcom", "contents", "fetch"), "you-extract"),
        (("deepseek", "search", "web"), "deepseek_search"),
        (("deepseek", "fetch", "fetch"), "deepseek_fetch"),
    ],
)
async def test_alternate_transport_keeps_the_same_instance_and_operation(
    key: CaseKey, tool: str
) -> None:
    import tomllib
    from contextlib import aclosing

    import httpx

    from agent_search_gateway.contracts.instances import InstanceKey
    from agent_search_gateway.contracts.options import OptionError
    from agent_search_gateway.providers.native.pooled import PooledWebProvider
    from agent_search_gateway.runtime.bindings import build_bindings
    from tests.support.native_config import resolve_with_postprocessor
    from tests.support.search_input_cases import (
        FIXTURES,
        YOU_FREE,
        assert_request,
        assert_youcom_rpc,
        vercel_body,
        vercel_headers,
        vercel_reply,
        youcom_reply,
    )

    name, endpoint, interface = key
    selected = InstanceKey(name, f"{interface}_{endpoint}")
    keys = [row for row in BINDING_KEYS if row[0] == name]
    data = tomllib.loads(_native_toml(name, keys))
    provider = data["providers"][name]
    provider["credential_strategy"] = "round_robin"
    gateway = "https://ai-gateway.vercel.sh"
    provider["credentials"].append(
        {"api_url": YOU_FREE}
        if name == "youcom"
        else {"api_url": gateway, "api_key_env": "GATEWAY"}
    )
    config = resolve_with_postprocessor(data, {"KEY": "PRIVATE_AUTH", "GATEWAY": "gateway-key"})
    case = CASES[key]
    alternate = case
    if tool == "you-extract":
        # Match the fixed URL of the MCP fixture on both transports.
        url = "https://example.test/page"
        case = replace(
            case,
            target=url,
            baseline={"urls": [url], "formats": ["markdown"]},
            fixture=b'[{"url":"https://example.test/page","markdown":"REST"}]',
            result=URLFetchCandidate("REST", "REST"),
        )
        markdown = "  # Synthetic page\n\nSynthetic full page body.\n "
        alternate = replace(case, result=URLFetchCandidate(markdown, markdown))
    elif tool == "you-search":
        alternate = replace(
            case,
            result=[
                KeywordSearchHit(
                    f"https://example.test/{i}", f"Example page {i}", f"Synthetic excerpt {i}."
                )
                for i in range(1, 11)
            ],
        )

    requests: list[httpx.Request] = []
    payload = case.response_bytes(FIXTURES / name)
    stage = "search" if interface == "web" else "fetch"
    field = "query" if interface == "web" else "url"
    inputs = {field: case.target}

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(200, content=payload)
        if name == "youcom":
            return youcom_reply(request, stage, "sse" if stage == "search" else "json")
        return vercel_reply(tool, inputs, json.loads(payload))

    transport = httpx.MockTransport(respond)
    bindings = await build_bindings(
        config, http_client_factory=lambda **_: httpx.AsyncClient(transport=transport)
    )
    async with aclosing(bindings):
        assert not requests
        bound = bindings.directory[selected]
        assert isinstance(bound.target, PooledWebProvider)
        invalid = "mcp_session_id" if name == "youcom" else "custom_filter"
        with pytest.raises(OptionError):
            bound.target.prepare_options(stage, {invalid: "unsupported"})
        assert not requests
        await _invoke_native(bindings, key, case)
        [rest] = requests
        assert_request(rest, case, case.baseline, origin=API_URLS[name])
        await _invoke_native(bindings, key, alternate)
        assert bindings.directory[selected] is bound
        _, second = requests
        if name == "youcom":
            instance = f"{name}.{selected.instance}"
            assert_youcom_rpc(second, tool, dict(inputs), instance=instance)
            if tool == "you-search":
                body = json.loads(second.content)
                body["params"]["name"] = "you-extract"
                changed = httpx.Request("POST", second.url, headers=second.headers, json=body)
                mismatch = r"youcom\.web_search.*you-search.*you-extract"
                with pytest.raises(AssertionError, match=mismatch):
                    assert_youcom_rpc(changed, tool, dict(inputs), instance=instance)
        else:
            wire = replace(
                case, path="/v4/ai/language-model", headers=vercel_headers("gateway-key")
            )
            prompt = (
                f'Call {tool} exactly once with {field} "{case.target}". Then acknowledge briefly.'
            )
            args: dict[str, object] = dict(inputs)
            if stage == "search":
                args["needContent"] = False
            assert_request(second, wire, vercel_body(tool, prompt, args), origin=gateway)
