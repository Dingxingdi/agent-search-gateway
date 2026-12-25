import json
from pathlib import Path

import pytest

from agent_search_gateway.contracts.results import KeywordSearchHit, URLFetchCandidate
from agent_search_gateway.errors import ExecutionFailure
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.native.tavily.extract import TavilyExtract
from agent_search_gateway.providers.native.tavily.search import TavilySearch
from agent_search_gateway.url_normalization import normalize_url
from tests.support.http import RecordingJsonExecutor

_FIXTURES = Path(__file__).parents[2] / "fixtures/providers/tavily"


def _fixture(name: str) -> object:
    return json.loads((_FIXTURES / name).read_text(encoding="utf-8"))


@pytest.mark.parametrize("raw_content", [None, "Natural raw body"])
async def test_tavily_search_does_not_request_raw_body(raw_content: str | None) -> None:
    result = {
        "url": "https://example.com/a",
        "title": "Example result",
        "content": "Search summary",
    }
    if raw_content is not None:
        result["raw_content"] = raw_content
    executor = RecordingJsonExecutor([{"results": [result]}])
    adapter = TavilySearch(
        name="tavily",
        api_url="https://tavily.example.test",
        secret=SecretValue("x"),
        http_executor=executor,
    )

    hits = await adapter.search("query")

    assert hits == [
        KeywordSearchHit(
            url="https://example.com/a",
            title="Example result",
            snippet="Search summary",
            raw_content=raw_content or "",
            content="",
        )
    ]
    [request] = executor.requests
    assert request.json_body == {"query": "query"}


async def test_tavily_adapter_conforms_to_registered_search_and_fetch_contracts() -> None:
    executor = RecordingJsonExecutor([_fixture("search.json"), _fixture("extract.json")])
    adapter = TavilySearch(
        name="tavily",
        api_url="https://tavily.example.test/base/",
        secret=SecretValue("x"),
        http_executor=executor,
    )

    hits = await adapter.search("query")
    assert hits == [
        KeywordSearchHit(
            url="https://example.com/a",
            title="Example result",
            snippet="Search summary",
            raw_content="Full raw body",
            content="",
        )
    ]
    extract = TavilyExtract(
        name="tavily",
        api_url="https://tavily.example.test/base/",
        secret=SecretValue("x"),
        http_executor=executor,
    )
    candidate = await extract.fetch(normalize_url("https://example.com/a"))
    assert candidate == URLFetchCandidate("Extracted raw body", "")

    search_request, fetch_request = executor.requests
    assert search_request.url == "https://tavily.example.test/base/search"
    assert search_request.headers == {"Authorization": "Bearer x"}
    assert search_request.json_body == {"query": "query"}
    assert fetch_request.url == "https://tavily.example.test/base/extract"
    assert fetch_request.json_body == {"urls": ["https://example.com/a"]}
    assert "URLStore" not in str(adapter.search.__annotations__)

    bad = TavilyExtract(
        name="tavily",
        api_url="https://tavily.example.test",
        secret=SecretValue("x"),
        http_executor=RecordingJsonExecutor([{"results": []}]),
    )
    with pytest.raises(ExecutionFailure):
        await bad.fetch(normalize_url("https://example.com/a"))


async def test_tavily_fetch_accepts_normalized_equivalent_url_after_malformed_results() -> None:
    adapter = TavilyExtract(
        name="tavily",
        api_url="https://tavily.example.test",
        secret=SecretValue("x"),
        http_executor=RecordingJsonExecutor(
            [
                {
                    "results": [
                        None,
                        {"url": 1, "raw_content": "ignored"},
                        {
                            "url": " https://EXAMPLE.COM/a ",
                            "raw_content": "Extracted body",
                        },
                    ]
                }
            ]
        ),
    )

    candidate = await adapter.fetch(normalize_url("https://example.com/a"))

    assert candidate == URLFetchCandidate("Extracted body", "")


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        ({}, "invalid_results_envelope"),
        ({"results": {}}, "invalid_results_envelope"),
        ({"results": []}, "no_matching_result"),
        (
            {"results": [{"url": "https://example.com/other", "raw_content": "body"}]},
            "no_matching_result",
        ),
        (
            {"results": [{"url": "https://example.com/a", "raw_content": ""}]},
            "empty_raw_content",
        ),
        (
            {"results": [{"url": "https://example.com/a"}]},
            "empty_raw_content",
        ),
    ],
)
async def test_tavily_fetch_classifies_unusable_extract_responses(
    payload: object,
    reason: str,
) -> None:
    adapter = TavilyExtract(
        name="tavily",
        api_url="https://tavily.example.test",
        secret=SecretValue("x"),
        http_executor=RecordingJsonExecutor([payload]),
    )

    with pytest.raises(ExecutionFailure) as caught:
        await adapter.fetch(normalize_url("https://example.com/a"))

    assert caught.value.reason == reason
    assert reason in caught.value.message


@pytest.mark.parametrize(
    ("results", "reason", "semantic"),
    [
        (
            [
                None,
                {"url": 1},
                {"url": "https://example.com/other"},
                {
                    "url": "https://example.com/a?target=PRIVATE_QUERY",
                    "raw_content": "PRIVATE_BODY",
                },
                {"url": "https://example.com/a", "raw_content": "UNPROCESSED_BODY"},
            ],
            None,
            "success",
        ),
        ([], "no_matching_result", "no_match"),
        (
            [{"url": "https://example.com/a?target=PRIVATE_QUERY", "raw_content": ""}],
            "empty_raw_content",
            "empty",
        ),
        ({}, "invalid_results_envelope", "unknown"),
    ],
)
async def test_fetch_reports_safe_response_diagnostics(
    caplog: pytest.LogCaptureFixture, results: object, reason: str | None, semantic: str
) -> None:
    import logging

    import httpx

    from agent_search_gateway.credentials.retry import RetryPolicy
    from agent_search_gateway.observability import KeyValueFormatter, SecretRedactor
    from agent_search_gateway.providers.http import HttpExecutor

    caplog.set_level(logging.DEBUG)
    target = normalize_url("https://example.com/a?target=PRIVATE_QUERY")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"results": results})
        )
    ) as client:
        adapter = TavilyExtract(
            name="tavily",
            api_url="https://tavily.example.test",
            secret=SecretValue("PRIVATE_AUTH"),
            http_executor=HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="tavily"),
        )
        if reason is None:
            candidate = await adapter.fetch(target)
            assert candidate.raw_content == "PRIVATE_BODY"
        else:
            with pytest.raises(ExecutionFailure) as caught:
                await adapter.fetch(target)
            assert caught.value.reason == reason
            assert caught.value.message == f"tavily/fetch: {reason}"
            assert caught.value.diagnostics["semantic_result"] == semantic
    records = [record for record in caplog.records if getattr(record, "gateway_event", None)]
    diagnostics = [
        vars(record)["gateway_fields"]
        for record in records
        if getattr(record, "gateway_event", None) == "provider_response_diagnostic"
    ]
    assert len(diagnostics) == 1
    assert diagnostics[0]["semantic_result"] == semantic
    if reason is not None:
        formatter = KeyValueFormatter(SecretRedactor([SecretValue("PRIVATE_AUTH")]))
        rendered = "\n".join(formatter.format(record) for record in records)
        assert "PRIVATE_" not in rendered
        return
    summary = [
        vars(record)["gateway_fields"]
        for record in records
        if getattr(record, "gateway_event", None) == "provider_fetch_summary"
    ][0]
    assert summary["collection"] == "results"
    assert summary["processed"] == 4
    assert summary["unprocessed"] == 1
    assert summary["invalid_records"] == 2
    assert summary["unmatched"] == 1
    formatter = KeyValueFormatter(SecretRedactor([SecretValue("PRIVATE_AUTH")]))
    rendered = "\n".join(formatter.format(record) for record in records)
    assert "PRIVATE_" not in rendered
    assert "UNPROCESSED_BODY" not in rendered
