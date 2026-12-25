import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

import httpx
import pytest

from agent_search_gateway.contracts.options import PreparedOptions
from agent_search_gateway.contracts.results import KeywordSearchHit
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, ProtocolFailure
from agent_search_gateway.observability import KeyValueFormatter, SecretRedactor, SecretValue
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.anysearch.search import AnySearchAdapter
from agent_search_gateway.providers.native.brave.web_search import BraveWebSearch
from agent_search_gateway.providers.native.brightdata.request import BrightDataSearch
from agent_search_gateway.providers.native.decodo.search import DecodoSearch
from agent_search_gateway.providers.native.deepseek.search import DeepSeekSearch
from agent_search_gateway.providers.native.exa.search import ExaSearch
from agent_search_gateway.providers.native.firecrawl.search import FirecrawlSearch
from agent_search_gateway.providers.native.linkup.search import LinkupSearch
from agent_search_gateway.providers.native.parallel.search import ParallelSearch
from agent_search_gateway.providers.native.scrape_do.google_search import ScrapeDoGoogleSearch
from agent_search_gateway.providers.native.scrapegraphai.search import ScrapeGraphAISearch
from agent_search_gateway.providers.native.scraperapi.google_search import ScraperAPIGoogleSearch
from agent_search_gateway.providers.native.scrapingdog.google import ScrapingDogGoogle
from agent_search_gateway.providers.native.serpapi.search import SerpApiAdapter
from agent_search_gateway.providers.native.tavily.search import TavilySearch
from agent_search_gateway.providers.native.tinyfish.search import TinyFishSearch
from agent_search_gateway.providers.native.web_common import HttpRequester, JsonRequester
from agent_search_gateway.providers.native.zenrows.scrape import ZenRowsSearch
from tests.support.http import RecordingHttpExecutor, RecordingJsonExecutor
from tests.support.logging import structured_test_logger, without_debug_body_previews
from tests.support.provider_option_cases import linkup_search_options
from tests.support.web_diagnostics import assert_safe_response_diagnostic


class _SearchAdapter(Protocol):
    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]: ...


AdapterFactory = Callable[[RecordingJsonExecutor], _SearchAdapter]
NewAdapterFactory = Callable[[RecordingHttpExecutor], _SearchAdapter]


def _firecrawl(executor: JsonRequester) -> _SearchAdapter:
    return FirecrawlSearch(
        name="firecrawl",
        api_url="https://fire.example.test",
        secret=SecretValue("x"),
        http_executor=executor,
    )


def _tavily(executor: JsonRequester) -> _SearchAdapter:
    return TavilySearch(
        name="tavily",
        api_url="https://tavily.example.test",
        secret=SecretValue("x"),
        http_executor=executor,
    )


def _deepseek(executor: JsonRequester) -> _SearchAdapter:
    return DeepSeekSearch(
        name="deepseek",
        api_url="https://deepseek.example.test",
        secret=SecretValue("x"),
        http_executor=executor,
    )


def _exa(executor: JsonRequester) -> _SearchAdapter:
    return ExaSearch(
        name="exa",
        api_url="https://exa.example.test",
        secret=SecretValue("x"),
        http_executor=executor,
    )


def _brave(executor: JsonRequester) -> _SearchAdapter:
    return BraveWebSearch(
        name="brave",
        api_url="https://brave.example.test",
        secret=SecretValue("x"),
        http_executor=executor,
    )


def _anysearch(executor: JsonRequester) -> _SearchAdapter:
    return AnySearchAdapter(
        name="anysearch",
        api_url="https://any.example.test",
        secret=SecretValue("x"),
        http_executor=executor,
    )


def _tinyfish(executor: JsonRequester) -> _SearchAdapter:
    return TinyFishSearch(
        name="tinyfish",
        search_api_url="https://search.tiny.example.test",
        fetch_api_url="https://fetch.tiny.example.test",
        secret=SecretValue("x"),
        http_executor=executor,
    )


def _parallel(executor: JsonRequester) -> _SearchAdapter:
    return ParallelSearch(
        name="parallel",
        api_url="https://parallel.example.test",
        secret=SecretValue("x"),
        http_executor=executor,
    )


@pytest.mark.parametrize(
    ("factory", "payload", "expected_snippet"),
    [
        (
            _firecrawl,
            {
                "success": True,
                "data": {
                    "web": [
                        {"url": "https://example.com/bad", "title": 1},
                        {"url": "https://example.com/good"},
                    ]
                },
            },
            "",
        ),
        (
            _tavily,
            {
                "results": [
                    {"url": "https://example.com/bad", "content": {}},
                    {"url": "https://example.com/good"},
                ]
            },
            "",
        ),
        (
            _exa,
            {
                "results": [
                    {"url": "https://example.com/bad", "title": {}},
                    {
                        "url": "https://example.com/good",
                        "highlights": [""],
                        "summary": "fallback summary",
                    },
                ]
            },
            "fallback summary",
        ),
        (
            _brave,
            {
                "web": {
                    "results": [
                        {"url": "https://example.com/bad", "description": []},
                        {"url": "https://example.com/good"},
                    ]
                }
            },
            "",
        ),
        (
            _anysearch,
            {
                "code": 0,
                "data": {
                    "results": [
                        {"url": "https://example.com/bad", "snippet": []},
                        {"url": "https://example.com/good"},
                    ]
                },
            },
            "",
        ),
        (
            _tinyfish,
            {
                "results": [
                    {"url": "https://example.com/bad", "title": []},
                    {"url": "https://example.com/good"},
                ]
            },
            "",
        ),
        (
            _parallel,
            {
                "results": [
                    {"url": "https://example.com/bad", "excerpts": [1]},
                    {"url": "https://example.com/good", "excerpts": ["Excerpt"]},
                ]
            },
            "Excerpt",
        ),
        (
            _deepseek,
            {
                "results": [
                    {"url": "https://example.com/bad", "summary": {}},
                    {"url": "https://example.com/good", "summary": " ", "snippet": "Fallback"},
                ]
            },
            "Fallback",
        ),
    ],
    ids=("firecrawl", "tavily", "exa", "brave", "anysearch", "tinyfish", "parallel", "deepseek"),
)
async def test_search_adapters_keep_valid_hits_when_presentation_fields_are_malformed(
    factory: AdapterFactory,
    payload: object,
    expected_snippet: str,
) -> None:
    adapter = factory(RecordingJsonExecutor([payload]))

    hits = await adapter.search("query")

    assert len(hits) == 1
    assert hits[0].url == "https://example.com/good"
    assert hits[0].title == ""
    assert hits[0].snippet == expected_snippet


async def test_linkup_skips_only_isolated_malformed_search_results() -> None:
    adapter = LinkupSearch(
        name="linkup",
        api_url="https://linkup.example.test",
        secret=SecretValue("x"),
        http_executor=RecordingJsonExecutor(
            [
                {
                    "results": [
                        None,
                        {
                            "url": {},
                            "name": "Bad URL",
                            "content": "Bad URL",
                        },
                        {
                            "url": "https://example.com/bad-name",
                            "name": 1,
                            "content": "Bad name",
                        },
                        {
                            "url": "https://example.com/bad-content",
                            "name": "Bad content",
                            "content": [],
                        },
                        {
                            "url": "https://example.com/good",
                            "name": "Good",
                            "content": "Useful snippet",
                        },
                    ]
                }
            ]
        ),
    )

    hits = await adapter.search("query", effective_options=linkup_search_options())

    assert hits == [
        KeywordSearchHit(
            url="https://example.com/good",
            title="Good",
            snippet="Useful snippet",
        )
    ]


async def _search_with_defaults(adapter: _SearchAdapter) -> list[KeywordSearchHit]:
    options = linkup_search_options() if isinstance(adapter, LinkupSearch) else None
    return await adapter.search("query", effective_options=options)


def _linkup(executor: JsonRequester) -> _SearchAdapter:
    return LinkupSearch(
        name="linkup",
        api_url="https://linkup.example.test",
        secret=SecretValue("x"),
        http_executor=executor,
    )


def _brightdata(executor: HttpRequester) -> _SearchAdapter:
    return BrightDataSearch(
        name="brightdata",
        api_url="https://bright.example.test",
        search_zone="search-zone",
        fetch_zone="fetch-zone",
        secret=SecretValue("x"),
        http_executor=executor,
    )


def _scrape_do(executor: HttpRequester) -> _SearchAdapter:
    return ScrapeDoGoogleSearch(
        name="scrape_do",
        api_url="https://scrape-do.example.test",
        secret=SecretValue("x"),
        http_executor=executor,
    )


def _decodo(executor: HttpRequester) -> _SearchAdapter:
    return DecodoSearch(
        name="decodo",
        api_url="https://decodo.example.test",
        secret=SecretValue("x"),
        http_executor=executor,
    )


def _zenrows(executor: HttpRequester) -> _SearchAdapter:
    return ZenRowsSearch(
        name="zenrows",
        api_url="https://zenrows.example.test",
        secret=SecretValue("x"),
        http_executor=executor,
    )


def _scrapingdog(executor: HttpRequester) -> _SearchAdapter:
    return ScrapingDogGoogle(
        name="scrapingdog",
        api_url="https://scrapingdog.example.test",
        secret=SecretValue("x"),
        http_executor=executor,
    )


def _scrapegraphai(executor: JsonRequester) -> _SearchAdapter:
    return ScrapeGraphAISearch(
        name="scrapegraphai",
        api_url="https://scrapegraph.example.test",
        secret=SecretValue("x"),
        http_executor=executor,
    )


def _scraperapi(executor: HttpRequester) -> _SearchAdapter:
    return ScraperAPIGoogleSearch(
        name="scraperapi",
        api_url="https://scraperapi.example.test",
        secret=SecretValue("x"),
        http_executor=executor,
    )


def _serpapi(executor: HttpRequester) -> _SearchAdapter:
    return SerpApiAdapter(
        name="serpapi",
        api_url="https://serpapi.example.test",
        secret=SecretValue("x"),
        http_executor=executor,
    )


def _zenrows_payload(results: list[object]) -> dict[str, object]:
    return {"parsed": {"organic_results": results}}


def _decodo_payload(results: list[object]) -> object:
    return {"status": "done", "search_results": results}


@pytest.mark.parametrize(
    ("factory", "payload"),
    [
        (
            _brightdata,
            {
                "organic": [
                    {"link": "https://example.com/a", "title": "A"},
                    None,
                    {"link": 1},
                    {"link": "https://example.com/bad", "title": []},
                    {"link": "https://example.com/b", "title": "B"},
                ]
            },
        ),
        (
            _scrape_do,
            {
                "organic_results": [
                    {"link": "https://example.com/a", "title": "A"},
                    None,
                    {"link": 1},
                    {"link": "https://example.com/bad", "snippet": []},
                    {"link": "https://example.com/b", "title": "B"},
                ]
            },
        ),
        (
            _decodo,
            _decodo_payload(
                [
                    {"link": "https://example.com/a", "title": "A"},
                    None,
                    {"link": 1},
                    {"link": "https://example.com/bad", "description": []},
                    {"link": "https://example.com/b", "title": "B"},
                ]
            ),
        ),
        (
            _zenrows,
            _zenrows_payload(
                [
                    {"url": "https://example.com/a", "title": "A"},
                    None,
                    {"url": 1},
                    {"url": "https://example.com/bad", "snippet": []},
                    {"url": "https://example.com/b", "title": "B"},
                ]
            ),
        ),
        (
            _scrapingdog,
            {
                "organic_results": [
                    {"link": "https://example.com/a", "title": "A"},
                    None,
                    {"link": 1},
                    {"link": "https://example.com/bad", "title": []},
                    {"link": "https://example.com/b", "title": "B"},
                ]
            },
        ),
        (
            _scrapegraphai,
            {
                "results": [
                    {"url": "https://example.com/a", "title": "A"},
                    None,
                    {"url": 1},
                    {"url": "https://example.com/bad", "content": []},
                    {"url": "https://example.com/b", "title": "B"},
                ]
            },
        ),
        (
            _scraperapi,
            {
                "organic_results": [
                    {"link": "https://example.com/a", "title": "A"},
                    None,
                    {"link": 1},
                    {"link": "https://example.com/bad", "snippet": []},
                    {"link": "https://example.com/b", "title": "B"},
                ]
            },
        ),
        (
            _serpapi,
            {
                "organic_results": [
                    {"link": "https://example.com/a", "title": "A"},
                    None,
                    {"link": 1},
                    {"link": "https://example.com/bad", "title": []},
                    {"link": "https://example.com/b", "title": "B"},
                ]
            },
        ),
        (
            _deepseek,
            {
                "results": [
                    {"url": "https://example.com/a", "title": "A"},
                    None,
                    {"url": 1},
                    {"url": "https://example.com/bad", "content": []},
                    {"url": "https://example.com/b", "title": "B"},
                ]
            },
        ),
    ],
    ids=(
        "brightdata",
        "scrape_do",
        "decodo",
        "zenrows",
        "scrapingdog",
        "scrapegraphai",
        "scraperapi",
        "serpapi",
        "deepseek",
    ),
)
async def test_new_search_adapters_skip_only_isolated_malformed_results(
    factory: NewAdapterFactory,
    payload: object,
) -> None:
    executor = RecordingHttpExecutor(json_responses=[payload])
    hits = await factory(executor).search("query")

    assert [hit.url for hit in hits] == ["https://example.com/a", "https://example.com/b"]


@pytest.mark.parametrize(
    ("factory", "bad_payloads", "empty_payload"),
    [
        (
            _brightdata,
            [[], {}, {"organic": {}}, {"error": "RAW_VENDOR_DIAGNOSTIC"}],
            {"organic": []},
        ),
        (
            _scrape_do,
            [[], {}, {"organic_results": {}}, {"error": "RAW_VENDOR_DIAGNOSTIC"}],
            {"organic_results": []},
        ),
        (
            _decodo,
            [
                [],
                {},
                {"status": "done", "search_results": {}},
                {"status": "done"},
                {"status": "failed", "message": "RAW_VENDOR_DIAGNOSTIC"},
            ],
            _decodo_payload([]),
        ),
        (
            _zenrows,
            [
                [],
                {},
                {"parsed": {"organic_results": {}}},
                {"code": "AUTH004", "detail": "RAW_VENDOR_DIAGNOSTIC"},
            ],
            _zenrows_payload([]),
        ),
        (
            _scrapingdog,
            [[], {}, {"organic_results": {}}, {"error": "RAW_VENDOR_DIAGNOSTIC"}],
            {"organic_results": []},
        ),
        (
            _scrapegraphai,
            [[], {}, {"results": {}}, {"detail": "RAW_VENDOR_DIAGNOSTIC"}],
            {"results": []},
        ),
        (
            _scraperapi,
            [[], {}, {"organic_results": {}}, {"error": "RAW_VENDOR_DIAGNOSTIC"}],
            {"organic_results": []},
        ),
        (
            _serpapi,
            [[], {}, {"organic_results": {}}, {"error": "RAW_VENDOR_DIAGNOSTIC"}],
            {"organic_results": []},
        ),
        (
            _deepseek,
            [
                [],
                {},
                {"results": {}},
                {"error": {"message": "RAW_VENDOR_DIAGNOSTIC"}, "results": []},
                {"error": False, "results": []},
            ],
            {"results": []},
        ),
    ],
    ids=(
        "brightdata",
        "scrape_do",
        "decodo",
        "zenrows",
        "scrapingdog",
        "scrapegraphai",
        "scraperapi",
        "serpapi",
        "deepseek",
    ),
)
async def test_new_search_adapters_fail_malformed_top_level_but_allow_empty_results(
    factory: NewAdapterFactory,
    bad_payloads: list[object],
    empty_payload: object,
) -> None:
    for payload in bad_payloads:
        adapter = factory(RecordingHttpExecutor(json_responses=[payload]))
        with pytest.raises(ExecutionFailure) as caught:
            await adapter.search("query")
        assert "RAW_VENDOR_DIAGNOSTIC" not in caught.value.message

    adapter = factory(RecordingHttpExecutor(json_responses=[empty_payload]))
    assert await adapter.search("query") == []


@pytest.mark.parametrize(
    "factory", [_scrape_do, _scrapingdog, _serpapi], ids=["scrape_do", "scrapingdog", "serpapi"]
)
@pytest.mark.parametrize(
    ("candidates", "expected_urls", "rejections"),
    [
        (
            [
                {"link": "https://example.com/good", "title": "Good"},
                None,
                {},
                {"link": None},
                {"link": "  "},
                {"link": 1},
                {"link": "https://example.com/bad", "title": []},
                {"link": "https://example.com/bad-snippet", "snippet": {}},
            ],
            ["https://example.com/good"],
            {"missing_url": 3, "invalid_record": 4},
        ),
        ([], [], {}),
        ([None, {}, {"link": ""}, {"link": 1}], [], {"missing_url": 2, "invalid_record": 2}),
    ],
    ids=["mixed", "empty", "all-invalid"],
)
async def test_serp_adapters_report_rejected_candidate_counts(
    factory: Callable[[HttpRequester], _SearchAdapter],
    candidates: list[object],
    expected_urls: list[str],
    rejections: dict[str, int],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"organic_results": candidates})
        )
    ) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="serp")
        adapter = factory(executor)
        hits = await adapter.search("query")
    assert [hit.url for hit in hits] == expected_urls
    summaries = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_candidates_summary"
    ]
    assert len(summaries) == 1
    assert summaries[0] == {
        "provider": factory.__name__.removeprefix("_"),
        "stage": "search",
        "phase": "adapter",
        "received": len(candidates),
        "accepted": len(expected_urls),
        "rejected": sum(rejections.values()),
        "rejection_counts": rejections,
        "rewritten": 0,
        "processed": len(candidates),
        "unprocessed": 0,
    }


@pytest.mark.parametrize(
    "factory", [_scrape_do, _scrapingdog, _serpapi], ids=["scrape_do", "scrapingdog", "serpapi"]
)
@pytest.mark.parametrize(
    "error",
    [
        "Vendor quota exhausted",
        {"code": 429, "message": "Vendor quota exhausted", "body": "PRIVATE_ERROR_BODY"},
    ],
    ids=["string", "explicit-children"],
)
async def test_serp_adapters_report_only_selected_top_level_error(
    factory: Callable[[HttpRequester], _SearchAdapter], error: object
) -> None:
    logger, stream = structured_test_logger("test.serp.selected_error")
    payload = {
        "error": error,
        "organic_results": [{"message": "PRIVATE_CANDIDATE_BODY"}],
        "body": {"message": "PRIVATE_RESPONSE_BODY"},
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    ) as client:
        executor = HttpExecutor(
            client, RetryPolicy(1, 0, 0, 5), provider_name="serp", logger=logger
        )
        with pytest.raises(ExecutionFailure) as caught:
            await factory(executor).search("query")
    assert caught.value.message == (
        factory.__name__.removeprefix("_") + "/search: provider reported failure"
    )
    assert "upstream_message" in caught.value.diagnostics
    rendered = stream.getvalue()
    assert rendered.count("event=provider_response_diagnostic") == 1
    assert "semantic_result=error" in rendered
    assert "Vendor quota exhausted" in rendered
    assert "PRIVATE_" not in without_debug_body_previews(rendered)


@pytest.mark.parametrize(
    "factory", [_scrape_do, _scrapingdog, _serpapi], ids=["scrape_do", "scrapingdog", "serpapi"]
)
@pytest.mark.parametrize(
    ("payload", "expected_category", "expected_semantic"),
    [
        ([], "invalid_envelope", "unknown"),
        ({}, "invalid_envelope", "unknown"),
        ({"organic_results": {"message": "PRIVATE_RESULTS"}}, "invalid_envelope", "unknown"),
    ],
    ids=["root", "missing-results", "invalid-results"],
)
async def test_serp_adapters_classify_malformed_envelopes(
    factory: Callable[[HttpRequester], _SearchAdapter],
    payload: object,
    expected_category: str,
    expected_semantic: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    ) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="serp")
        with pytest.raises(ExecutionFailure):
            await factory(executor).search("query")
    diagnostics = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_response_diagnostic"
    ]
    assert len(diagnostics) == 1
    assert diagnostics[0]["category"] == expected_category
    assert diagnostics[0]["semantic_result"] == expected_semantic
    assert "upstream_message" not in diagnostics[0]
    assert not any(
        getattr(record, "gateway_event", None) == "provider_candidates_summary"
        for record in caplog.records
    )


@pytest.mark.parametrize(
    "factory", [_scrape_do, _scrapingdog, _serpapi], ids=["scrape_do", "scrapingdog", "serpapi"]
)
async def test_serp_adapters_keep_urls_and_ignore_candidate_error_text(
    factory: Callable[[HttpRequester], _SearchAdapter],
) -> None:
    logger, stream = structured_test_logger("test.serp.success")
    url = "https://www.google.com/goto?url=https%3A%2F%2Fexample.com%2Fpage"
    payload = {
        "error": None,
        "organic_results": [
            {
                "link": url,
                "title": "Title",
                "snippet": "Snippet",
                "error": "PRIVATE_CANDIDATE_ERROR",
                "message": "PRIVATE_CANDIDATE_MESSAGE",
            }
        ],
        "body": {"error": "PRIVATE_RESPONSE_BODY"},
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    ) as client:
        executor = HttpExecutor(
            client, RetryPolicy(1, 0, 0, 5), provider_name="serp", logger=logger
        )
        assert await factory(executor).search("query") == [
            KeywordSearchHit(url, "Title", "Snippet")
        ]
    rendered = stream.getvalue()
    assert rendered.count("event=provider_response_diagnostic") == 1
    assert "semantic_result=success" in rendered
    assert "PRIVATE_" not in without_debug_body_previews(rendered)
    assert "upstream_message" not in rendered


@pytest.mark.parametrize(
    "factory", [_scrape_do, _scrapingdog, _serpapi], ids=["scrape_do", "scrapingdog", "serpapi"]
)
async def test_serp_adapters_classify_decode_without_logging_body(
    factory: Callable[[HttpRequester], _SearchAdapter],
) -> None:
    logger, stream = structured_test_logger("test.serp.decode")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, text="PRIVATE_INVALID_JSON")
        )
    ) as client:
        executor = HttpExecutor(
            client, RetryPolicy(1, 0, 0, 5), provider_name="serp", logger=logger
        )
        with pytest.raises(ExecutionFailure, match="response was not valid JSON"):
            await factory(executor).search("query")
    rendered = stream.getvalue()
    assert rendered.count("event=provider_response_diagnostic") == 1
    assert "category=decode" in rendered
    assert "PRIVATE_" not in without_debug_body_previews(rendered)


@pytest.mark.parametrize(
    ("factory", "envelope"),
    [
        (_anysearch, lambda results: {"code": 0, "data": {"results": results}}),
        (_brave, lambda results: {"web": {"results": results}}),
        (_linkup, lambda results: {"results": results}),
        (_scrapegraphai, lambda results: {"results": results}),
        (_deepseek, lambda results: {"results": results}),
    ],
    ids=["anysearch", "brave", "linkup", "scrapegraphai", "deepseek"],
)
@pytest.mark.parametrize(
    ("candidates", "rejections"),
    [
        (
            [
                {"url": "https://example.com/good", "name": "Good", "content": "PRIVATE_CONTENT"},
                None,
                {},
                {"url": None},
                {"url": " "},
                {"url": 1},
                {"url": "https://example.com/bad", "title": []},
            ],
            {"missing_url": 3, "invalid_record": 3},
        ),
        ([], {}),
        ([None, {}, {"url": ""}, {"url": 1}], {"missing_url": 2, "invalid_record": 2}),
    ],
    ids=["mixed", "empty", "all-invalid"],
)
async def test_json_search_adapters_report_response_and_candidate_diagnostics(
    factory: Callable[[HttpRequester], _SearchAdapter],
    envelope: Callable[[list[object]], object],
    candidates: list[object],
    rejections: dict[str, int],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=envelope(candidates))
        )
    ) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="json")
        hits = await _search_with_defaults(factory(executor))
    accepted = len(candidates) - sum(rejections.values())
    assert len(hits) == accepted
    diagnostics = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_response_diagnostic"
    ]
    assert len(diagnostics) == 1
    assert diagnostics[0]["semantic_result"] == "success"
    summaries = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_candidates_summary"
    ]
    assert summaries == [
        {
            "provider": factory.__name__.removeprefix("_"),
            "stage": "search",
            "phase": "adapter",
            "received": len(candidates),
            "accepted": accepted,
            "rejected": sum(rejections.values()),
            "rejection_counts": rejections,
            "rewritten": 0,
            "processed": len(candidates),
            "unprocessed": 0,
        }
    ]


@pytest.mark.parametrize(
    ("factory", "envelope"),
    [
        (_anysearch, lambda results: {"code": 0, "data": {"results": results}}),
        (_brave, lambda results: {"web": {"results": results}}),
        (_linkup, lambda results: {"results": results}),
        (_scrapegraphai, lambda results: {"results": results}),
        (_deepseek, lambda results: {"results": results}),
    ],
    ids=["anysearch", "brave", "linkup", "scrapegraphai", "deepseek"],
)
@pytest.mark.parametrize("mode", ["success", "invalid-envelope", "decode"])
async def test_json_search_diagnostics_never_log_candidate_or_response_body(
    factory: Callable[[HttpRequester], _SearchAdapter],
    envelope: Callable[[list[object]], object],
    mode: str,
) -> None:
    logger, stream = structured_test_logger("test.json_search.privacy")
    url = "https://www.google.com/goto?url=https%3A%2F%2Fexample.com"
    candidate = {
        "url": url,
        "name": "Title",
        "title": "Title",
        "content": "PRIVATE_CONTENT",
        "snippet": "PRIVATE_SNIPPET",
        "description": "PRIVATE_DESCRIPTION",
        "error": "PRIVATE_ERROR",
        "message": "PRIVATE_MESSAGE",
    }
    payload = envelope([candidate]) if mode == "success" else []
    response = (
        httpx.Response(200, text="PRIVATE_INVALID_JSON")
        if mode == "decode"
        else httpx.Response(200, json=payload)
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as client:
        executor = HttpExecutor(
            client, RetryPolicy(1, 0, 0, 5), provider_name="json", logger=logger
        )
        if mode == "success":
            hits = await _search_with_defaults(factory(executor))
            assert [hit.url for hit in hits] == [url]
        else:
            with pytest.raises(ExecutionFailure):
                await _search_with_defaults(factory(executor))
    rendered = stream.getvalue()
    assert rendered.count("event=provider_response_diagnostic") == 1
    assert "PRIVATE_" not in without_debug_body_previews(rendered)
    assert "upstream_message" not in rendered
    assert "upstream_code" not in rendered
    if mode == "success":
        assert "semantic_result=success" in rendered
    else:
        assert f"category={'decode' if mode == 'decode' else 'invalid_envelope'}" in rendered


@pytest.mark.parametrize(
    ("factory", "provider", "body_fields", "expected_snippet", "expected_raw", "expected_content"),
    [
        (
            _tavily,
            "tavily",
            {"content": "PRIVATE_TAVILY_CONTENT error=body", "raw_content": "PRIVATE_TAVILY_RAW"},
            "PRIVATE_TAVILY_CONTENT error=body",
            "PRIVATE_TAVILY_RAW",
            "",
        ),
        (
            _exa,
            "exa",
            {"text": "PRIVATE_EXA_TEXT error=body", "highlights": ["PRIVATE_EXA_HIGHLIGHT"]},
            "PRIVATE_EXA_HIGHLIGHT",
            "PRIVATE_EXA_TEXT error=body",
            "PRIVATE_EXA_TEXT error=body",
        ),
        (
            _firecrawl,
            "firecrawl",
            {"markdown": "PRIVATE_FIRE_MARKDOWN error=body", "rawHtml": "PRIVATE_FIRE_RAW"},
            "Firecrawl snippet",
            "",
            "",
        ),
    ],
    ids=["tavily", "exa", "firecrawl"],
)
@pytest.mark.parametrize("candidate_mode", ["mixed", "empty", "all-invalid"])
async def test_content_search_adapters_report_counts_without_logging_bodies(
    factory: Callable[[JsonRequester], _SearchAdapter],
    provider: str,
    body_fields: dict[str, object],
    expected_snippet: str,
    expected_raw: str,
    expected_content: str,
    candidate_mode: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    fixture = Path(__file__).parents[2] / "fixtures/providers" / provider / "search.json"
    payload = json.loads(fixture.read_text(encoding="utf-8"))
    results = payload["data"]["web"] if provider == "firecrawl" else payload["results"]
    results[0].update(body_fields)
    results[0]["error"] = {"message": "PRIVATE_CANDIDATE_ERROR"}
    results.extend([{}, {"url": "https://example.com/bad", "title": []}, None])
    if candidate_mode == "empty":
        results.clear()
    elif candidate_mode == "all-invalid":
        results.pop(0)
    response = httpx.Response(200, json=payload)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name=provider)
        hits = await factory(executor).search("query")
    accepted = 1 if candidate_mode == "mixed" else 0
    rejections = {} if candidate_mode == "empty" else {"missing_url": 1, "invalid_record": 2}
    assert len(hits) == accepted
    if hits:
        assert hits[0].url == results[0]["url"]
        assert hits[0].snippet == expected_snippet
        assert hits[0].raw_content == expected_raw
        assert hits[0].content == expected_content
    summaries = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_candidates_summary"
    ]
    assert summaries == [
        {
            "provider": provider,
            "stage": "search",
            "phase": "adapter",
            "received": len(results),
            "accepted": accepted,
            "rejected": sum(rejections.values()),
            "rejection_counts": rejections,
            "rewritten": 0,
            "processed": len(results),
            "unprocessed": 0,
        }
    ]
    diagnostics = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_response_diagnostic"
    ]
    assert len(diagnostics) == 1
    assert diagnostics[0]["semantic_result"] == "success"
    assert diagnostics[0]["response_bytes"] == len(response.content)
    formatter = KeyValueFormatter(SecretRedactor())
    rendered = "\n".join(formatter.format(record) for record in caplog.records)
    assert "PRIVATE_" not in rendered
    assert "upstream_message" not in rendered


@pytest.mark.parametrize("factory", [_tavily, _exa], ids=["tavily", "exa"])
async def test_content_search_adapters_observe_only_explicit_api_errors(
    factory: Callable[[JsonRequester], _SearchAdapter],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    payload = {
        "error": {"code": "quota", "message": "quota exhausted", "content": "PRIVATE_ERROR_BODY"},
        "results": [],
        "content": {"error": "PRIVATE_BODY_ERROR"},
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    ) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="content")
        assert await factory(executor).search("query") == []
    diagnostics = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_response_diagnostic"
    ]
    assert len(diagnostics) == 1
    assert diagnostics[0]["semantic_result"] == "error"
    formatter = KeyValueFormatter(SecretRedactor())
    rendered = "\n".join(formatter.format(record) for record in caplog.records)
    assert "upstream_code=quota" in rendered
    assert 'upstream_message="quota exhausted"' in rendered
    assert "PRIVATE_" not in rendered


@pytest.mark.parametrize("factory", [_tavily, _exa, _firecrawl], ids=["tavily", "exa", "firecrawl"])
@pytest.mark.parametrize("mode", ["invalid-envelope", "decode"])
async def test_content_search_adapters_classify_invalid_responses_without_logging_body(
    factory: Callable[[JsonRequester], _SearchAdapter],
    mode: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    response = (
        httpx.Response(200, text="PRIVATE_INVALID_JSON")
        if mode == "decode"
        else httpx.Response(200, json=["PRIVATE_INVALID_ENVELOPE"])
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="content")
        with pytest.raises(ExecutionFailure):
            await factory(executor).search("query")
    diagnostics = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_response_diagnostic"
    ]
    assert len(diagnostics) == 1
    assert diagnostics[0]["category"] == ("decode" if mode == "decode" else "invalid_envelope")
    formatter = KeyValueFormatter(SecretRedactor())
    rendered = "\n".join(formatter.format(record) for record in caplog.records)
    assert "PRIVATE_" not in rendered
    assert "upstream_message" not in rendered
    assert "event=provider_candidates_summary" not in rendered


@pytest.mark.parametrize(
    ("factory", "provider"),
    [(_parallel, "parallel"), (_tinyfish, "tinyfish"), (_decodo, "decodo"), (_zenrows, "zenrows")],
    ids=["parallel", "tinyfish", "decodo", "zenrows"],
)
@pytest.mark.parametrize("mode", ["mixed", "empty", "all-invalid"])
async def test_nested_search_adapters_report_candidate_diagnostics(
    factory: Callable[[HttpRequester], _SearchAdapter],
    provider: str,
    mode: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    candidates: list[object] = [
        {
            "url": "https://www.google.com/goto?url=https%3A%2F%2Fexample.com",
            "link": "https://www.google.com/goto?url=https%3A%2F%2Fexample.com",
            "title": "Title",
            "excerpts": ["PRIVATE_EXCERPT"],
            "snippet": "PRIVATE_SNIPPET",
            "description": "PRIVATE_DESCRIPTION",
            "error": {"message": "PRIVATE_CANDIDATE_ERROR"},
        },
        None,
        {},
        {
            "url": "https://example.com/bad",
            "link": "https://example.com/bad",
            "excerpts": [1],
            "snippet": [],
            "description": [],
        },
    ]
    if mode == "empty":
        candidates.clear()
    elif mode == "all-invalid":
        candidates.pop(0)
    payload: object = {"results": candidates}
    if provider == "zenrows":
        payload = _zenrows_payload(candidates)
    elif provider == "decodo":
        payload = _decodo_payload(candidates)
    response = httpx.Response(200, json=payload)
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name=provider)
        hits = await factory(executor).search("PRIVATE_QUERY")
    if provider == "tinyfish":
        assert requests[0].url.params["query"] == "PRIVATE_QUERY"
    accepted = int(mode == "mixed")
    assert len(hits) == accepted
    if hits:
        assert hits[0].url == "https://www.google.com/goto?url=https%3A%2F%2Fexample.com"
        assert (
            hits[0].snippet
            == {
                "parallel": "PRIVATE_EXCERPT",
                "tinyfish": "PRIVATE_SNIPPET",
                "decodo": "PRIVATE_DESCRIPTION",
                "zenrows": "PRIVATE_SNIPPET",
            }[provider]
        )
    summaries = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_candidates_summary"
    ]
    assert summaries == [
        {
            "provider": provider,
            "stage": "search",
            "phase": "adapter",
            "received": len(candidates),
            "accepted": accepted,
            "rejected": len(candidates) - accepted,
            "rejection_counts": {} if mode == "empty" else {"invalid_record": 2, "missing_url": 1},
            "rewritten": 0,
            "processed": len(candidates),
            "unprocessed": 0,
        }
    ]
    diagnostics = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_response_diagnostic"
    ]
    assert len(diagnostics) == 1
    assert diagnostics[0]["semantic_result"] == "success"
    assert diagnostics[0]["response_bytes"] == len(response.content)
    if provider in {"zenrows", "decodo"}:
        assert len(requests) == 1
        assert diagnostics[0]["provider"] == provider
        assert diagnostics[0]["stage"] == "search"
        assert diagnostics[0]["http_status"] == 200
        assert diagnostics[0]["response_kind"] == "object"
        assert diagnostics[0]["content_type"] == "application/json"
        expected_path = "/v1/" if provider == "zenrows" else "/v1/search"
        assert diagnostics[0]["endpoint"] == f"https://{provider}.example.test{expected_path}"
    if provider == "tinyfish":
        assert diagnostics[0]["endpoint"] == "https://search.tiny.example.test"
    if provider == "decodo":
        assert diagnostics[0]["upstream_status"].text == "done"
    formatter = KeyValueFormatter(SecretRedactor())
    assert "PRIVATE_" not in "\n".join(
        formatter.format(record) for record in caplog.records if hasattr(record, "gateway_event")
    )


@pytest.mark.parametrize(
    ("factory", "envelope"),
    [
        (_firecrawl, lambda results: {"success": True, "data": {"web": results}}),
        (_tavily, lambda results: {"results": results}),
        (_exa, lambda results: {"results": results}),
        (_brave, lambda results: {"web": {"results": results}}),
        (_anysearch, lambda results: {"code": 0, "data": {"results": results}}),
        (_tinyfish, lambda results: {"results": results}),
        (_parallel, lambda results: {"results": results}),
        (_linkup, lambda results: {"results": results}),
        (_brightdata, lambda results: {"organic": results}),
        (_scrape_do, lambda results: {"organic_results": results}),
        (_decodo, _decodo_payload),
        (_zenrows, _zenrows_payload),
        (_scrapingdog, lambda results: {"organic_results": results}),
        (_scrapegraphai, lambda results: {"results": results}),
        (_scraperapi, lambda results: {"organic_results": results}),
        (_serpapi, lambda results: {"organic_results": results}),
        (_deepseek, lambda results: {"results": results}),
    ],
    ids=[
        "firecrawl",
        "tavily",
        "exa",
        "brave",
        "anysearch",
        "tinyfish",
        "parallel",
        "linkup",
        "brightdata",
        "scrape_do",
        "decodo",
        "zenrows",
        "scrapingdog",
        "scrapegraphai",
        "scraperapi",
        "serpapi",
        "deepseek",
    ],
)
async def test_all_keyword_search_adapters_execute_candidate_count_contract(
    factory: Callable[[HttpRequester], _SearchAdapter],
    envelope: Callable[[list[object]], object],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    candidates: list[object] = [
        {
            "url": "https://example.com/good",
            "link": "https://example.com/good",
            "title": "Title",
            "name": "Title",
            "content": "Snippet",
            "excerpts": ["Snippet"],
        },
        None,
        {},
        {
            "url": "https://example.com/bad",
            "link": "https://example.com/bad",
            "title": [],
            "name": [],
            "excerpts": [1],
        },
    ]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=envelope(candidates)),
        )
    ) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="all")
        hits = await _search_with_defaults(factory(executor))
    assert [hit.url for hit in hits] == ["https://example.com/good"]
    summaries = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_candidates_summary"
    ]
    assert summaries == [
        {
            "provider": factory.__name__.removeprefix("_"),
            "stage": "search",
            "phase": "adapter",
            "received": 4,
            "accepted": 1,
            "rejected": 3,
            "rejection_counts": {"invalid_record": 2, "missing_url": 1},
            "rewritten": 0,
            "processed": 4,
            "unprocessed": 0,
        }
    ]


@pytest.mark.parametrize(
    "factory",
    [_parallel, _tinyfish, _decodo, _zenrows],
    ids=["parallel", "tinyfish", "decodo", "zenrows"],
)
@pytest.mark.parametrize("mode", ["root", "missing-results", "invalid-results", "decode"])
async def test_nested_search_adapters_classify_malformed_responses_without_logging_body(
    factory: Callable[[HttpRequester], _SearchAdapter],
    mode: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    payload: object = (
        []
        if mode == "root"
        else {}
        if mode == "missing-results"
        else {
            "results": {"message": "PRIVATE_RESPONSE_BODY"},
        }
    )
    if factory is _zenrows and mode == "invalid-results":
        payload = {"parsed": {"organic_results": {"message": "PRIVATE_RESPONSE_BODY"}}}
    if factory is _decodo and mode == "invalid-results":
        payload = {"status": "done", "search_results": {"message": "PRIVATE_RESPONSE_BODY"}}
    response = (
        httpx.Response(200, text="PRIVATE_INVALID_JSON")
        if mode == "decode"
        else httpx.Response(200, json=payload)
    )
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        executor = HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="nested")
        with pytest.raises(ExecutionFailure) as caught:
            await factory(executor).search("PRIVATE_QUERY")
    assert len(requests) == 1
    if factory in (_zenrows, _decodo):
        if mode == "decode":
            assert isinstance(caught.value, ProtocolFailure)
            assert caught.value.code is ErrorCode.PROTOCOL_ERROR
            assert caught.value.diagnostics["category"] == "decode"
        else:
            assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
        assert "PRIVATE_" not in caught.value.message
    diagnostics = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_response_diagnostic"
    ]
    assert len(diagnostics) == 1
    assert diagnostics[0]["category"] == ("decode" if mode == "decode" else "invalid_envelope")
    assert diagnostics[0]["semantic_result"] == "unknown"
    if factory in (_zenrows, _decodo):
        assert diagnostics[0]["http_status"] == 200
        assert diagnostics[0]["response_bytes"] == len(response.content)
        assert diagnostics[0]["content_type"] == (
            "text/plain" if mode == "decode" else "application/json"
        )
    formatter = KeyValueFormatter(SecretRedactor())
    rendered = "\n".join(
        formatter.format(record) for record in caplog.records if hasattr(record, "gateway_event")
    )
    assert "PRIVATE_" not in rendered
    assert "upstream_message" not in rendered
    assert "provider_candidates_summary" not in rendered


@pytest.mark.parametrize("results_key", ["search_results", "organic"])
@pytest.mark.parametrize("mode", ["mixed", "empty", "all-invalid"])
async def test_decodo_search_skips_only_invalid_records(
    results_key: str, mode: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    invalid: list[object] = [
        None,
        {},
        {"link": None},
        {"link": "  "},
        {"link": []},
        {"link": 7},
        {"link": {}},
        {"link": "https://example.com/bad-title", "title": []},
        {"link": "https://example.com/bad-title-bool", "title": False},
        {"link": "https://example.com/bad-description", "description": {}},
        {"link": "https://example.com/bad-description-number", "description": 7},
        "PRIVATE_NON_OBJECT",
    ]
    candidates: list[object] = [
        {"link": "https://example.com/b", "title": "B", "description": "PRIVATE_DESCRIPTION_B"},
        *invalid,
        {"link": "https://example.com/missing-metadata"},
        {"link": "https://example.com/null-metadata", "title": None, "description": None},
        {"link": "https://example.com/a", "title": "A", "description": "PRIVATE_DESCRIPTION_A"},
    ]
    if mode == "empty":
        candidates = []
    elif mode == "all-invalid":
        candidates = invalid
    payload: dict[str, object] = {"status": "done", results_key: candidates}
    if results_key == "search_results":
        payload["organic"] = [{"link": "https://example.com/ignored", "title": "PRIVATE_ORGANIC"}]
    response = httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="decodo")
        hits = await _decodo(executor).search("PRIVATE_QUERY")

    expected = (
        [
            KeywordSearchHit("https://example.com/b", "B", "PRIVATE_DESCRIPTION_B"),
            KeywordSearchHit("https://example.com/missing-metadata"),
            KeywordSearchHit("https://example.com/null-metadata"),
            KeywordSearchHit("https://example.com/a", "A", "PRIVATE_DESCRIPTION_A"),
        ]
        if mode == "mixed"
        else []
    )
    assert hits == expected
    summaries = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_candidates_summary"
    ]
    assert summaries == [
        {
            "provider": "decodo",
            "stage": "search",
            "phase": "adapter",
            "received": len(candidates),
            "accepted": len(expected),
            "rejected": len(candidates) - len(expected),
            "rejection_counts": {} if mode == "empty" else {"invalid_record": 9, "missing_url": 3},
            "rewritten": 0,
            "processed": len(candidates),
            "unprocessed": 0,
        }
    ]
    diagnostic, _ = assert_safe_response_diagnostic(caplog, "success")
    assert diagnostic["response_bytes"] == len(response.content)
    assert getattr(diagnostic["upstream_status"], "text", None) == "done"
