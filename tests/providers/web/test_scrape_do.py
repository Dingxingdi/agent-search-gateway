from urllib.parse import parse_qs, urlparse

import pytest

from agent_search_gateway.contracts.results import KeywordSearchHit, URLFetchCandidate
from agent_search_gateway.errors import ExecutionFailure
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.native.scrape_do.google_search import ScrapeDoGoogleSearch
from agent_search_gateway.providers.native.scrape_do.scrape import ScrapeDoScrape
from agent_search_gateway.url_normalization import normalize_url
from tests.support.http import RecordingHttpExecutor


async def test_scrape_do_search_builds_minimal_google_plugin_request() -> None:
    executor = RecordingHttpExecutor(
        json_responses=[
            {
                "organic_results": [
                    {"link": "https://example.com/a", "title": "A", "snippet": "Snippet A"}
                ]
            }
        ]
    )
    adapter = ScrapeDoGoogleSearch(
        name="scrape_do",
        api_url="https://api.scrape.test/",
        secret=SecretValue("secret"),
        http_executor=executor,
    )

    assert await adapter.search("hello world & docs") == [
        KeywordSearchHit("https://example.com/a", "A", "Snippet A")
    ]
    request = executor.requests[0]
    assert request.method == "GET"
    assert request.stage == "search"
    parsed = urlparse(request.url)
    assert parsed._replace(query="").geturl() == "https://api.scrape.test/plugin/google/search"
    assert parse_qs(parsed.query) == {"token": ["secret"], "q": ["hello world & docs"]}
    assert request.headers is None
    assert request.json_body is None


async def test_scrape_do_fetch_requests_markdown_and_maps_text() -> None:
    executor = RecordingHttpExecutor(text_responses=["# page\nbody"])
    adapter = ScrapeDoScrape(
        name="scrape_do",
        api_url="https://api.scrape.test/",
        secret=SecretValue("secret"),
        http_executor=executor,
    )
    target = normalize_url("https://example.com/path?a=1&b=2")

    assert await adapter.fetch(target) == URLFetchCandidate("# page\nbody", "# page\nbody")
    request = executor.requests[0]
    assert request.method == "GET"
    assert request.stage == "fetch"
    parsed = urlparse(request.url)
    assert parsed._replace(query="").geturl() == "https://api.scrape.test"
    assert parse_qs(parsed.query) == {
        "token": ["secret"],
        "url": [str(target)],
        "output": ["markdown"],
    }
    assert request.headers is None
    assert request.json_body is None


@pytest.mark.parametrize("body", ["", " \n"])
async def test_scrape_do_fetch_rejects_empty_body(body: str) -> None:
    adapter = ScrapeDoScrape(
        name="scrape_do",
        api_url="https://api.scrape.test",
        secret=SecretValue("secret"),
        http_executor=RecordingHttpExecutor(text_responses=[body]),
    )
    with pytest.raises(ExecutionFailure, match="page body is empty"):
        await adapter.fetch(normalize_url("https://example.com"))


@pytest.mark.parametrize("api_url", ["", "   ", 1])
def test_scrape_do_requires_non_empty_api_url(api_url: object) -> None:
    with pytest.raises(TypeError):
        ScrapeDoGoogleSearch(
            name="scrape_do",
            api_url=api_url,  # type: ignore[arg-type]
            secret=SecretValue("secret"),
            http_executor=RecordingHttpExecutor(),
        )


@pytest.mark.parametrize(
    ("body", "status", "semantic"),
    [
        ("# PRIVATE_BODY\n<html>PRIVATE_HTML</html>", 200, "success"),
        (" \n\t", 200, "empty"),
        ("<html>PRIVATE_HTTP_ERROR</html>", 403, "error"),
    ],
)
async def test_fetch_reports_safe_response_diagnostics(
    caplog: pytest.LogCaptureFixture, body: str, status: int, semantic: str
) -> None:
    from tests.support.web_diagnostics import assert_text_fetch_diagnostics

    await assert_text_fetch_diagnostics(
        caplog,
        "scrape_do",
        lambda executor: ScrapeDoScrape(
            name="scrape_do",
            api_url="https://scrape_do.example.test",
            secret=SecretValue("PRIVATE_AUTH"),
            http_executor=executor,
        ),
        body,
        status,
        semantic,
    )


async def test_google_search_rejects_overridden_destination() -> None:
    from dataclasses import replace

    from agent_search_gateway.contracts.execution import KeywordSearchProvider
    from agent_search_gateway.contracts.options import OptionError, prepare_options
    from agent_search_gateway.providers.native.registry import builtin_definitions

    catalog = builtin_definitions()
    assert "scrape_do" in catalog
    binding = catalog["scrape_do"].endpoints["google_search"].bindings["web"]
    assert binding.policy is not None
    executor = RecordingHttpExecutor(json_responses=[{"organic_results": []}])
    member = binding.factory(
        name="scrape_do",
        api_url="https://api.scrape.test/base/?fixed=one&fixed=",
        secret=SecretValue("fixture"),
        http_executor=executor,
    )
    assert isinstance(member, KeywordSearchProvider)
    policy = replace(binding.policy, endpoint_query_keys=frozenset({"fixed"}))
    with pytest.raises(OptionError, match="Restricted"):
        prepare_options(policy, {}, {"token": "other"})
    for key in ("url", "targetUrl", "q", "playWithBrowser", "fixed"):
        with pytest.raises(OptionError, match="Protected"):
            prepare_options(policy, {}, {key: "https://other.test/"})
    assert executor.requests == []
    assert await member.search("雪 &+") == []
    [request] = executor.requests
    assert request.url == (
        "https://api.scrape.test/base/plugin/google/search?fixed=one&fixed="
        "&token=fixture&q=%E9%9B%AA+%26%2B"
    )
