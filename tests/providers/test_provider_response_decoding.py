"""Native response mapping and wire decode counts through the real executor."""

import ast
import json
import logging
import xml.etree.ElementTree as ET
from collections.abc import Callable
from functools import partial
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from agent_search_gateway.contracts.execution import (
    AcademicSearchProvider,
    KeywordSearchProvider,
    LLMInvocation,
    URLFetchProvider,
)
from agent_search_gateway.contracts.results import KeywordSearchHit, URLFetchCandidate
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ErrorCode, ProtocolFailure
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.http import HttpExecutor, HttpStatusFailure
from agent_search_gateway.providers.llm.openai_chat import OpenAIChatCompletionsClient
from agent_search_gateway.providers.native.arxiv.query import ArxivProvider
from agent_search_gateway.providers.native.core.search_works import CoreProvider
from agent_search_gateway.providers.native.crossref.works import CrossrefProvider
from agent_search_gateway.providers.native.dblp.search_publ import DblpProvider
from agent_search_gateway.providers.native.openalex.works import OpenAlexProvider
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.providers.native.semantic_scholar.paper_search import (
    SemanticScholarProvider,
)
from agent_search_gateway.providers.native.unpaywall.doi import UnpaywallResolver
from agent_search_gateway.providers.native.valyu.search import ValyuProvider
from agent_search_gateway.providers.native.youcom import common as youcom
from agent_search_gateway.providers.native.youcom.mcp import decode_tool_response
from agent_search_gateway.url_normalization import normalize_url
from tests.support.academic_diagnostics import (
    assert_candidate_counts,
    assert_response_classification,
    event_fields,
)
from tests.support.endpoint_cases import BINDING_KEYS
from tests.support.http import provider_response
from tests.support.provider_option_cases import linkup_search_options
from tests.support.response_decoding import json_decode_calls, wire_decode_counts
from tests.support.web_diagnostics import assert_safe_response_diagnostic

FIXTURES = Path(__file__).parents[1] / "fixtures" / "providers"


@pytest.mark.parametrize(
    ("provider", "source_id", "title"),
    [
        (ArxivProvider, "2401.12345", "Example arXiv Paper"),
        (DblpProvider, "conf/example/Author24", "A Structured DBLP Paper"),
    ],
)
async def test_xml_diagnostics_and_result_share_one_decode(
    caplog: pytest.LogCaptureFixture,
    provider: type[ArxivProvider] | type[DblpProvider],
    source_id: str,
    title: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    body = (FIXTURES / "academic" / provider.name / "search.xml").read_bytes()
    response = httpx.Response(200, content=body, headers={"content-type": "application/xml"})
    async with provider_response(provider.name, response) as executor:
        with wire_decode_counts(response) as counts:
            hits = await provider(executor).search("graph")

    assert [(hit.source_id, hit.title) for hit in hits] == [(source_id, title)]
    assert_response_classification(
        caplog, response, "success", response_kind="xml", content_type="application/xml"
    )
    assert_candidate_counts(caplog.records, provider.name, 2, 1, {"missing_required_field": 1})
    assert counts == [1]


@pytest.mark.parametrize("stage", ["search", "fetch"])
async def test_deepseek_diagnostics_and_result_share_one_decode(
    caplog: pytest.LogCaptureFixture, stage: str
) -> None:
    caplog.set_level(logging.DEBUG)
    url = "https://example.org/article"
    payload = (
        {"results": [{"url": url, "summary": "Summary", "snippet": "Fallback"}]}
        if stage == "search"
        else {"content": "PRIVATE_BODY"}
    )
    response = httpx.Response(200, json=payload)
    async with provider_response("deepseek", response) as executor:
        adapter = (
            builtin_definitions()["deepseek"]
            .endpoints[stage]
            .bindings["web" if stage == "search" else "fetch"]
            .factory(
                name="deepseek",
                api_url="https://api.example.org",
                secret=SecretValue("PRIVATE_AUTH"),
                http_executor=executor,
            )
        )
        with wire_decode_counts(response) as counts:
            if stage == "search":
                assert isinstance(adapter, KeywordSearchProvider)
                assert await adapter.search("graph") == [KeywordSearchHit(url, snippet="Summary")]
            else:
                assert isinstance(adapter, URLFetchProvider)
                assert await adapter.fetch(normalize_url(url)) == URLFetchCandidate(
                    "PRIVATE_BODY", "PRIVATE_BODY"
                )

    request = response.request
    assert request.method == "POST"
    assert request.url == f"https://api.example.org/v1/tools/{stage}"
    assert request.content == (
        b'{"query":"graph"}' if stage == "search" else b'{"url":"https://example.org/article"}'
    )
    fields, _ = assert_safe_response_diagnostic(caplog, "success")
    assert fields["response_kind"] == "object"
    assert fields["response_bytes"] == len(response.content)
    assert counts == [1]


def _web_adapter(name: str, executor: HttpExecutor, stage: str) -> object:
    interface = "web" if stage == "search" else "fetch"
    [key] = [k for k in BINDING_KEYS if k[0] == name and k[2] == interface]
    options: dict[str, object] = {"api_url": "https://api.example.test"}
    if name in {"apify", "tinyfish"}:
        options = {
            "search_api_url": "https://api.example.test/custom-search",
            "fetch_api_url": "https://api.example.test/custom-fetch",
        }
    if name == "brightdata":
        options.update(search_zone="search-zone", fetch_zone="fetch-zone")
    if name not in {"open_websearch", "jina"}:
        options["secret"] = SecretValue("PRIVATE_AUTH")
    return (
        builtin_definitions()[name]
        .endpoints[key[1]]
        .bindings[key[2]]
        .factory(name=name, http_executor=executor, **options)
    )


def _wire_response(provider: str, fixture: str | dict[str, object]) -> httpx.Response:
    if isinstance(fixture, str):
        return httpx.Response(
            200,
            content=(FIXTURES / provider / f"{fixture}.json").read_bytes(),
            headers={"content-type": "application/json"},
        )
    return httpx.Response(200, json=fixture)


def _assert_web_success(
    caplog: pytest.LogCaptureFixture,
    response: httpx.Response,
    method: str,
    path: str,
    kind: str = "object",
) -> None:
    request = response.request
    assert (request.method, request.url.path) == (method, path)
    assert request.url.host == "api.example.test"
    if method == "POST":
        assert request.headers["content-type"] == "application/json"
    else:
        assert request.content == b""
    diagnostic, _ = assert_safe_response_diagnostic(caplog, "success")
    assert diagnostic["response_kind"] == kind
    assert diagnostic["response_bytes"] == len(response.content)
    assert diagnostic["http_status"] == 200
    assert len(event_fields(caplog.records, "http_attempt_completed")) == 1


_ORGANIC: dict[str, object] = {
    "organic_results": [{"link": "https://example.com/a", "title": "A", "snippet": "Snippet A"}]
}


_WEB_SEARCH_CASES: list[tuple[str, str, str, str | dict[str, object], list[str]]] = [
    ("anysearch", "POST", "/v1/search", "search", ["AnySearch result"]),
    ("epochal", "POST", "/v1/search", "search", ["Live result", "Second hit"]),
    ("apify", "POST", "/custom-search", "search", ["First", "Second"]),
    ("brave", "GET", "/res/v1/web/search", "search", ["Brave result"]),
    (
        "brightdata",
        "POST",
        "/request",
        {"organic": [{"link": "https://example.com/a", "title": "A", "description": "Snippet A"}]},
        ["A"],
    ),
    ("context_dev", "POST", "/v1/web/search", "search", ["First", "Second"]),
    (
        "decodo",
        "POST",
        "/v1/search",
        {
            "status": "done",
            "search_results": [
                {"link": "https://example.com/b", "title": "B", "description": "Snippet B"},
                {"link": "https://example.com/a", "title": "A", "description": "Snippet A"},
            ],
        },
        ["B", "A"],
    ),
    ("doubao", "POST", "/web_search", "search_success", ["First page", "Second page"]),
    ("exa", "POST", "/search", "search", ["Exa result"]),
    ("firecrawl", "POST", "/v2/search", "search", ["Firecrawl result"]),
    ("keenable", "POST", "/v1/search", "search_success", ["First page", "Second page"]),
    ("langsearch", "POST", "/v1/web-search", "search", ["First title", "Second title"]),
    ("linkup", "POST", "/v1/search", "search", ["Linkup result"]),
    ("nimble", "POST", "/v2/search", "search", ["First title", "Second title"]),
    ("open_websearch", "POST", "/search", "search_success", ["First page", "Second page"]),
    ("parallel", "POST", "/v1/search", "search", ["Parallel result"]),
    ("scrape_do", "GET", "/plugin/google/search", _ORGANIC, ["A"]),
    (
        "scrapegraphai",
        "POST",
        "/api/search",
        {
            "id": "search-id",
            "results": [
                {"url": "https://example.com/a", "title": "A", "content": "# Full page\nbody"}
            ],
        },
        ["A"],
    ),
    ("scraperapi", "GET", "/structured/google/search", _ORGANIC, ["A"]),
    ("scrapingdog", "GET", "/google", _ORGANIC, ["A"]),
    ("serpapi", "GET", "/search", _ORGANIC, ["A"]),
    ("tavily", "POST", "/search", "search", ["Example result"]),
    ("tinyfish", "GET", "/custom-search", "search", ["TinyFish result"]),
    ("valyu", "POST", "/v1/search", "web_search", ["First", "Second"]),
    ("youcom", "POST", "/v1/search", "search_success", ["First page", "Second page"]),
    ("yuanbao", "POST", "/SearchPro", "search", ["示例标题", "另一篇示例"]),
    (
        "zenrows",
        "GET",
        "/v1/",
        {
            "parsed": {
                "organic_results": [
                    {
                        "url": "https://example.com/asyncio",
                        "title": "Asyncio",
                        "snippet": "First result",
                    }
                ]
            }
        },
        ["Asyncio"],
    ),
]


@pytest.mark.parametrize(
    ("provider", "method", "path", "fixture", "titles"),
    _WEB_SEARCH_CASES,
)
async def test_web_search_shares_one_decode(
    caplog: pytest.LogCaptureFixture,
    provider: str,
    method: str,
    path: str,
    fixture: str | dict[str, object],
    titles: list[str],
) -> None:
    caplog.set_level(logging.DEBUG)
    response = _wire_response(provider, fixture)
    async with provider_response(provider, response) as executor:
        adapter = _web_adapter(provider, executor, "search")
        assert isinstance(adapter, KeywordSearchProvider)
        with wire_decode_counts(response) as counts:
            options = linkup_search_options() if provider == "linkup" else None
            hits = await adapter.search("graph", effective_options=options)

    assert [hit.title for hit in hits] == titles
    request = response.request
    assert b"graph" in (request.content if method == "POST" else request.url.query)
    _assert_web_success(caplog, response, method, path)
    assert counts == [1]


_WEB_FETCH_CASES: list[
    tuple[str, str, str, str | dict[str, object], str, str | URLFetchCandidate]
] = [
    (
        "epochal",
        "POST",
        "/v1/fetch",
        "fetch",
        "example.org/article",
        "  # 阅读\n\nAn extracted page.\n",
    ),
    ("apify", "POST", "/custom-fetch", "fetch", "origin.test/page", "  # Article\n\n正文。\n"),
    (
        "context_dev",
        "POST",
        "/v1/web/scrape",
        "scrape",
        "example.test/guide",
        "# Guide\n\n  Context example.\n",
    ),
    (
        "doubao",
        "POST",
        "/fetch",
        "fetch_success",
        "example.com/article?q=synthetic",
        "  First synthetic paragraph.\n\nSecond synthetic paragraph.\n",
    ),
    ("exa", "POST", "/contents", "contents", "example.com/exa", "Fetched Exa text"),
    (
        "firecrawl",
        "POST",
        "/v2/scrape",
        "scrape",
        "example.com/fire",
        URLFetchCandidate("<article>Fetched raw</article>", "Fetched markdown"),
    ),
    (
        "keenable",
        "GET",
        "/v1/fetch",
        "fetch_success",
        "example.com/final",
        "  # Synthetic page\n\nA neutral body.\n",
    ),
    (
        "linkup",
        "POST",
        "/v1/fetch",
        "fetch",
        "example.com/linkup",
        URLFetchCandidate("<article>Linkup raw</article>", "Linkup markdown"),
    ),
    (
        "nimble",
        "POST",
        "/v2/extract",
        "extract",
        "example.test/guide",
        "# Guide\n\n  Example code.\n",
    ),
    (
        "open_websearch",
        "POST",
        "/fetch-web",
        "fetch_success",
        "example.com/page?key=value",
        "  # Synthetic page\n\nNeutral content.\n",
    ),
    (
        "parallel",
        "POST",
        "/v1/extract",
        "extract",
        "example.com/parallel",
        "# Parallel page\n\nFull page content.",
    ),
    (
        "scrapegraphai",
        "POST",
        "/api/scrape",
        {"id": "scrape-id", "results": {"markdown": {"data": ["# page\nbody"]}}},
        "example.com/path",
        "# page\nbody",
    ),
    (
        "scrapingant",
        "GET",
        "/v2/markdown",
        {"url": "https://example.com/path", "markdown": "# page\nbody"},
        "example.com/path",
        "# page\nbody",
    ),
    (
        "tavily",
        "POST",
        "/extract",
        "extract",
        "example.com/a",
        URLFetchCandidate("Extracted raw body"),
    ),
    (
        "tinyfish",
        "POST",
        "/custom-fetch",
        "fetch",
        "example.com/tiny",
        "TinyFish fetched markdown",
    ),
    (
        "valyu",
        "POST",
        "/v1/contents",
        "contents",
        "example.test/page",
        " \n# Verified page\n\nOriginal text.\n ",
    ),
    (
        "youcom",
        "POST",
        "/v1/contents",
        "fetch_success",
        "example.com/page",
        "  # Page\n\nSelected body.\n",
    ),
]


@pytest.mark.parametrize(
    ("provider", "method", "path", "fixture", "target", "expected"),
    _WEB_FETCH_CASES,
)
async def test_web_fetch_shares_one_decode(
    caplog: pytest.LogCaptureFixture,
    provider: str,
    method: str,
    path: str,
    fixture: str | dict[str, object],
    target: str,
    expected: str | URLFetchCandidate,
) -> None:
    caplog.set_level(logging.DEBUG)
    url = normalize_url(f"https://{target}")
    response = _wire_response(provider, fixture)
    async with provider_response(provider, response) as executor:
        adapter = _web_adapter(provider, executor, "fetch")
        assert isinstance(adapter, URLFetchProvider)
        with wire_decode_counts(response) as counts:
            candidate = await adapter.fetch(url)

    if isinstance(expected, str):
        expected = URLFetchCandidate(expected, expected)
    assert candidate == expected
    request = response.request
    if method == "POST":
        assert str(url).encode() in request.content
    else:
        assert request.url.params["url"] == str(url)
    _assert_web_success(
        caplog, response, method, path, "array" if provider == "youcom" else "object"
    )
    assert counts == [1]


@pytest.mark.parametrize("provider", ["nimble", "context_dev", "valyu"])
@pytest.mark.parametrize("stage", ["search", "fetch"])
async def test_web_status_only_callbacks_skip_decode(
    caplog: pytest.LogCaptureFixture, provider: str, stage: str
) -> None:
    caplog.set_level(logging.DEBUG)
    response = httpx.Response(403, content=b"not JSON")
    async with provider_response(provider, response) as executor:
        adapter = _web_adapter(provider, executor, stage)
        with wire_decode_counts(response) as counts, pytest.raises(HttpStatusFailure) as caught:
            if stage == "search":
                assert isinstance(adapter, KeywordSearchProvider)
                await adapter.search("graph")
            else:
                assert isinstance(adapter, URLFetchProvider)
                await adapter.fetch(normalize_url("https://example.test/guide"))
    assert caught.value.status_code == 403
    diagnostic, _ = assert_safe_response_diagnostic(caplog, "error")
    assert diagnostic["category"] == "http_status"
    assert counts == [0]


_KEY = SecretValue("PRIVATE_AUTH")


@pytest.mark.parametrize(
    ("provider", "factory", "path", "titles"),
    [
        (
            "core",
            partial(CoreProvider, api_key=_KEY),
            "/v3/search/works/",
            ["CORE Example", "Full Text Fallback"],
        ),
        ("crossref", CrossrefProvider, "/works", ["Crossref Example", "No Date Paper"]),
        (
            "openalex",
            partial(OpenAlexProvider, api_key=_KEY),
            "/works",
            ["OpenAlex Example", "Fallback Landing"],
        ),
        (
            "semantic_scholar",
            SemanticScholarProvider,
            "/graph/v1/paper/search",
            ["Attention Is All You Need", "Minimal Paper"],
        ),
        ("valyu", partial(ValyuProvider, api_key=_KEY), "/v1/search", ["An illustrative paper"]),
    ],
)
async def test_academic_json_shares_one_decode(
    caplog: pytest.LogCaptureFixture,
    provider: str,
    factory: Callable[[HttpExecutor], AcademicSearchProvider],
    path: str,
    titles: list[str],
) -> None:
    caplog.set_level(logging.DEBUG)
    response = (
        _wire_response(provider, "paper_search")
        if provider == "valyu"
        else _wire_response(f"academic/{provider}", "search")
    )
    async with provider_response(provider, response) as executor:
        with wire_decode_counts(response) as counts:
            hits = await factory(executor).search("graph")

    assert [hit.title for hit in hits] == titles
    request = response.request
    assert request.url.path == path
    if provider == "valyu":
        assert request.method == "POST"
        assert json.loads(request.content)["included_sources"] == ["academic"]
    else:
        assert request.method == "GET"
        assert "graph" in request.url.params.values()
        assert_candidate_counts(caplog.records, provider, 3, 2, {"missing_required_field": 1})
    assert_response_classification(caplog, response, "success", response_kind="object")
    assert counts == [1]


@pytest.mark.parametrize("status", [200, 404, 403])
async def test_unpaywall_decodes_only_accepted_result(
    caplog: pytest.LogCaptureFixture, status: int
) -> None:
    caplog.set_level(logging.DEBUG)
    response = (
        _wire_response("academic/unpaywall", "oa")
        if status == 200
        else httpx.Response(status, content=b"not JSON")
    )
    async with provider_response("unpaywall", response) as executor:
        resolver = UnpaywallResolver(executor, contact_email=SecretValue("client@example.test"))
        doi = "https://doi.org/10.1000/UNPAYWALL.EXAMPLE"
        with wire_decode_counts(response) as counts:
            if status == 403:
                with pytest.raises(HttpStatusFailure) as caught:
                    await resolver.resolve(doi)
                assert caught.value.status_code == 403
            elif status == 404:
                assert await resolver.resolve(doi) is None
            else:
                result = await resolver.resolve(doi)
                assert result is not None
                assert str(result.pdf_url) == "https://repository.example/article.pdf"
                assert result.oa_status == "gold"
                assert result.license == "cc-by"

    assert response.request.method == "GET"
    assert response.request.url.raw_path.startswith(b"/v2/10.1000%2Funpaywall.example?")
    semantic = {200: "success", 404: "no_match", 403: "error"}[status]
    diagnostic, _ = assert_safe_response_diagnostic(caplog, semantic)
    assert diagnostic["http_status"] == status
    assert counts == [int(status == 200)]


async def test_openai_chat_shares_one_envelope_decode(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    response = httpx.Response(200, json={"choices": [{"message": {"content": "answer"}}]})
    async with provider_response("chat", response) as executor:
        client = OpenAIChatCompletionsClient(
            name="chat",
            api_url="https://api.example.test",
            secret=_KEY,
            executor=executor,
            retry_policy=RetryPolicy(1, 0, 0, 5),
        )
        with wire_decode_counts(response) as counts:
            output = await client.complete_text(
                LLMInvocation("chat", "model", {}), [{"role": "user", "content": "question"}]
            )

    assert output == "answer"
    assert response.request.url.path == "/v1/chat/completions"
    assert json.loads(response.request.content) == {
        "model": "model",
        "messages": [{"role": "user", "content": "question"}],
    }
    diagnostic, _ = assert_safe_response_diagnostic(caplog, "success")
    assert diagnostic["protocol_attempt"] == diagnostic["attempt"] == 1
    assert counts == [1]


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize("media_type", ["application/json", "text/event-stream"])
async def test_youcom_mcp_skips_standard_decode(
    stage: str, media_type: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    rpc_id = UUID(int=1)
    monkeypatch.setattr(youcom, "uuid4", lambda: rpc_id)
    fixture = FIXTURES / "youcom" / f"mcp_{stage}_structured.json"
    envelope = json.loads(fixture.read_bytes())
    envelope["id"] = rpc_id.hex
    body = json.dumps(envelope)
    if media_type == "text/event-stream":
        body = f"event: message\ndata: {body}\n\n"
    response = httpx.Response(200, content=body.encode(), headers={"content-type": media_type})
    endpoint = "https://api.you.com/mcp/free"
    custom_calls: list[str] = []

    def track(raw: httpx.Response, request_id: str, name: str, operation: str) -> dict[str, object]:
        custom_calls.append(operation)
        return decode_tool_response(raw, request_id, name, operation)

    monkeypatch.setattr(youcom, "decode_tool_response", track)
    async with provider_response("youcom", response) as executor:
        endpoint_name = "search" if stage == "search" else "contents"
        binding = (
            builtin_definitions()["youcom"]
            .endpoints[endpoint_name]
            .bindings["web" if stage == "search" else "fetch"]
        )
        adapter = binding.factory(name="youcom", api_url=endpoint, http_executor=executor)
        with json_decode_calls() as calls:
            if stage == "search":
                assert isinstance(adapter, KeywordSearchProvider)
                hits = await adapter.search("neutral query")
                assert [hit.title for hit in hits] == [f"Example page {i}" for i in range(1, 11)]
            else:
                assert isinstance(adapter, URLFetchProvider)
                result = await adapter.fetch(normalize_url("https://example.test/page"))
                markdown = "  # Synthetic page\n\nSynthetic full page body.\n "
                assert result == URLFetchCandidate(markdown, markdown)

    assert response.request.method == "POST"
    assert response.request.url == endpoint
    assert response.request.headers["mcp-name"] == (
        "you-search" if stage == "search" else "you-extract"
    )
    diagnostic, _ = assert_safe_response_diagnostic(caplog, "success")
    assert diagnostic["response_kind"] == "object"
    assert calls == []
    assert custom_calls == [stage]


@pytest.mark.parametrize("native", [False, True])
async def test_decodo_fetch_skips_standard_decode(
    native: bool, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    body = "# Extracted body\n"
    response = (
        httpx.Response(
            200, json={"results": [{"task_id": "task", "status_code": 200, "content": body}]}
        )
        if native
        else httpx.Response(200, text=body)
    )
    async with provider_response("decodo", response) as executor:
        adapter = _web_adapter("decodo", executor, "fetch")
        assert isinstance(adapter, URLFetchProvider)
        with wire_decode_counts(response) as counts:
            result = await adapter.fetch(normalize_url("https://example.com"))

    assert result == URLFetchCandidate(body, body)
    _assert_web_success(caplog, response, "POST", "/v1/scrape", "text")
    assert counts == [0]


_TEXT_FETCH = ("brightdata", "jina", "scrape_do", "scraperapi", "scrapingdog", "zenrows")


@pytest.mark.parametrize("provider", _TEXT_FETCH)
async def test_text_fetch_does_not_infer_json(provider: str) -> None:
    body = '{"page": "unchanged"}\n'
    response = httpx.Response(200, content=body, headers={"content-type": "application/json"})
    async with provider_response(provider, response) as executor:
        adapter = _web_adapter(provider, executor, "fetch")
        assert isinstance(adapter, URLFetchProvider)
        with wire_decode_counts(response) as counts:
            result = await adapter.fetch(normalize_url("https://example.test/page"))
    assert result == URLFetchCandidate(body, body)
    assert counts == [0]


async def test_alphaxiv_mcp_skips_standard_decode() -> None:
    from tests.support.alphaxiv import tool_response

    responses: list[httpx.Response] = []

    def respond(request: httpx.Request) -> httpx.Response:
        response = tool_response(request, "A complete paper.")
        responses.append(response)
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="alphaxiv")
        adapter = _web_adapter("alphaxiv", executor, "fetch")
        assert isinstance(adapter, URLFetchProvider)
        with json_decode_calls() as decodes:
            result = await adapter.fetch(normalize_url("https://arxiv.org/abs/1706.03762"))
    assert not decodes
    assert result == URLFetchCandidate("A complete paper.", "A complete paper.")
    assert len(responses) == 1


def test_registered_web_capabilities_match_wire_cases() -> None:
    registry = builtin_definitions()
    # Native dual searches live in test_baiduqianfan and test_zhihu. DeepSeek
    # and the Decodo custom codec have dedicated real-executor tests above.
    search = {case[0] for case in _WEB_SEARCH_CASES} | {"baiduqianfan", "zhihu", "deepseek"}
    fetch = {case[0] for case in _WEB_FETCH_CASES} | {
        *_TEXT_FETCH,
        "deepseek",
        "decodo",
        "alphaxiv",
    }
    web_keys = {
        (name, endpoint, interface)
        for name, definition in registry.items()
        for endpoint, target in definition.endpoints.items()
        for interface in target.bindings
        if interface in {"web", "fetch"}
    }
    assert web_keys == {key for key in BINDING_KEYS if key[2] in {"web", "fetch"}}
    assert {name for name, _, interface in web_keys if interface == "web"} == search
    assert {name for name, _, interface in web_keys if interface == "fetch"} == fetch


def test_standard_callbacks_do_not_parse_the_wire_body() -> None:
    # Include shared helpers taking a context and inline callbacks. Custom codecs,
    # nested Yuanbao pages, model output, preview scanning and event observers
    # operate on other representations outside these functions.
    root = Path(__file__).parents[2] / "src" / "agent_search_gateway" / "providers"
    for group in ("native", "llm"):
        checked = 0
        for path in (root / group).rglob("*.py"):
            module = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(module):
                if isinstance(node, ast.FunctionDef):
                    if not any(
                        arg.annotation and "ResponseContext" in ast.unparse(arg.annotation)
                        for arg in node.args.args
                    ):
                        continue
                elif isinstance(node, ast.keyword):
                    if node.arg not in {"response_diagnostics", "response_inspector"}:
                        continue
                else:
                    continue
                checked += 1
                for call in ast.walk(node):
                    if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute):
                        assert call.func.attr not in {"json", "loads", "fromstring"}, (
                            path.name,
                            call.lineno,
                        )
        assert checked, group


@pytest.mark.parametrize("provider", [ArxivProvider, DblpProvider])
async def test_xml_decode_failure_chains_the_original_parse_error(
    provider: type[ArxivProvider] | type[DblpProvider], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    response = httpx.Response(200, text="<broken>")
    errors: list[ET.ParseError] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        executor = HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name=provider.name)
        with (
            wire_decode_counts(response, xml_errors=errors) as counts,
            pytest.raises(ProtocolFailure) as caught,
        ):
            await provider(executor).search("graph")
    assert counts == [1]
    [error] = errors
    assert caught.value.__cause__ is error
    assert caught.value.code is ErrorCode.PROTOCOL_ERROR
    assert caught.value.diagnostics == {
        "category": "decode",
        "semantic_result": "unknown",
        "response_kind": "unknown",
    }
    assert_response_classification(caplog, response, "decode", response_kind="unknown")
    assert not event_fields(caplog.records, "http_failed")
    assert not event_fields(caplog.records, "http_retrying")


@pytest.mark.parametrize(
    ("provider", "empty_root"),
    [
        (ArxivProvider, '<feed xmlns="http://www.w3.org/2005/Atom"/>'),
        (DblpProvider, "<result><hits/></result>"),
    ],
)
@pytest.mark.parametrize("recover", [True, False])
async def test_xml_http_retry_keeps_status_precedence_and_fresh_diagnostics(
    caplog: pytest.LogCaptureFixture,
    provider: type[ArxivProvider] | type[DblpProvider],
    empty_root: str,
    recover: bool,
) -> None:
    caplog.set_level(logging.DEBUG)
    first = httpx.Response(429, text="<wrong/>")
    last = httpx.Response(200, text=empty_root) if recover else httpx.Response(503, text="<bad>")
    replies = iter([first, last])
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: next(replies))) as client:
        executor = HttpExecutor(client, RetryPolicy(2, 0, 0, 5), provider_name=provider.name)
        with wire_decode_counts(first, last) as counts:
            call = provider(executor).search("graph")
            if recover:
                assert await call == []
            else:
                with pytest.raises(HttpStatusFailure) as caught:
                    await call
                assert caught.value.status_code == 503
                assert caught.value.diagnostics["category"] == "decode"
    assert counts == [1, 1]
    initial, final = event_fields(caplog.records, "provider_response_diagnostic")
    assert initial["category"] == "invalid_envelope"
    assert initial["http_status"] == 429 and initial["response_kind"] == "xml"
    assert final["http_status"] == last.status_code
    assert final["response_kind"] == ("xml" if recover else "unknown")
    assert final["semantic_result"] == ("success" if recover else "unknown")
    assert final.get("category") == (None if recover else "decode")
    assert len(event_fields(caplog.records, "http_retrying")) == 1
    assert len(event_fields(caplog.records, "http_failed")) == int(not recover)
