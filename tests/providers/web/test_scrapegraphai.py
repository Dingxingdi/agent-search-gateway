import httpx
import pytest

from agent_search_gateway.contracts.results import KeywordSearchHit, URLFetchCandidate
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ExecutionFailure
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.scrapegraphai.scrape import ScrapeGraphAIScrape
from agent_search_gateway.providers.native.scrapegraphai.search import ScrapeGraphAISearch
from agent_search_gateway.url_normalization import normalize_url
from tests.support.http import RecordingJsonExecutor
from tests.support.logging import structured_test_logger, without_debug_body_previews


async def test_scrapegraphai_search_uses_v2_search_and_sgai_apikey() -> None:
    executor = RecordingJsonExecutor(
        [
            {
                "id": "search-id",
                "results": [
                    {
                        "url": "https://example.com/a",
                        "title": "A",
                        "content": "# Full page\nbody",
                    }
                ],
            }
        ]
    )
    adapter = ScrapeGraphAISearch(
        name="scrapegraphai",
        api_url="https://v2-api.scrapegraph.test/",
        secret=SecretValue("secret"),
        http_executor=executor,
    )

    assert await adapter.search("hello world") == [
        KeywordSearchHit(
            "https://example.com/a",
            "A",
            "",
            "# Full page\nbody",
            "# Full page\nbody",
        )
    ]
    request = executor.requests[0]
    assert request.method == "POST"
    assert request.url == "https://v2-api.scrapegraph.test/api/search"
    assert request.stage == "search"
    assert request.headers == {"SGAI-APIKEY": "secret"}
    assert request.json_body == {"query": "hello world"}


async def test_scrapegraphai_fetch_uses_v2_scrape_markdown() -> None:
    executor = RecordingJsonExecutor(
        [{"id": "scrape-id", "results": {"markdown": {"data": ["# page\nbody"]}}}]
    )
    adapter = ScrapeGraphAIScrape(
        name="scrapegraphai",
        api_url="https://v2-api.scrapegraph.test/",
        secret=SecretValue("secret"),
        http_executor=executor,
    )
    target = normalize_url("https://example.com/path?a=1&b=2")

    assert await adapter.fetch(target) == URLFetchCandidate("# page\nbody", "# page\nbody")
    request = executor.requests[0]
    assert request.method == "POST"
    assert request.url == "https://v2-api.scrapegraph.test/api/scrape"
    assert request.stage == "fetch"
    assert request.headers == {"SGAI-APIKEY": "secret"}
    assert request.json_body == {"url": str(target), "formats": [{"type": "markdown"}]}


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"results": {}},
        {"results": {"markdown": {}}},
        {"results": {"markdown": {"data": []}}},
        {"results": {"markdown": {"data": ["  "]}}},
        {"detail": "RAW_VENDOR_DIAGNOSTIC"},
    ],
)
async def test_scrapegraphai_fetch_rejects_missing_or_empty_markdown(payload: object) -> None:
    adapter = ScrapeGraphAIScrape(
        name="scrapegraphai",
        api_url="https://v2-api.scrapegraph.test",
        secret=SecretValue("secret"),
        http_executor=RecordingJsonExecutor([payload]),
    )
    with pytest.raises(ExecutionFailure) as caught:
        await adapter.fetch(normalize_url("https://example.com"))
    assert "RAW_VENDOR_DIAGNOSTIC" not in caught.value.message


@pytest.mark.parametrize("api_url", ["", "   ", 1])
def test_scrapegraphai_requires_non_empty_api_url(api_url: object) -> None:
    with pytest.raises(TypeError):
        ScrapeGraphAISearch(
            name="scrapegraphai",
            api_url=api_url,  # type: ignore[arg-type]
            secret=SecretValue("secret"),
            http_executor=RecordingJsonExecutor([]),
        )


@pytest.mark.parametrize(
    ("field", "error", "expected"),
    [
        ("error", "Vendor quota exhausted", "Vendor quota exhausted"),
        ("detail", "Vendor quota exhausted", "Vendor quota exhausted"),
        (
            "error",
            {"code": 429, "message": "Vendor quota exhausted", "body": "PRIVATE_BODY"},
            "Vendor quota exhausted",
        ),
        ("detail", {"message": "PRIVATE_NESTED_DETAIL", "detail": ["PRIVATE_LIST"]}, None),
        ("detail", ["PRIVATE_LIST"], None),
    ],
)
async def test_scrapegraphai_selects_only_known_error_fields(
    field: str,
    error: object,
    expected: str | None,
) -> None:
    logger, stream = structured_test_logger("test.scrapegraphai.failure")
    payload = {field: error, "results": [{"content": "PRIVATE_CONTENT"}]}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    ) as client:
        adapter = ScrapeGraphAISearch(
            name="scrapegraphai",
            api_url="https://scrapegraph.example.test",
            secret=SecretValue("x"),
            http_executor=HttpExecutor(
                client, RetryPolicy(1, 0, 0, 5), provider_name="scrapegraphai", logger=logger
            ),
        )
        with pytest.raises(ExecutionFailure) as caught:
            await adapter.search("query")
    assert caught.value.message == "scrapegraphai/search: provider reported failure"
    rendered = stream.getvalue()
    assert rendered.count("event=provider_response_diagnostic") == 1
    assert "semantic_result=error" in rendered
    assert "category=provider_response" in rendered
    if expected is not None:
        assert expected in rendered
        assert "upstream_message" in caught.value.diagnostics
    else:
        assert "upstream_message" not in rendered
        assert "upstream_code" not in rendered
    assert "PRIVATE_" not in without_debug_body_previews(rendered)


@pytest.mark.parametrize(
    ("payload", "message", "semantic"),
    [
        (
            {
                "error": {
                    "code": "blocked",
                    "message": "target blocked",
                    "body": "PRIVATE_ERROR_BODY",
                },
                "results": {"markdown": {"data": ["PRIVATE_BODY"]}},
            },
            "provider reported failure",
            "error",
        ),
        (
            {"results": {"markdown": {"data": ["PRIVATE_BODY"], "error": "PRIVATE_CONTENT_ERROR"}}},
            None,
            "success",
        ),
        ({"results": {"markdown": {"data": []}}}, "page body is empty", "empty"),
        (
            {"results": {"markdown": {"data": ["", "PRIVATE_LATER_BODY"]}}},
            "results.markdown.data[0] must be non-empty",
            "empty",
        ),
    ],
)
async def test_fetch_reports_safe_response_diagnostics(
    caplog: pytest.LogCaptureFixture, payload: object, message: str | None, semantic: str
) -> None:
    from tests.support.web_diagnostics import assert_json_fetch_diagnostics

    await assert_json_fetch_diagnostics(
        caplog,
        "scrapegraphai",
        lambda executor: ScrapeGraphAIScrape(
            name="scrapegraphai",
            api_url="https://scrapegraphai.example.test",
            secret=SecretValue("PRIVATE_AUTH"),
            http_executor=executor,
        ),
        payload,
        message,
        semantic,
    )
