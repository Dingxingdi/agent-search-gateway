"""Reviewed template assignments and request checks shared with migration recipes."""

import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx

from agent_search_gateway.config import resolve_config
from agent_search_gateway.models import SearchEntry, SearchRequest
from agent_search_gateway.orchestrators.search_plan import AcademicCall, WebCall, prepare_calls
from agent_search_gateway.providers.academic.defaults import (
    build_default_academic_registry,
    build_default_oa_resolver_registry,
)
from agent_search_gateway.providers.defaults import build_default_registry
from agent_search_gateway.providers.native.pooled import PooledAcademicProvider, PooledWebProvider
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.url_normalization import normalize_url
from tests.support.alphaxiv import AlphaXivRecorder
from tests.support.endpoint_cases import CaseKey
from tests.support.provider_option_cases import CASES, OperationCase, operation_keys
from tests.support.search_input_cases import FIXTURES, assert_request
from tests.support.template_config import stub_environment

# Each value is the complete native change. GET values become strings on the wire.
EXAMPLES: list[tuple[CaseKey, str, object]] = [
    (("firecrawl", "scrape", "fetch"), "parsers", []),
    (("firecrawl", "search", "web"), "limit", 10),
    (("tavily", "search", "web"), "search_depth", "advanced"),
    (("tavily", "search", "web"), "max_results", 5),
    (("tavily", "extract", "fetch"), "extract_depth", "advanced"),
    (("exa", "search", "web"), "type", "lite"),
    (("exa", "search", "web"), "numResults", 5),
    (("linkup", "search", "web"), "maxResults", 10),
    (("linkup", "fetch", "fetch"), "mode", "pro"),
    (("linkup", "fetch", "fetch"), "renderJs", True),
    (("brave", "web_search", "web"), "count", 10),
    (("anysearch", "search", "web"), "max_results", 5),
    (("parallel", "search", "web"), "mode", "turbo"),
    (("parallel", "search", "web"), "advanced_settings.max_results", 10),
    (("scrape_do", "scrape", "fetch"), "render", True),
    (("zenrows", "scrape", "web"), "mode", "auto"),
    (("zenrows", "scrape", "fetch"), "mode", "auto"),
    (("decodo", "search", "web"), "limit", 20),
    (("decodo", "scrape", "fetch"), "proxy_pool", "standard"),
    (("decodo", "scrape", "fetch"), "headless", "html"),
    (("decodo", "scrape", "fetch"), "main_content", True),
    (("scraperapi", "scrape", "fetch"), "render", True),
    (("scrapingant", "markdown", "fetch"), "browser", False),
    (("youcom", "search", "web"), "count", 10),
    (("keenable", "search", "web"), "max_results", 5),
    (("keenable", "search", "web"), "mode", "realtime"),
    (("open_websearch", "search", "web"), "engines", ["bing", "duckduckgo"]),
    (("open_websearch", "search", "web"), "limit", 50),
    (("baiduqianfan", "web_search", "web"), "web_search.edition", "standard"),
    (
        ("baiduqianfan", "web_search", "web"),
        "web_search.resource_type_filter",
        [
            {"type": "web", "top_k": 20},
            {"type": "image", "top_k": 10},
            {"type": "video", "top_k": 10},
        ],
    ),
    (("baiduqianfan", "agentic_search", "web"), "agentic_search.count", 10),
    (("langsearch", "web_search", "web"), "count", 10),
    (("nimble", "search", "web"), "search_depth", "lite"),
    (("nimble", "search", "web"), "max_results", 10),
    (("nimble", "extract", "fetch"), "driver", "auto"),
    (("context_dev", "web_search", "web"), "numResults", 10),
    (("valyu", "search", "web"), "max_num_results", 10),
    (("valyu", "contents", "fetch"), "extract_effort", "normal"),
    (("deepseek", "search", "web"), "count", 5),
    (("epochal", "search", "web"), "num_results", 10),
    (("epochal", "search", "web"), "max_snippet_characters", 1000),
    (("epochal", "fetch", "fetch"), "max_characters", 100000),
    (("arxiv", "query", "academic"), "max_results", 10),
    (("semantic_scholar", "paper_search", "academic"), "limit", 10),
    (("openalex", "works", "academic"), "per_page", 10),
    (("dblp", "search_publ", "academic"), "h", 10),
    (("crossref", "works", "academic"), "rows", 10),
    (("valyu", "search", "academic"), "max_num_results", 10),
    (("alphaxiv", "discover_papers", "academic"), "prioritize", "recency"),
]


async def run_search_example(runtime: Runtime, request: SearchRequest) -> None:
    [call] = prepare_calls(
        request,
        web_providers=runtime.web_search_providers,
        academic_providers=runtime.academic_search_providers,
    )
    assert isinstance(call, AcademicCall | WebCall)
    assert await call.provider.search(call.binding.query, effective_options=call.binding.options)


def assert_alphaxiv_calls(
    recorder: AlphaXivRecorder, expected: dict[str, dict[str, object]]
) -> None:
    assert len(recorder.calls) == len(expected)
    assert len({call.id for call in recorder.calls}) == len(expected)
    assert recorder.by_tool.keys() == expected.keys()
    for tool, arguments in expected.items():
        [call] = recorder.by_tool[tool]
        assert call.request.url == "https://api.alphaxiv.org/mcp/v1"
        assert json.dumps(call.arguments, sort_keys=True) == json.dumps(arguments, sort_keys=True)


async def check_example_request(
    home: Path,
    raw: dict[str, Any],
    key: CaseKey,
    expected: dict[str, object],
    *,
    override: dict[str, object] | None = None,
) -> None:
    """Check one operation on the full template, using only synthetic credentials."""
    name, _, interface = key
    operation = "search" if interface in {"web", "academic"} else interface
    data = deepcopy(raw)
    table = data["providers"][name]
    table[interface]["enabled"] = True
    [member] = table["credentials"]
    endpoint = httpx.URL(member["api_url"])
    origin = str(endpoint.copy_with(path=""))
    env = stub_environment(data)
    if "api_key_env" in member:
        env[member["api_key_env"]] = "PRIVATE_AUTH"
    registry = build_default_registry()
    academic = build_default_academic_registry()
    oa = build_default_oa_resolver_registry()
    config = resolve_config(
        data, registry, env, academic_registry=academic, oa_resolver_registry=oa
    )

    if name == "alphaxiv":
        assert key == ("alphaxiv", "discover_papers", "academic")
        recorder = AlphaXivRecorder()
        transport = httpx.MockTransport(recorder)
        runtime = await Runtime.build(
            config,
            RuntimePaths.from_home(home),
            http_client_factory=lambda **_: httpx.AsyncClient(transport=transport),
        )
        request = SearchRequest(
            ("RAG", "open-domain QA"),
            question="Which RAG methods improve open-domain QA?",
            providers={"alphaxiv": (SearchEntry(extra_body=override, interface="academic"),)},
        )
        try:
            await run_search_example(runtime, request)
        finally:
            await runtime.aclose()
        assert_alphaxiv_calls(
            recorder,
            {
                "lookup_paper": {"query": "RAG open-domain QA"},
                "discover_papers": {
                    "keywords": ["RAG", "open-domain QA"],
                    "question": "Which RAG methods improve open-domain QA?",
                    "difficulty": 5,
                    **expected,
                },
            },
        )
        return

    case = CASES[key]
    if key == ("dblp", "search_publ", "academic"):
        assert origin == "https://api.dblp.org"
        case = replace(case, path="/v1/search/publ/api")
    # The old template still enables both Qianfan searches at once.
    branches: tuple[OperationCase, ...] = (case,)
    if name == "baiduqianfan":
        branches = tuple(CASES[k] for k in operation_keys(name, interface))
        assert len(branches) == 2
    directory = FIXTURES / "academic" if interface == "academic" and name != "valyu" else FIXTURES
    # Proxy fixtures exercise a custom path prefix. Template origins omit it.
    routes = {}
    for branch in branches:
        path = branch.path.removeprefix("/custom")
        # HTTPX exposes "/" for a bare origin, but preserves its exact URL spelling.
        routes[path or "/"] = replace(branch, path=path)
    observed: dict[str, httpx.Request] = {}

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        assert path in routes and path not in observed, path
        observed[path] = request
        return httpx.Response(200, content=routes[path].response_bytes(directory / name))

    transport = httpx.MockTransport(respond)
    runtime = await Runtime.build(
        config,
        RuntimePaths.from_home(home),
        registry=registry,
        academic_registry=academic,
        oa_resolver_registry=oa,
        http_client_factory=lambda **_: httpx.AsyncClient(transport=transport),
    )
    try:
        if operation == "fetch":
            [fetch] = [item for item in runtime.web_fetch_providers if item.name == name]
            assert isinstance(fetch, PooledWebProvider)
            options = fetch.prepare_options(operation, override or {})
            assert await fetch.fetch(normalize_url(case.target), effective_options=options)
        else:
            providers = (
                runtime.academic_search_providers
                if interface == "academic"
                else runtime.web_search_providers
            )
            [search] = [item for item in providers if item.name == name]
            assert isinstance(search, PooledAcademicProvider | PooledWebProvider)
            options = search.prepare_options(operation, override or {})
            assert await search.search(case.target, effective_options=options)
    finally:
        await runtime.aclose()

    assert observed.keys() == routes.keys()
    for path, branch in routes.items():
        baseline = branch.baseline.copy()
        # The template leaves optional academic contacts and the Scholar key commented.
        baseline.pop("mailto", None)
        if name == "semantic_scholar":
            branch = replace(branch, headers={})
        fields = expected
        if len(branches) > 1:
            child = expected.get(path.rsplit("/", 1)[1], {})
            assert isinstance(child, dict)
            fields = child
        if branch.method == "GET":
            fields = {field: str(value) for field, value in fields.items()}
        assert_request(observed[path], branch, baseline | fields, origin=origin)
