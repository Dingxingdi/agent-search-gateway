"""Native response mapping and wire decode counts through the real executor."""

import json
import logging
from collections.abc import Callable
from functools import partial
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from agent_search_gateway.models import LLMInvocation, RetryPolicy
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.academic.arxiv import ArxivProvider
from agent_search_gateway.providers.academic.core import CoreProvider
from agent_search_gateway.providers.academic.crossref import CrossrefProvider
from agent_search_gateway.providers.academic.dblp import DblpProvider
from agent_search_gateway.providers.academic.openalex import OpenAlexProvider
from agent_search_gateway.providers.academic.semantic_scholar import SemanticScholarProvider
from agent_search_gateway.providers.academic.unpaywall import UnpaywallResolver
from agent_search_gateway.providers.academic.valyu import ValyuProvider
from agent_search_gateway.providers.contracts import (
    AcademicSearchProvider,
    KeywordSearchHit,
    KeywordSearchProvider,
    URLFetchCandidate,
    URLFetchProvider,
)
from agent_search_gateway.providers.defaults import build_default_registry
from agent_search_gateway.providers.http import HttpExecutor, HttpStatusFailure
from agent_search_gateway.providers.llm.openai_chat import OpenAIChatCompletionsClient
from agent_search_gateway.providers.web import youcom
from agent_search_gateway.providers.web.deepseek import DeepSeekAdapter
from agent_search_gateway.url_normalization import normalize_url
from tests.support.academic_diagnostics import (
    assert_candidate_counts,
    assert_response_classification,
    event_fields,
)
from tests.support.http import provider_response
from tests.support.response_decoding import wire_decode_counts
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
        adapter = DeepSeekAdapter(
            name="deepseek",
            api_url="https://api.example.org",
            secret=SecretValue("PRIVATE_AUTH"),
            http_executor=executor,
        )
        with wire_decode_counts(response) as counts:
            if stage == "search":
                assert await adapter.search("graph") == [KeywordSearchHit(url, snippet="Summary")]
            else:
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


def _web_adapter(name: str, executor: HttpExecutor) -> object:
    options: dict[str, object] = {"api_url": "https://api.example.test"}
    if name in {"apify", "tinyfish"}:
        options = {
            "search_api_url": "https://api.example.test/custom-search",
            "fetch_api_url": "https://api.example.test/custom-fetch",
        }
    if name == "brightdata":
        options.update(search_zone="search-zone", fetch_zone="fetch-zone")
    if name != "open_websearch":
        options["secret"] = SecretValue("PRIVATE_AUTH")
    return (
        build_default_registry().require(name).factory(name=name, http_executor=executor, **options)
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


_ORGANIC = {
    "organic_results": [{"link": "https://example.com/a", "title": "A", "snippet": "Snippet A"}]
}


@pytest.mark.parametrize(
    ("provider", "method", "path", "fixture", "titles"),
    [
        ("anysearch", "POST", "/v1/search", "search", ["AnySearch result"]),
        ("apify", "POST", "/custom-search", "search", ["First", "Second"]),
        ("brave", "GET", "/res/v1/web/search", "search", ["Brave result"]),
        (
            "brightdata",
            "POST",
            "/request",
            {
                "organic": [
                    {"link": "https://example.com/a", "title": "A", "description": "Snippet A"}
                ]
            },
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
    ],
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
        adapter = _web_adapter(provider, executor)
        assert isinstance(adapter, KeywordSearchProvider)
        with wire_decode_counts(response) as counts:
            hits = await adapter.search("graph")

    assert [hit.title for hit in hits] == titles
    request = response.request
    assert b"graph" in (request.content if method == "POST" else request.url.query)
    _assert_web_success(caplog, response, method, path)
    assert counts == [1]


@pytest.mark.parametrize(
    ("provider", "method", "path", "fixture", "target", "expected"),
    [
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
    ],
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
        adapter = _web_adapter(provider, executor)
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
        adapter = _web_adapter(provider, executor)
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
    async with provider_response("youcom", response) as executor:
        adapter = youcom.YouComAdapter(name="youcom", api_url=endpoint, http_executor=executor)
        with wire_decode_counts(response) as counts:
            if stage == "search":
                hits = await adapter.search("neutral query")
                assert [hit.title for hit in hits] == [f"Example page {i}" for i in range(1, 11)]
            else:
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
    assert counts == [0]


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
        adapter = _web_adapter("decodo", executor)
        assert isinstance(adapter, URLFetchProvider)
        with wire_decode_counts(response) as counts:
            result = await adapter.fetch(normalize_url("https://example.com"))

    assert result == URLFetchCandidate(body, body)
    _assert_web_success(caplog, response, "POST", "/v1/scrape", "text")
    assert counts == [0]
