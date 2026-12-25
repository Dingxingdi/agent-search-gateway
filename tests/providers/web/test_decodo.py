import asyncio
import json
import logging
import sys
import tracemalloc
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from copy import deepcopy
from typing import Any
from urllib.parse import quote

import httpx
import pytest

from agent_search_gateway.contracts.options import prepare_options
from agent_search_gateway.contracts.results import KeywordSearchHit, URLFetchCandidate
from agent_search_gateway.credentials.rate_limit import RateGate, ResolvedRatePolicy
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ErrorCode, ExecutionFailure
from agent_search_gateway.observability import DiagnosticText, SecretValue
from agent_search_gateway.providers.http import HttpExecutor, HttpStatusFailure
from agent_search_gateway.providers.native import json_projection
from agent_search_gateway.providers.native.decodo import scrape
from agent_search_gateway.providers.native.decodo.scrape import DecodoScrape
from agent_search_gateway.providers.native.decodo.search import DecodoSearch
from agent_search_gateway.providers.native.web_common import HttpRequester
from agent_search_gateway.providers.response import ResponseContext
from agent_search_gateway.url_normalization import normalize_url
from tests.support.http import RecordingHttpExecutor, recording_response_transport
from tests.support.logging import structured_test_logger, without_debug_body_previews
from tests.support.response_decoding import json_decode_calls
from tests.support.web_diagnostics import WebEndpoints, assert_safe_response_diagnostic


def _search_adapter(executor: HttpRequester) -> DecodoSearch:
    return DecodoSearch(
        name="decodo",
        api_url="https://decodo.example.test",
        secret=SecretValue("PRIVATE_AUTH"),
        http_executor=executor,
    )


@asynccontextmanager
async def _search_payload(payload: object) -> AsyncIterator[DecodoSearch]:
    content = json.dumps(payload, ensure_ascii=True).encode("ascii")
    transport, requests = recording_response_transport(200, content)
    async with httpx.AsyncClient(transport=transport) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="decodo")
        yield _search_adapter(executor)
    assert len(requests) == 1


async def test_updated_outline_keeps_distinct_snippets_in_order() -> None:
    url = "https://example.com/result"
    row = {
        "link": url,
        "title": "T",
        "description": "A",
        "outline": [" A ", None, "A", "B", "", "a"],
    }
    payload = {"status": "done", "search_results": [row]}
    original = deepcopy(payload)
    executor = RecordingHttpExecutor(json_responses=[payload])
    adapter = _search_adapter(executor)

    assert await adapter.search("query") == [KeywordSearchHit(url, "T", "A B a")]
    assert payload == original
    assert len(executor.requests) == 1
    assert executor.requests[0].preview_bodies is False


@pytest.mark.parametrize(
    ("fields", "snippet"),
    [
        ({"outline": ["A  B", {}, 7, ["X"], "C"], "description": "Different"}, "A  B C"),
        ({"outline": ["A!", "A?", " A! "]}, "A! A?"),
        ({"outline": ["\ud800", "Good"], "description": {}}, "Good"),
        ({"outline": ["A", "B"], "description": 7}, "A B"),
        ({"description": " Fallback "}, " Fallback "),
        ({"outline": None, "description": " Fallback "}, " Fallback "),
        ({"outline": "scalar", "description": " Fallback "}, " Fallback "),
        ({"outline": 7, "description": " Fallback "}, " Fallback "),
        ({"outline": {}, "description": " Fallback "}, " Fallback "),
        ({"outline": [], "description": " Fallback "}, " Fallback "),
        ({"outline": [None, 7, {}, "  ", "\ud800"], "description": " Fallback "}, " Fallback "),
        ({"outline": []}, ""),
        ({"outline": [], "description": None}, ""),
        ({"outline": [], "description": {}}, None),
    ],
)
async def test_decodo_updated_snippet_candidates(
    fields: dict[str, object], snippet: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    url = "https://example.com/result"
    row = {"link": url, "title": "T", **fields}
    payload = {"status": "done", "search_results": [row]}
    async with _search_payload(payload) as adapter:
        hits = await adapter.search("query")
    assert hits == ([] if snippet is None else [KeywordSearchHit(url, "T", snippet)])
    assert_safe_response_diagnostic(caplog, "success")


@pytest.mark.parametrize("results_key", ["search_results", "organic"])
async def test_decodo_search_accepts_current_array_variants(results_key: str) -> None:
    executor = RecordingHttpExecutor(
        json_responses=[
            {
                "status": "done",
                results_key: [
                    {"link": "https://example.com/b", "title": "B", "description": "Snippet B"},
                    {"link": "https://example.com/a", "title": "A", "description": "Snippet A"},
                ],
            }
        ]
    )

    assert await _search_adapter(executor).search("query") == [
        KeywordSearchHit("https://example.com/b", "B", "Snippet B"),
        KeywordSearchHit("https://example.com/a", "A", "Snippet A"),
    ]
    assert len(executor.requests) == 1


@pytest.mark.parametrize("preferred", [[{"link": "https://example.com/preferred"}], []])
async def test_decodo_search_prefers_present_search_results(
    preferred: list[object], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    payload = {
        "status": "done",
        "search_results": preferred,
        "organic": [{"link": "https://example.com/organic"}],
    }
    expected = [KeywordSearchHit("https://example.com/preferred")] if preferred else []
    async with _search_payload(payload) as adapter:
        assert await adapter.search("query") == expected
    assert_safe_response_diagnostic(caplog, "success")


@pytest.mark.parametrize("preferred", [None, "invalid", 7, True, {}])
async def test_decodo_search_rejects_malformed_preferred_array(
    preferred: object, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    payload = {
        "status": "done",
        "search_results": preferred,
        "organic": [{"link": "https://example.com/organic"}],
    }
    async with _search_payload(payload) as adapter:
        with pytest.raises(ExecutionFailure, match="search_results must be an array") as caught:
            await adapter.search("query")
    diagnostic, _ = assert_safe_response_diagnostic(caplog, "unknown")
    assert diagnostic["category"] == caught.value.diagnostics["category"] == "invalid_envelope"


async def test_decodo_search_selects_format_per_response(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    url = "https://example.com/result"
    row = {"link": url, "title": "T", "description": "Legacy", "outline": ["A", "B"]}
    updated = {"status": "done", "search_results": [row], "organic": []}
    legacy = {"status": "done", "organic": [row]}
    payloads = iter([updated, legacy, updated])

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=next(payloads))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="decodo")
        adapter = _search_adapter(executor)
        for expected in ("A B", "Legacy", "A B"):
            caplog.clear()
            assert await adapter.search("query") == [KeywordSearchHit(url, "T", expected)]
            assert_safe_response_diagnostic(caplog, "success")


async def test_decodo_search_private_outline(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    url = "https://example.com/result"
    row = {"link": url, "outline": ["PRIVATE_FIRST", "PRIVATE_SECOND"]}
    payload = {"status": "done", "search_results": [row]}
    async with _search_payload(payload) as adapter:
        options = prepare_options(adapter.search_policy, {}, {"geo": "PRIVATE_OPTION"})
        assert await adapter.search("PRIVATE_QUERY", effective_options=options) == [
            KeywordSearchHit(url, "", "PRIVATE_FIRST PRIVATE_SECOND")
        ]
    diagnostic, _ = assert_safe_response_diagnostic(caplog, "success")
    assert "upstream_status" not in diagnostic


@pytest.mark.parametrize(
    ("status_fields", "category"),
    [
        ({}, "invalid_envelope"),
        ({"status": None}, "invalid_envelope"),
        ({"status": 0}, "invalid_envelope"),
        ({"status": False}, "invalid_envelope"),
        ({"status": []}, "invalid_envelope"),
        ({"status": {}}, "invalid_envelope"),
        ({"status": ""}, "invalid_envelope"),
        ({"status": " "}, "invalid_envelope"),
        ({"status": "failed"}, "provider_response"),
        ({"status": "pending"}, "invalid_envelope"),
        ({"status": "faulted"}, "invalid_envelope"),
        ({"status": "unknown"}, "invalid_envelope"),
        ({"status": "DONE"}, "invalid_envelope"),
        ({"status": "done "}, "invalid_envelope"),
    ],
    ids=[
        "missing",
        "null",
        "integer",
        "boolean",
        "array",
        "object",
        "empty",
        "blank",
        "failed",
        "pending",
        "faulted",
        "unknown",
        "uppercase",
        "padded",
    ],
)
async def test_decodo_search_requires_done_status(
    status_fields: dict[str, object], category: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    response = httpx.Response(
        200,
        json={
            **status_fields,
            "search_results": [{"link": "https://example.com", "description": "PRIVATE_SNIPPET"}],
            "content": "PRIVATE_BODY",
        },
    )
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        executor = HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="decodo")
        with pytest.raises(ExecutionFailure) as caught:
            await _search_adapter(executor).search("PRIVATE_QUERY")

    assert len(requests) == 1
    assert caught.value.diagnostics["category"] == category
    semantic = "error" if category == "provider_response" else "unknown"
    assert caught.value.diagnostics["semantic_result"] == semantic
    diagnostic, rendered = assert_safe_response_diagnostic(caplog, semantic)
    assert diagnostic["category"] == category
    assert diagnostic["http_status"] == 200
    assert "provider_candidates_summary" not in rendered


@pytest.mark.parametrize(
    "message",
    ["query exceeds documented limit", None, 7, True, [], {"text": "PRIVATE_NESTED_MESSAGE"}],
)
async def test_decodo_search_reports_only_safe_documented_failure_message(
    message: object, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    response = httpx.Response(
        200,
        json={
            "status": "failed",
            "message": message,
            "search_results": [],
            "error": {"message": "PRIVATE_ERROR"},
            "content": "PRIVATE_BODY",
            "description": "PRIVATE_DESCRIPTION",
        },
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="decodo")
        with pytest.raises(ExecutionFailure, match="provider reported failure") as caught:
            await _search_adapter(executor).search("PRIVATE_QUERY")

    assert caught.value.diagnostics["category"] == "provider_response"
    diagnostic, rendered = assert_safe_response_diagnostic(caplog, "error")
    assert diagnostic["category"] == "provider_response"
    for fields in (caught.value.diagnostics, diagnostic):
        if isinstance(message, str):
            assert getattr(fields.get("upstream_message"), "text", None) == message
        else:
            assert "upstream_message" not in fields
    assert "provider_candidates_summary" not in rendered


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        "invalid",
        7,
        True,
        {"status": "done"},
        {"status": "done", "organic": None},
        {"status": "done", "organic": "invalid"},
        {"status": "done", "organic": 7},
        {"status": "done", "organic": True},
        {"status": "done", "organic": {}},
    ],
    ids=[
        "null-root",
        "array-root",
        "string-root",
        "integer-root",
        "boolean-root",
        "missing-array",
        "null-organic",
        "string-organic",
        "integer-organic",
        "boolean-organic",
        "object-organic",
    ],
)
async def test_decodo_search_requires_a_ranked_array(
    payload: object, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with _search_payload(payload) as adapter:
        with pytest.raises(ExecutionFailure) as caught:
            await adapter.search("query")
    diagnostic, _ = assert_safe_response_diagnostic(caplog, "unknown")
    assert diagnostic["category"] == caught.value.diagnostics["category"] == "invalid_envelope"
    assert caught.value.diagnostics["semantic_result"] == "unknown"


async def test_decodo_search_rejects_invalid_json(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    transport, requests = recording_response_transport(200, b"{")
    async with httpx.AsyncClient(transport=transport) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="decodo")
        with pytest.raises(ExecutionFailure) as caught:
            await _search_adapter(executor).search("query")
    diagnostic, _ = assert_safe_response_diagnostic(caplog, "unknown")
    assert diagnostic["category"] == caught.value.diagnostics["category"] == "decode"
    assert len(requests) == 1


async def test_decodo_search_does_not_truncate_query() -> None:
    query = "  " + ("café 春雨 & /?=+# " * 200) + "unchanged tail  "
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"status": "failed", "message": "query too long"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        executor = HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="decodo")
        with pytest.raises(ExecutionFailure, match="provider reported failure") as caught:
            await _search_adapter(executor).search(query)

    assert len(requests) == 1
    assert json.loads(requests[0].content) == {"query": query}
    assert caught.value.diagnostics["category"] == "provider_response"
    assert getattr(caught.value.diagnostics["upstream_message"], "text", None) == "query too long"


@pytest.mark.parametrize("results_key", ["search_results", "organic"])
async def test_decodo_search_ignores_unrelated_result_fields(results_key: str) -> None:
    payload = {
        "status": "done",
        results_key: [
            {
                "link": "https://example.com/first",
                "title": "First",
                "description": "Description",
                "rank": 9,
                "original_link": "https://example.com/original",
                "outline": [{"link": "https://example.com/outline"}],
                "extensions": {"text": "PRIVATE_EXTENSION"},
                "snippet": "PRIVATE_ALTERNATE_SNIPPET",
                "html": "PRIVATE_HTML",
                "markdown": "PRIVATE_MARKDOWN",
                "content": "PRIVATE_CONTENT",
                "raw_content": "PRIVATE_RAW_CONTENT",
                "error": {"message": "PRIVATE_RECORD_ERROR"},
            },
            {"link": "https://example.com/second", "rank": 1},
        ],
        "top_stories": [{"link": "https://example.com/story"}],
        "answer_box": {"link": "https://example.com/answer"},
        "outline": [{"link": "https://example.com/root-outline"}],
        "content": "PRIVATE_ROOT_CONTENT",
    }
    original = deepcopy(payload)
    executor = RecordingHttpExecutor(json_responses=[payload])

    assert await _search_adapter(executor).search("query") == [
        KeywordSearchHit("https://example.com/first", "First", "Description"),
        KeywordSearchHit("https://example.com/second"),
    ]
    assert payload == original
    assert len(executor.requests) == 1


@pytest.mark.parametrize("mode", ["valid", "empty", "failed", "pending", "malformed", "non-object"])
async def test_decodo_search_validation_survives_diagnostic_callback_failure(
    mode: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    payloads: dict[str, object] = {
        "valid": {
            "status": "done",
            "search_results": [{"link": "https://example.com", "outline": ["A", "B"]}],
        },
        "empty": {
            "status": "done",
            "search_results": [],
            "organic": [{"link": "https://ignored.com"}],
        },
        "failed": {"status": "failed", "message": "query rejected"},
        "pending": {"status": "pending", "search_results": []},
        "malformed": {
            "status": "done",
            "search_results": None,
            "organic": [{"link": "https://ignored.com"}],
        },
        "non-object": [],
    }
    diagnostic_calls = 0

    def broken_diagnostics(
        self: DecodoSearch, response: ResponseContext[object]
    ) -> dict[str, object]:
        nonlocal diagnostic_calls
        diagnostic_calls += 1
        raise RuntimeError("PRIVATE_DIAGNOSTIC_FAILURE")

    monkeypatch.setattr(DecodoSearch, "_search_response_diagnostics", broken_diagnostics)
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=payloads[mode])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        executor = HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="decodo")
        adapter = _search_adapter(executor)
        if mode in ("valid", "empty"):
            expected = (
                [KeywordSearchHit("https://example.com", "", "A B")] if mode == "valid" else []
            )
            assert await adapter.search("query") == expected
        else:
            with pytest.raises(ExecutionFailure) as caught:
                await adapter.search("query")
            assert caught.value.diagnostics["category"] == (
                "provider_response" if mode == "failed" else "invalid_envelope"
            )

    assert diagnostic_calls == 1
    assert len(requests) == 1
    summaries = [
        record
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_candidates_summary"
    ]
    assert len(summaries) == int(mode in ("valid", "empty"))


@pytest.mark.parametrize("status", [403, 503])
async def test_decodo_search_preserves_outer_http_failures(
    status: int, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            status,
            json={"status": "done", "search_results": [{"link": "https://example.com"}]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="decodo")
        with pytest.raises(ExecutionFailure, match=f"HTTP status {status}") as caught:
            await _search_adapter(executor).search("PRIVATE_QUERY")

    assert caught.value.diagnostics["category"] == "http_status"
    assert len(requests) == 1
    diagnostic, rendered = assert_safe_response_diagnostic(caplog, "error")
    assert diagnostic["category"] == "http_status"
    assert diagnostic["http_status"] == status
    assert "provider_candidates_summary" not in rendered


@pytest.mark.parametrize("api_url", ["https://decodo.example.test", "https://decodo.example.test/"])
async def test_decodo_search_uses_web_data_api(api_url: str) -> None:
    query = "  春雨 café — C++ & a/b? #1 + 100%  "
    executor = RecordingHttpExecutor(
        json_responses=[
            {
                "status": "done",
                "search_results": [
                    {
                        "link": "https://example.com/b",
                        "title": "B",
                        "description": "Snippet B",
                        "content": "Not a page body",
                        "raw_content": "Not a raw page body",
                    },
                    {
                        "link": "https://example.com/a",
                        "title": "A",
                        "description": "Snippet A",
                    },
                ],
            }
        ]
    )
    adapter = DecodoSearch(
        name="decodo",
        api_url=api_url,
        secret=SecretValue("synthetic-web-data-key"),
        http_executor=executor,
    )

    assert await adapter.search(query) == [
        KeywordSearchHit("https://example.com/b", "B", "Snippet B"),
        KeywordSearchHit("https://example.com/a", "A", "Snippet A"),
    ]
    assert len(executor.requests) == 1
    request = executor.requests[0]
    assert request.method == "POST"
    assert request.url == "https://decodo.example.test/v1/search"
    assert request.stage == "search"
    assert request.headers == {"Authorization": "Bearer synthetic-web-data-key"}
    assert request.json_body == {"query": query}
    assert request.params is None
    assert request.response_mode == "json"


@pytest.mark.parametrize("api_url", ["https://decodo.example.test", "https://decodo.example.test/"])
async def test_decodo_fetch_uses_web_data_api_markdown(api_url: str) -> None:
    markdown = "  # 页面\n\nBody with [a link](https://example.com)\n\n  "
    target = normalize_url("https://example.com/path?a=1&b=%26%2B#section")
    async with _fetch_http(markdown) as (executor, requests):
        adapter = DecodoScrape(
            name="decodo",
            api_url=api_url,
            secret=SecretValue("synthetic-web-data-key"),
            http_executor=executor,
        )
        assert await adapter.fetch(target) == URLFetchCandidate(markdown, markdown)

    assert len(requests) == 1
    request = requests[0]
    assert request.method == "POST"
    assert request.url == "https://decodo.example.test/v1/scrape"
    assert request.headers["authorization"] == "Bearer synthetic-web-data-key"
    assert json.loads(request.content) == {"url": str(target), "markdown": True}
    assert not request.url.query


@pytest.mark.parametrize(("body", "status"), [("", 200), (" \n\t", 200), ("", 204)])
async def test_decodo_fetch_rejects_empty_body(body: str, status: int) -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, text=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapter = DecodoScrape(
            name="decodo",
            api_url="https://decodo.example.test",
            secret=SecretValue("synthetic-native-key"),
            http_executor=HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="decodo"),
        )
        with pytest.raises(ExecutionFailure, match="page body is empty") as caught:
            await adapter.fetch(normalize_url("https://example.com"))

    assert caught.value.diagnostics["semantic_result"] == "empty"
    assert caught.value.diagnostics["response_kind"] == "text"
    _assert_fetch_http_metadata(caught.value.diagnostics, body, status)
    assert len(requests) == 1


@pytest.mark.parametrize("api_url", ["", "   ", 1])
def test_decodo_requires_non_empty_api_url(api_url: object) -> None:
    with pytest.raises(TypeError):
        DecodoScrape(
            name="decodo",
            api_url=api_url,  # type: ignore[arg-type]
            secret=SecretValue("synthetic-web-data-key"),
            http_executor=RecordingHttpExecutor(),
        )


@pytest.mark.parametrize(
    ("body", "status", "semantic"),
    [
        ("# PRIVATE_BODY\n<html>PRIVATE_HTML</html>", 200, "success"),
        ('  {"status": "failed", "message": "an example in an article"}\n', 200, "success"),
        ('# Code example\n\n```json\n{"error": true}\n```\n\n  ', 200, "success"),
        (" \n\t", 200, "empty"),
        ("", 204, "empty"),
        ("<html>PRIVATE_HTTP_ERROR</html>", 403, "error"),
    ],
)
async def test_fetch_reports_safe_response_diagnostics(
    caplog: pytest.LogCaptureFixture, body: str, status: int, semantic: str
) -> None:
    from tests.support.web_diagnostics import assert_text_fetch_diagnostics

    await assert_text_fetch_diagnostics(
        caplog,
        "decodo",
        lambda executor: DecodoScrape(
            name="decodo",
            api_url="https://decodo.example.test",
            secret=SecretValue("PRIVATE_AUTH"),
            http_executor=executor,
        ),
        body,
        status,
        semantic,
    )


def _native_adapter(
    executor: HttpRequester, secret: SecretValue | None = None
) -> WebEndpoints[DecodoSearch, DecodoScrape]:
    return WebEndpoints(
        DecodoSearch(
            name="decodo",
            api_url="https://decodo.example.test",
            secret=secret if secret is not None else SecretValue("synthetic-native-key"),
            http_executor=executor,
        ),
        DecodoScrape(
            name="decodo",
            api_url="https://decodo.example.test",
            secret=secret if secret is not None else SecretValue("synthetic-native-key"),
            http_executor=executor,
        ),
    )


@asynccontextmanager
async def _fetch_http(
    body: str, status: int = 200
) -> AsyncIterator[tuple[HttpExecutor, list[httpx.Request]]]:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, text=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        yield HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="decodo"), requests


def _assert_fetch_http_metadata(fields: Mapping[str, object], body: str, status: int = 200) -> None:
    assert fields["status"] == fields["http_status"] == status
    assert fields["response_bytes"] == len(body.encode())
    assert fields["content_type"] == "text/plain"


def _native_response(stage: str, status: int = 200) -> httpx.Response:
    if stage == "search":
        return httpx.Response(
            status,
            json={
                "status": "done",
                "search_results": [{"link": "https://example.com/result", "title": "Result"}],
            },
        )
    return httpx.Response(status, text="# Native page\n", headers={"content-type": "text/markdown"})


async def _native_call(
    adapter: WebEndpoints[DecodoSearch, DecodoScrape], stage: str
) -> list[KeywordSearchHit] | URLFetchCandidate:
    if stage == "search":
        return await adapter.web.search("PRIVATE_QUERY")
    return await adapter.reader.fetch(normalize_url("https://example.com/page?query=PRIVATE_QUERY"))


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize("status", [401, 402, 403, 404])
async def test_decodo_native_http_terminal_status_does_not_retry(
    stage: str, status: int, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _native_response(stage, status)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        executor = HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="decodo")
        with pytest.raises(HttpStatusFailure) as caught:
            await _native_call(_native_adapter(executor), stage)

    assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    assert caught.value.status_code == status
    assert caught.value.message == f"decodo/{stage}: HTTP status {status}"
    assert caught.value.diagnostics["http_status"] == status
    assert caught.value.diagnostics["semantic_result"] == "error"
    assert len(requests) == 1
    assert not any(
        getattr(record, "gateway_event", None) in {"http_retrying", "provider_candidates_summary"}
        for record in caplog.records
    )


@pytest.mark.parametrize(
    ("stage", "status"),
    [("search", 408), ("fetch", 429), ("search", 503), ("search", 612), ("fetch", 613)],
)
@pytest.mark.parametrize("recover", [True, False], ids=["recovers", "exhausts"])
async def test_decodo_native_http_retry_uses_bounded_attempts(
    stage: str, status: int, recover: bool, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _native_response(stage, 200 if recover and len(requests) == 2 else status)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        executor = HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="decodo")
        adapter = _native_adapter(executor)
        if recover:
            expected = (
                [KeywordSearchHit("https://example.com/result", "Result")]
                if stage == "search"
                else URLFetchCandidate("# Native page\n", "# Native page\n")
            )
            assert await _native_call(adapter, stage) == expected
        else:
            with pytest.raises(HttpStatusFailure) as caught:
                await _native_call(adapter, stage)
            assert caught.value.status_code == status
            assert caught.value.message == f"decodo/{stage}: HTTP status {status}"

    expected_attempts = 2 if recover else 3
    assert len(requests) == expected_attempts
    assert len({(request.method, str(request.url), request.content) for request in requests}) == 1
    retries = [
        vars(record)["gateway_fields"]["attempt"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "http_retrying"
    ]
    assert retries == list(range(1, expected_attempts))


@pytest.mark.parametrize(
    ("stage", "error_type"),
    [("search", httpx.ReadTimeout), ("fetch", httpx.ConnectError)],
    ids=["search-timeout", "fetch-connection"],
)
@pytest.mark.parametrize("recover", [True, False], ids=["recovers", "exhausts"])
async def test_decodo_native_transport_retry_preserves_outcome(
    stage: str, error_type: type[httpx.TransportError], recover: bool
) -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if not recover or len(requests) == 1:
            raise error_type("PRIVATE_TRANSPORT_DETAIL", request=request)
        return _native_response(stage)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        executor = HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="decodo")
        adapter = _native_adapter(executor)
        if recover:
            expected = (
                [KeywordSearchHit("https://example.com/result", "Result")]
                if stage == "search"
                else URLFetchCandidate("# Native page\n", "# Native page\n")
            )
            assert await _native_call(adapter, stage) == expected
        else:
            with pytest.raises(ExecutionFailure) as caught:
                await _native_call(adapter, stage)
            assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
            assert caught.value.message == "decodo/" + stage + ": HTTP transport failure"
            assert isinstance(caught.value.__cause__, error_type)
            assert caught.value.diagnostics == {}

    assert len(requests) == (2 if recover else 3)
    assert len({(request.method, str(request.url), request.content) for request in requests}) == 1


@pytest.mark.parametrize("stage", ["search", "fetch"])
async def test_decodo_native_transport_cancellation_has_no_later_call(
    stage: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    cancellation = asyncio.CancelledError("cancelled native request")
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise cancellation

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        executor = HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="decodo")
        with pytest.raises(asyncio.CancelledError) as caught:
            await _native_call(_native_adapter(executor), stage)

    assert caught.value is cancellation
    assert len(requests) == 1
    assert not any(
        getattr(record, "gateway_event", None) in {"http_retrying", "provider_candidates_summary"}
        for record in caplog.records
    )


@pytest.mark.parametrize("stage", ["search", "fetch"])
async def test_decodo_diagnostic_cancellation_propagates(
    stage: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    cancellation = asyncio.CancelledError("cancelled response diagnostics")
    requests: list[httpx.Request] = []

    def cancel_diagnostics(
        _self: DecodoSearch | DecodoScrape, _response: ResponseContext[object]
    ) -> dict[str, object]:
        raise cancellation

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _native_response(stage)

    monkeypatch.setattr(
        DecodoSearch if stage == "search" else DecodoScrape,
        f"_{stage}_response_diagnostics",
        cancel_diagnostics,
        raising=False,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        executor = HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="decodo")
        with pytest.raises(asyncio.CancelledError) as caught:
            await _native_call(_native_adapter(executor), stage)

    assert caught.value is cancellation
    assert len(requests) == 1
    assert not any(
        getattr(record, "gateway_event", None) in {"http_retrying", "provider_candidates_summary"}
        for record in caplog.records
    )


_DEEP_JSON_PAGE = "[" * 10_000 + "0" + "]" * 10_000


def _force_fetch_decoder_depth_limit(monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    original_loads = json.loads

    def depth_limited_loads(text: str | bytes | bytearray, **kwargs: Any) -> Any:
        if text == body:
            raise RecursionError("synthetic decoder depth limit")
        return original_loads(text, **kwargs)

    # Only the full response fails; the projection still uses the real JSON decoder.
    monkeypatch.setattr(json, "loads", depth_limited_loads)


def _scrape_result(**changes: object) -> dict[str, object]:
    return {
        "task_id": "PRIVATE_TASK_MARKER",
        "status_code": 200,
        "content": "  # Native Markdown\n\nUnchanged body.\n\n ",
        "headers": {"x-fixture": "PRIVATE_HEADER_MARKER"},
        "cookies": ["PRIVATE_COOKIE_MARKER"],
        **changes,
    }


@pytest.mark.parametrize(
    "markdown",
    [
        "  # Native Markdown\n\nUnchanged body.\n\n ",
        '{"results":[{"task_id":"page example","status_code":403,"content":"quoted"}]}',
        '\x60\x60\x60json\n{"error":true}\n\x60\x60\x60\n',
    ],
)
async def test_decodo_fetch_extracts_native_envelope_content_exactly(markdown: str) -> None:
    serialized = json.dumps({"results": [_scrape_result(content=markdown)]})
    async with _fetch_http(serialized) as (executor, requests):
        result = await _native_adapter(executor).reader.fetch(
            normalize_url("https://example.com/article")
        )
    assert result == URLFetchCandidate(markdown, markdown)
    assert len(requests) == 1
    request = requests[0]
    assert request.method == "POST" and request.url == "https://decodo.example.test/v1/scrape"
    assert json.loads(request.content) == {"url": "https://example.com/article", "markdown": True}
    assert not request.url.query


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("task_id", None),
        ("task_id", ""),
        ("task_id", " \n "),
        ("task_id", True),
        ("task_id", 8),
        ("task_id", []),
        ("status_code", None),
        ("status_code", True),
        ("status_code", "200"),
        ("status_code", 200.0),
        ("status_code", []),
        ("content", None),
        ("content", 3),
        ("content", []),
        ("content", {}),
        ("content", ""),
        ("content", " \n\t "),
    ],
)
async def test_decodo_fetch_rejects_identified_malformed_result(field: str, value: object) -> None:
    body = json.dumps({"results": [_scrape_result(**{field: value})]})
    async with _fetch_http(body) as (executor, requests):
        with pytest.raises(ExecutionFailure) as caught:
            await _native_adapter(executor).reader.fetch(
                normalize_url("https://example.com/article")
            )
    diagnostics = caught.value.diagnostics
    assert {key: diagnostics[key] for key in ("category", "semantic_result", "response_kind")} == {
        "category": "invalid_envelope",
        "semantic_result": "unknown",
        "response_kind": "object",
    }
    _assert_fetch_http_metadata(diagnostics, body)
    assert len(requests) == 1
    assert "PRIVATE_TASK_MARKER" not in str(caught.value)
    assert "PRIVATE_HEADER_MARKER" not in str(caught.value)


@pytest.mark.parametrize("missing", ["status_code", "content"])
async def test_decodo_fetch_rejects_missing_identified_fields(missing: str) -> None:
    row = _scrape_result()
    row.pop(missing)
    body = json.dumps({"results": [row]})
    async with _fetch_http(body) as (executor, requests):
        with pytest.raises(ExecutionFailure) as caught:
            await _native_adapter(executor).reader.fetch(
                normalize_url("https://example.com/article")
            )
    assert caught.value.diagnostics["category"] == "invalid_envelope"
    _assert_fetch_http_metadata(caught.value.diagnostics, body)
    assert len(requests) == 1


@pytest.mark.parametrize(
    "results",
    [
        _scrape_result(),
        {"task_id": None},
        [_scrape_result(), _scrape_result(task_id="SECOND_TASK")],
        [None, _scrape_result()],
        [{"status_code": 200, "content": "Missing marker"}, _scrape_result()],
    ],
)
async def test_decodo_fetch_rejects_identified_container_or_count(results: object) -> None:
    body = json.dumps({"results": results})
    async with _fetch_http(body) as (executor, requests):
        with pytest.raises(ExecutionFailure) as caught:
            await _native_adapter(executor).reader.fetch(
                normalize_url("https://example.com/article")
            )
    assert caught.value.diagnostics["category"] == "invalid_envelope"
    _assert_fetch_http_metadata(caught.value.diagnostics, body)
    assert len(requests) == 1


@pytest.mark.parametrize(("stage", "status"), [("search", 400), ("fetch", 400), ("fetch", 200)])
async def test_decodo_rejection_preserves_options_without_retry_or_cooldown(
    stage: str, status: int
) -> None:
    requests: list[httpx.Request] = []
    gate = RateGate(ResolvedRatePolicy())

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if status == 400:
            return httpx.Response(400, text="Unsupported option")
        return httpx.Response(
            200, headers={"Retry-After": "60"}, json={"results": [_scrape_result(status_code=429)]}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        executor = HttpExecutor(
            client, RetryPolicy(3, 0, 0, 5), provider_name="decodo", rate_gate=gate
        )
        adapter = _native_adapter(executor)
        target = normalize_url("https://example.com/article#section")
        with pytest.raises(ExecutionFailure) as caught:
            if stage == "search":
                options = prepare_options(adapter.web.search_policy, {}, {"limit": 20})
                await adapter.web.search("query", effective_options=options)
            else:
                options = prepare_options(adapter.reader.fetch_policy, {}, {"main_content": True})
                await adapter.reader.fetch(target, effective_options=options)

    [request] = requests
    if stage == "search":
        assert json.loads(request.content) == {"query": "query", "limit": 20}
    else:
        assert json.loads(request.content) == {
            "url": str(target),
            "markdown": True,
            "main_content": True,
        }
    if status == 400:
        assert isinstance(caught.value, HttpStatusFailure) and caught.value.status_code == 400
    else:
        assert caught.value.diagnostics["category"] == "provider_response"
    assert gate.next_available_in_seconds() == 0


@pytest.mark.parametrize("status", [0, 199, 202, 204, 300, 403, 500, 612])
async def test_decodo_fetch_rejects_recognized_inner_status(status: int) -> None:
    body = json.dumps({"results": [_scrape_result(status_code=status)]})
    async with _fetch_http(body) as (executor, requests):
        with pytest.raises(ExecutionFailure) as caught:
            await _native_adapter(executor).reader.fetch(
                normalize_url("https://example.com/article")
            )
    diagnostics = caught.value.diagnostics
    selected = diagnostics["upstream_status"]
    assert isinstance(selected, DiagnosticText) and selected.text == str(status)
    assert {key: diagnostics[key] for key in ("category", "semantic_result", "response_kind")} == {
        "category": "provider_response",
        "semantic_result": "error",
        "response_kind": "object",
    }
    _assert_fetch_http_metadata(diagnostics, body)
    assert len(requests) == 1


@pytest.mark.parametrize("status", [200, 201, 206, 299])
async def test_decodo_fetch_accepts_completed_inner_status(status: int) -> None:
    row = _scrape_result(status_code=status)
    body = json.dumps({"results": [row]})
    async with _fetch_http(body) as (executor, requests):
        result = await _native_adapter(executor).reader.fetch(
            normalize_url("https://example.com/article")
        )
    assert result.raw_content == result.content == row["content"]
    assert len(requests) == 1


@pytest.mark.parametrize(
    ("status", "location"),
    [
        (403, "root-before"),
        (202, "root-after"),
        (200, "row-after"),
        (403, "row-before"),
        (403, "escaped-keys"),
        (403, "duplicate-results"),
        (403, "results-object"),
        (403, "deep-task-id"),
    ],
)
async def test_decodo_fetch_never_returns_deep_native_envelope(
    status: int, location: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    markdown = "  # Inner Markdown\n\n"
    row = json.dumps(_scrape_result(status_code=status, content=markdown))
    extra = '"ignored":' + _DEEP_JSON_PAGE
    if location == "row-before":
        row = "{" + extra + "," + row[1:]
    elif location == "row-after":
        row = row[:-1] + "," + extra + "}"
    elif location == "deep-task-id":
        row = row.replace('"PRIVATE_TASK_MARKER"', _DEEP_JSON_PAGE)
    body = '{"results":[' + row + "]}"
    if location in {"root-before", "duplicate-results"}:
        body = "{" + extra + "," + body[1:]
        if location == "duplicate-results":
            body = '{"results":[],' + body[1:]
    elif location in {"root-after", "escaped-keys", "results-object"}:
        body = body[:-1] + "," + extra + "}"
        if location == "escaped-keys":
            body = body.replace('"results"', r'"res\u0075lts"').replace(
                '"task_id"', r'"task\u005fid"'
            )
        elif location == "results-object":
            body = '{"results":' + row + "," + extra + "}"

    for force_limit in (False, True):
        if force_limit:
            _force_fetch_decoder_depth_limit(monkeypatch, body)
        async with _fetch_http(body) as (executor, requests):
            try:
                candidate = await _native_adapter(executor).reader.fetch(
                    normalize_url("https://example.com/article")
                )
            except ExecutionFailure as exc:
                # A decoder that can parse this depth may report the native status directly.
                assert exc.diagnostics["category"] in {"invalid_envelope", "provider_response"}
                assert exc.diagnostics["semantic_result"] in {"unknown", "error"}
                if force_limit:
                    assert exc.diagnostics["category"] == "invalid_envelope"
                assert "PRIVATE_TASK_MARKER" not in str(exc) + repr(exc.diagnostics)
                _assert_fetch_http_metadata(exc.diagnostics, body)
            else:
                # Python versions differ in decoder depth limits: native success must still
                # expose only the inner Markdown, never the entire JSON response.
                assert not force_limit, "a projection must never supply successful content"
                assert status == 200, "failed or unfinished native envelope became page text"
                assert len(candidate.content) == len(markdown)
                assert candidate == URLFetchCandidate(markdown, markdown)
        assert len(requests) == 1


@pytest.mark.parametrize(
    "ending",
    [
        pytest.param("", id="unclosed-object"),
        pytest.param(',"example":"unfinished}', id="unclosed-string"),
        pytest.param("]}", id="mismatched-bracket"),
    ],
)
async def test_decodo_fetch_rejects_inconclusive_depth_projection(
    ending: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = '{"page":' + _DEEP_JSON_PAGE + ending
    # Exercise the fallback even if this interpreter reaches the malformed suffix.
    _force_fetch_decoder_depth_limit(monkeypatch, body)
    async with _fetch_http(body) as (executor, requests):
        with pytest.raises(ExecutionFailure) as caught:
            await _native_adapter(executor).reader.fetch(
                normalize_url("https://example.com/article")
            )
    assert caught.value.diagnostics["category"] == "invalid_envelope"
    assert caught.value.diagnostics["semantic_result"] == "unknown"
    _assert_fetch_http_metadata(caught.value.diagnostics, body)
    assert len(requests) == 1


@pytest.mark.parametrize(
    "body",
    [
        ' {"results":[]} \n',
        '{"results":[{"content":"article","status_code":200}]}',
        '{"results":{"content":"article","status_code":403}}',
        '{"status":"failed","message":"an example in an article"}',
        '["task_id", {"task_id":"ordinary array element"}]',
        '"JSON page string"',
        pytest.param(_DEEP_JSON_PAGE, id="deep-json"),
        pytest.param('{"page":' + _DEEP_JSON_PAGE + "}", id="deep-object"),
        pytest.param(
            json.dumps(
                {
                    "example": '{"results":[{"task_id":"quoted"}]}',
                    "escape": r"\"}][{",
                }
            )[:-1]
            + ',"page":'
            + _DEEP_JSON_PAGE
            + "}",
            id="deep-quoted-marker",
        ),
        pytest.param(
            '{"example":{"results":[{"task_id":"nested"}]},"page":' + _DEEP_JSON_PAGE + "}",
            id="deep-nested-marker",
        ),
        pytest.param(
            '{"results":[{"metadata":{"task_id":"nested"}}],"page":' + _DEEP_JSON_PAGE + "}",
            id="deep-nested-row-marker",
        ),
        pytest.param(
            '{"results":[{"task_id":"earlier"}],"page":' + _DEEP_JSON_PAGE + ',"results":[]}',
            id="deep-duplicate-final-unmarked",
        ),
        '\x60\x60\x60json\n{"results":[{"task_id":"example","status_code":403}]}\n\x60\x60\x60',
    ],
)
async def test_decodo_fetch_preserves_unmarked_json_pages(
    body: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = normalize_url("https://example.com/article")
    for force_limit in (False, True) if _DEEP_JSON_PAGE in body else (False,):
        if force_limit:
            _force_fetch_decoder_depth_limit(monkeypatch, body)
        async with _fetch_http(body) as (executor, requests):
            assert await _native_adapter(executor).reader.fetch(target) == URLFetchCandidate(
                body, body
            )
        assert len(requests) == 1


@pytest.mark.parametrize("mode", ["direct", "envelope", "failed", "malformed", "empty"])
async def test_decodo_fetch_validation_survives_diagnostic_callback_failure(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    markdown = "# Native Markdown\n"
    row = _scrape_result(
        content=None if mode == "malformed" else markdown,
        status_code=403 if mode == "failed" else 200,
    )
    response = (
        httpx.Response(200, text=markdown if mode == "direct" else " \n\t")
        if mode in {"direct", "empty"}
        else httpx.Response(200, json={"results": [row]})
    )
    diagnostic_calls = 0
    requests: list[httpx.Request] = []

    def broken_diagnostics(
        _self: DecodoScrape, _response: ResponseContext[object]
    ) -> dict[str, object]:
        nonlocal diagnostic_calls
        diagnostic_calls += 1
        raise RuntimeError("PRIVATE_DIAGNOSTIC_FAILURE")

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return response

    monkeypatch.setattr(
        DecodoScrape, "_fetch_response_diagnostics", broken_diagnostics, raising=False
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        executor = HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="decodo")
        adapter = _native_adapter(executor)
        target = normalize_url("https://example.com/article")
        if mode in {"direct", "envelope"}:
            assert await adapter.reader.fetch(target) == URLFetchCandidate(markdown, markdown)
        else:
            with pytest.raises(ExecutionFailure) as caught:
                await adapter.reader.fetch(target)
            if mode == "empty":
                assert caught.value.diagnostics["semantic_result"] == "empty"
            else:
                assert caught.value.diagnostics["category"] == (
                    "provider_response" if mode == "failed" else "invalid_envelope"
                )

    assert diagnostic_calls == len(requests) == 1


@pytest.mark.parametrize("status", [403, 503])
async def test_decodo_fetch_keeps_outer_http_failure_diagnostics(
    status: int, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, json={"results": [_scrape_result(status_code=None)]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        executor = HttpExecutor(client, RetryPolicy(2, 0, 0, 5), provider_name="decodo")
        with pytest.raises(HttpStatusFailure) as caught:
            await _native_adapter(executor).reader.fetch(
                normalize_url("https://example.com/article")
            )

    assert caught.value.status_code == status
    assert caught.value.diagnostics["semantic_result"] == "error"
    assert caught.value.diagnostics.get("category") not in {"provider_response", "invalid_envelope"}
    assert len(requests) == (2 if status == 503 else 1)
    diagnostics = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_response_diagnostic"
    ]
    assert len(diagnostics) == len(requests)
    for fields in diagnostics:
        assert fields["http_status"] == status and fields["semantic_result"] == "error"
        assert fields["response_kind"] == "text"
        assert fields.get("category") not in {"provider_response", "invalid_envelope"}
        assert "upstream_status" not in fields


def test_shallow_json_projection_retains_large_unicode_by_slices() -> None:
    note = "中" * (1 << 20)
    body = '{"deep":' + _DEEP_JSON_PAGE + ',"note":"' + note + '"}'
    tracemalloc.start()
    try:
        projected = json_projection.shallow_json_projection(body)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert isinstance(projected, dict) and projected["note"] == note
    # Leave room for sliced strings, joined JSON and the decoded result. A list
    # holding a separately allocated Unicode object per character exceeds this.
    assert peak < 16 * len(body)


async def test_decodo_fetch_preserves_non_object_bracket_prose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = " \n" + "[" * 10_000 + "ordinary Markdown, not JSON"
    for force_limit in (False, True):
        if force_limit:
            _force_fetch_decoder_depth_limit(monkeypatch, body)
        async with _fetch_http(body) as (executor, requests):
            result = await _native_adapter(executor).reader.fetch(
                normalize_url("https://example.com")
            )
        assert result == URLFetchCandidate(body, body)
        assert len(requests) == 1


@pytest.mark.parametrize(
    ("field", "status"),
    [
        ("ignored", 403),
        ("ignored", 202),
        ("ignored", 200),
        ("task_id", 200),
        ("content", 200),
        ("status_code", 200),
    ],
)
@pytest.mark.parametrize("negative", [False, True])
async def test_decodo_fetch_giant_integer_preserves_native_contract(
    field: str, status: int, negative: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    digits = max(sys.get_int_max_str_digits(), sys.int_info.default_max_str_digits) + 1
    number = ("-" if negative else "") + "9" * digits
    markdown = "# Actual inner Markdown\n"
    row = _scrape_result(content=markdown, status_code=status)
    row[field] = "INTEGER_TOKEN"
    body = json.dumps({"results": [row]}).replace('"INTEGER_TOKEN"', number)

    def limited_integer(token: str) -> int:
        if len(token.lstrip("-")) >= digits:
            raise ValueError("synthetic local integer conversion limit")
        return int(token)

    for force_limit in (False, True):
        if force_limit:
            # Keep this branch covered if the interpreter's global digit limit is disabled.
            monkeypatch.setattr(json_projection, "int", limited_integer, raising=False)
        async with _fetch_http(body) as (executor, requests):
            adapter = _native_adapter(executor)
            if field == "ignored" and status == 200:
                result = await adapter.reader.fetch(normalize_url("https://example.com"))
                assert len(result.content) == len(markdown)
                assert result == URLFetchCandidate(markdown, markdown)
            else:
                with pytest.raises(ExecutionFailure) as caught:
                    await adapter.reader.fetch(normalize_url("https://example.com"))
                # With no conversion limit, a giant numeric status remains an int and
                # fails the completed-status check. The forced opaque value fails schema.
                numeric_status = (
                    field == "status_code" and not force_limit and sys.get_int_max_str_digits() == 0
                )
                category = (
                    "provider_response"
                    if field == "ignored" or numeric_status
                    else "invalid_envelope"
                )
                assert caught.value.diagnostics["category"] == category
                _assert_fetch_http_metadata(caught.value.diagnostics, body)
        assert len(requests) == 1


@pytest.mark.parametrize("negative", [False, True])
async def test_decodo_fetch_preserves_deep_unmarked_giant_integer(
    negative: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    digits = max(sys.get_int_max_str_digits(), sys.int_info.default_max_str_digits) + 1
    number = ("-" if negative else "") + "9" * digits
    body = '{"page":' + _DEEP_JSON_PAGE + ',"counter":' + number + "}"
    for force_limit in (False, True):
        if force_limit:
            _force_fetch_decoder_depth_limit(monkeypatch, body)
        async with _fetch_http(body) as (executor, requests):
            result = await _native_adapter(executor).reader.fetch(
                normalize_url("https://example.com")
            )
        assert result == URLFetchCandidate(body, body)
        assert len(requests) == 1


async def test_decodo_fetch_does_not_treat_plain_value_error_as_page_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = json.dumps({"results": [_scrape_result(status_code=403)]})
    original_loads = json.loads

    def broken_decode(text: str | bytes | bytearray, **kwargs: Any) -> Any:
        if text == body:
            raise ValueError("PRIVATE_DECODER_FAILURE")
        return original_loads(text, **kwargs)

    monkeypatch.setattr(json, "loads", broken_decode)
    async with _fetch_http(body) as (executor, requests):
        with pytest.raises(ExecutionFailure) as caught:
            await _native_adapter(executor).reader.fetch(normalize_url("https://example.com"))
    assert caught.value.diagnostics["category"] == "invalid_envelope"
    assert caught.value.diagnostics["semantic_result"] == "unknown"
    _assert_fetch_http_metadata(caught.value.diagnostics, body)
    assert "PRIVATE_DECODER_FAILURE" not in str(caught.value)
    assert len(requests) == 1


@pytest.mark.parametrize("status", [200, 403])
async def test_decodo_fetch_decodes_once_before_response_diagnostics(
    status: int, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    markdown = "# One functional decode\n"
    body = json.dumps({"results": [_scrape_result(status_code=status, content=markdown)]})
    original_decode = scrape._fetch_content
    decodes = 0

    def counted_decode(text: str, provider: str) -> str:
        nonlocal decodes
        decodes += 1
        return original_decode(text, provider)

    monkeypatch.setattr(scrape, "_fetch_content", counted_decode)
    with json_decode_calls() as calls:
        async with _fetch_http(body) as (executor, requests):
            if status == 200:
                assert await _native_adapter(executor).reader.fetch(
                    normalize_url("https://example.com")
                ) == (URLFetchCandidate(markdown, markdown))
            else:
                with pytest.raises(ExecutionFailure):
                    await _native_adapter(executor).reader.fetch(
                        normalize_url("https://example.com")
                    )
    assert calls == []
    assert decodes == len(requests) == 1
    diagnostic, _ = assert_safe_response_diagnostic(caplog, "success" if status == 200 else "error")
    _assert_fetch_http_metadata(diagnostic, body)


async def test_decodo_fetch_retains_nonempty_outer_accepted_response(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    body = "# Direct synchronous body\n"
    async with _fetch_http(body, 202) as (executor, requests):
        assert await _native_adapter(executor).reader.fetch(
            normalize_url("https://example.com")
        ) == (URLFetchCandidate(body, body))
    assert len(requests) == 1
    diagnostic, _ = assert_safe_response_diagnostic(caplog, "success")
    _assert_fetch_http_metadata(diagnostic, body, 202)


@pytest.mark.parametrize("status", [200, 403, 202, None])
async def test_decodo_native_envelope_real_executor_and_safe_failure(
    status: int | None, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = SecretValue("[REDACTED_SECRET]")
    credential = secret.reveal()
    logger, stream = structured_test_logger("tests.decodo.envelope", secrets=[secret])
    monkeypatch.setattr(logger, "propagate", True)
    caplog.set_level(logging.DEBUG)
    calls: list[httpx.Request] = []
    markdown = "  # Private Markdown\n\nBody preserved.\n "

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "results": [
                    _scrape_result(
                        task_id="PRIVATE_TASK_MARKER" + credential,
                        content=markdown,
                        status_code=status,
                        headers={"authorization": f"Bearer {credential}"},
                        cookies=[credential],
                        error="PRIVATE_ERROR_MARKER" + credential,
                    )
                ]
            },
        )

    surfaced = ""
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        executor = HttpExecutor(
            client, RetryPolicy(3, 0, 0, 5), provider_name="decodo", logger=logger
        )
        adapter = _native_adapter(executor, secret)
        if status == 200:
            assert await adapter.reader.fetch(normalize_url("https://example.com/article")) == (
                URLFetchCandidate(markdown, markdown)
            )
        else:
            with pytest.raises(ExecutionFailure) as caught:
                await adapter.reader.fetch(normalize_url("https://example.com/article"))
            category = "invalid_envelope" if status is None else "provider_response"
            assert caught.value.diagnostics["category"] == category
            if status is None:
                assert "upstream_status" not in caught.value.diagnostics
            else:
                selected = caught.value.diagnostics["upstream_status"]
                assert isinstance(selected, DiagnosticText) and selected.text == str(status)
            surfaced = f"{caught.value}\n{caught.value!r}\n{caught.value.diagnostics!r}"
    assert len(calls) == 1
    assert calls[0].method == "POST" and calls[0].url.path == "/v1/scrape"
    assert json.loads(calls[0].content) == {"url": "https://example.com/article", "markdown": True}
    response_diagnostics = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_response_diagnostic"
    ]
    assert len(response_diagnostics) == 1
    diagnostic = response_diagnostics[0]
    assert diagnostic["http_status"] == 200
    assert diagnostic["semantic_result"] == (
        "success" if status == 200 else "unknown" if status is None else "error"
    )
    if status != 200:
        assert diagnostic["category"] == category
        assert diagnostic["response_kind"] == "object"
        if status is None:
            assert "upstream_status" not in diagnostic
        else:
            assert diagnostic["upstream_status"].text == str(status)
    logged = stream.getvalue()
    assert credential not in logged + surfaced
    assert quote(credential, safe="") not in logged + surfaced
    # Existing shared DEBUG body previews are retained; adapter diagnostics add no raw fields.
    diagnostics = without_debug_body_previews(logged) + surfaced
    for marker in (
        "PRIVATE_TASK_MARKER",
        "PRIVATE_HEADER_MARKER",
        "PRIVATE_COOKIE_MARKER",
        "PRIVATE_ERROR_MARKER",
        markdown,
    ):
        assert marker not in diagnostics
