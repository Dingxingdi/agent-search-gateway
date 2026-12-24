from urllib.parse import parse_qs, urlparse

import pytest

from agent_search_gateway.contracts.results import KeywordSearchHit, URLFetchCandidate
from agent_search_gateway.errors import ExecutionFailure
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.native.scrapingdog.google import ScrapingDogGoogle
from agent_search_gateway.providers.native.scrapingdog.scrape import ScrapingDogScrape
from agent_search_gateway.url_normalization import normalize_url
from tests.support.http import RecordingHttpExecutor


async def test_scrapingdog_search_uses_google_endpoint_and_minimal_query() -> None:
    executor = RecordingHttpExecutor(
        json_responses=[
            {
                "organic_results": [
                    {"link": "https://example.com/a", "title": "A", "snippet": "Snippet A"}
                ]
            }
        ]
    )
    adapter = ScrapingDogGoogle(
        name="scrapingdog",
        api_url="https://api.scrapingdog.test/",
        secret=SecretValue("secret"),
        http_executor=executor,
    )

    assert await adapter.search("hello world & docs") == [
        KeywordSearchHit("https://example.com/a", "A", "Snippet A")
    ]
    request = executor.requests[0]
    parsed = urlparse(request.url)
    assert request.method == "GET"
    assert request.stage == "search"
    assert parsed._replace(query="").geturl() == "https://api.scrapingdog.test/google"
    assert parse_qs(parsed.query) == {"api_key": ["secret"], "query": ["hello world & docs"]}


async def test_scrapingdog_fetch_uses_scrape_endpoint_and_maps_page_text() -> None:
    executor = RecordingHttpExecutor(text_responses=["<html>page</html>"])
    adapter = ScrapingDogScrape(
        name="scrapingdog",
        api_url="https://api.scrapingdog.test/",
        secret=SecretValue("secret"),
        http_executor=executor,
    )
    target = normalize_url("https://example.com/path?a=1&b=2")

    assert await adapter.fetch(target) == URLFetchCandidate(
        "<html>page</html>", "<html>page</html>"
    )
    request = executor.requests[0]
    parsed = urlparse(request.url)
    assert request.method == "GET"
    assert request.stage == "fetch"
    assert parsed._replace(query="").geturl() == "https://api.scrapingdog.test/scrape"
    assert parse_qs(parsed.query) == {"api_key": ["secret"], "url": [str(target)]}


@pytest.mark.parametrize("body", ["", " \n"])
async def test_scrapingdog_fetch_rejects_empty_body(body: str) -> None:
    adapter = ScrapingDogScrape(
        name="scrapingdog",
        api_url="https://api.scrapingdog.test",
        secret=SecretValue("secret"),
        http_executor=RecordingHttpExecutor(text_responses=[body]),
    )
    with pytest.raises(ExecutionFailure, match="page body is empty"):
        await adapter.fetch(normalize_url("https://example.com"))


@pytest.mark.parametrize("api_url", ["", "   ", 1])
def test_scrapingdog_requires_non_empty_api_url(api_url: object) -> None:
    with pytest.raises(TypeError):
        ScrapingDogGoogle(
            name="scrapingdog",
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
        "scrapingdog",
        lambda executor: ScrapingDogScrape(
            name="scrapingdog",
            api_url="https://scrapingdog.example.test",
            secret=SecretValue("PRIVATE_AUTH"),
            http_executor=executor,
        ),
        body,
        status,
        semantic,
    )
