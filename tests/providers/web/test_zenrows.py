import asyncio
import logging
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from agent_search_gateway.contracts.options import OptionError, prepare_options
from agent_search_gateway.contracts.results import KeywordSearchHit, URLFetchCandidate
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ErrorCode, ExecutionFailure
from agent_search_gateway.observability import (
    DiagnosticText,
    KeyValueFormatter,
    SecretRedactor,
    SecretValue,
)
from agent_search_gateway.providers.http import HttpExecutor, HttpStatusFailure
from agent_search_gateway.providers.native.web_common import HttpRequester
from agent_search_gateway.providers.native.zenrows.fetch import ZenRowsFetch, ZenRowsSearch
from agent_search_gateway.providers.response import ResponseContext
from agent_search_gateway.url_normalization import normalize_url
from tests.support.http import RecordingHttpExecutor
from tests.support.web_diagnostics import WebEndpoints


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize(
    ("query", "fields"),
    [
        ("js_render=", {"mode": "auto"}),
        ("mo%64e=auto", {"premium_proxy": False}),
        ("mode=auto&js_render=false", {}),
        ("premium_proxy&mode=auto", {}),
        ("mode=", {}),
        ("mode=private-marker&mode=auto", {}),
        ("ten%61nt=", {"tenant": "private-marker"}),
        ("url=private-marker", {}),
        ("u%72l=private-marker&url=", {}),
        ("api%6bey=private-marker", {}),
        ("extract", {}),
        ("response%5Ftype=private-marker", {}),
    ],
)
async def test_zenrows_direct_request_checks_fixed_query(
    stage: str, query: str, fields: dict[str, object]
) -> None:
    executor = RecordingHttpExecutor(
        json_responses=[{"parsed": {"organic_results": []}}], text_responses=["article"]
    )
    web = ZenRowsSearch(
        name="zenrows",
        api_url=f"https://zenrows.test?{query}",
        secret=SecretValue("secret"),
        http_executor=executor,
    )
    reader = ZenRowsFetch(
        name="zenrows",
        api_url=f"https://zenrows.test?{query}",
        secret=SecretValue("secret"),
        http_executor=executor,
    )
    options = prepare_options(
        web.search_policy if stage == "search" else reader.fetch_policy, {}, fields
    )
    with pytest.raises(OptionError) as error:
        if stage == "search":
            await web.search("topic", effective_options=options)
        else:
            await reader.fetch(normalize_url("https://page.test"), effective_options=options)
    assert "private-marker" not in str(error.value)
    assert not executor.requests


@pytest.mark.parametrize("api_url", ["https://api.zenrows.test", "https://api.zenrows.test/"])
@pytest.mark.parametrize(
    "query", ["asyncio documentation", "异步", "C++ & x=50%?", "异步 C++ & x=50%?"]
)
async def test_zenrows_search_uses_native_extract(api_url: str, query: str) -> None:
    executor = RecordingHttpExecutor(
        json_responses=[
            {
                "html": "<html>Google results</html>",
                "parsed": {
                    "organic_results": [
                        {
                            "url": "https://example.com/asyncio",
                            "title": "Asyncio",
                            "snippet": "First result",
                        },
                        {
                            "url": "https://www.google.com/goto?url=https%3A%2F%2Fexample.net%2Fguide",
                            "title": "异步 guide",
                            "snippet": "Second result",
                        },
                    ],
                    "shopping_results": [{"url": "https://shop.example.com/"}],
                    "related_questions": [{"question": "What is asyncio?"}],
                },
            }
        ]
    )
    adapter = ZenRowsSearch(
        name="zenrows",
        api_url=api_url,
        secret=SecretValue("secret"),
        http_executor=executor,
    )

    assert await adapter.search(query) == [
        KeywordSearchHit("https://example.com/asyncio", "Asyncio", "First result"),
        KeywordSearchHit(
            "https://www.google.com/goto?url=https%3A%2F%2Fexample.net%2Fguide",
            "异步 guide",
            "Second result",
        ),
    ]
    (request,) = executor.requests
    assert request.method == "GET"
    assert request.stage == "search"
    assert request.response_mode == "json"
    outer = urlparse(request.url)
    assert outer._replace(query="").geturl() == "https://api.zenrows.test/v1/"
    params = parse_qs(outer.query, keep_blank_values=True)
    assert set(params) == {"apikey", "url", "extract"}
    assert params["apikey"] == ["secret"]
    assert params["extract"] == ["auto"]
    (google_url,) = params["url"]
    google = urlparse(google_url)
    assert google._replace(query="").geturl() == "https://www.google.com/search"
    assert parse_qs(google.query, keep_blank_values=True) == {"q": [query]}
    assert request.headers is None
    assert request.params is None
    assert request.json_body is None


@pytest.mark.parametrize("api_url", ["https://api.zenrows.test", "https://api.zenrows.test/"])
@pytest.mark.parametrize(
    "raw_url",
    [
        "https://example.com/path?a=1&b=2",
        "https://example.com/path%20name?q=C%2B%2B&x=50%25%3F&value=a%26b",
        "https://example.com/异步?q=异步&redirect=https%3A%2F%2Fexample.net%2Fguide%3Fx%3D1",
    ],
)
async def test_zenrows_fetch_uses_native_markdown(api_url: str, raw_url: str) -> None:
    markdown = "\n# page\n\nbody **with formatting**  \n\n"
    executor = RecordingHttpExecutor(text_responses=[markdown])
    adapter = ZenRowsFetch(
        name="zenrows",
        api_url=api_url,
        secret=SecretValue("secret"),
        http_executor=executor,
    )
    target = normalize_url(raw_url)

    assert await adapter.fetch(target) == URLFetchCandidate(markdown, markdown)
    (request,) = executor.requests
    assert request.method == "GET"
    assert request.stage == "fetch"
    assert request.response_mode == "text"
    outer = urlparse(request.url)
    assert (outer._replace(query="").geturl(), parse_qs(outer.query, keep_blank_values=True)) == (
        "https://api.zenrows.test/v1/",
        {
            "apikey": ["secret"],
            "url": [str(target)],
            "response_type": ["markdown"],
        },
    )
    assert request.headers is None
    assert request.params is None
    assert request.json_body is None


@pytest.mark.parametrize(("body", "status"), [("", 200), (" \n\t", 200), ("", 204)])
async def test_zenrows_fetch_rejects_empty_body(body: str, status: int) -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, text=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapter = ZenRowsFetch(
            name="zenrows",
            api_url="https://zenrows.example.test",
            secret=SecretValue("synthetic-native-key"),
            http_executor=HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="zenrows"),
        )
        with pytest.raises(ExecutionFailure, match="page body is empty") as caught:
            await adapter.fetch(normalize_url("https://example.com"))

    assert caught.value.diagnostics == {"semantic_result": "empty", "response_kind": "text"}
    assert len(requests) == 1


@pytest.mark.parametrize("api_url", ["", "   ", 1])
def test_zenrows_requires_non_empty_api_url(api_url: object) -> None:
    with pytest.raises(TypeError):
        ZenRowsSearch(
            name="zenrows",
            api_url=api_url,  # type: ignore[arg-type]
            secret=SecretValue("secret"),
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
        "zenrows",
        lambda executor: ZenRowsFetch(
            name="zenrows",
            api_url="https://zenrows.example.test",
            secret=SecretValue("PRIVATE_AUTH"),
            http_executor=executor,
        ),
        body,
        status,
        semantic,
    )


async def test_zenrows_search_absolutizes_only_exact_relative_goto() -> None:
    urls = [
        "/goto?url=https%3A%2F%2Fexample.com%2Fa%253Fb%3Fx%3D1%26y%3DC%252B%252B&source=web",
        "/goto?url=CAESAA_bb-12%3D%3D&source=web",
        "https://www.google.com/goto?url=https%3A%2F%2Fexample.net%2Fguide",
        "https://example.com/direct?a=%2F&b=+",
        "/other?url=https%3A%2F%2Fexample.com",
        "//other.example/path",
        "/goto-other?url=https%3A%2F%2Fexample.com",
        " /goto?url=https%3A%2F%2Fexample.com",
    ]
    records = [{"url": url, "title": f"Result {index}"} for index, url in enumerate(urls)]
    original_records = [dict(record) for record in records]
    executor = RecordingHttpExecutor(json_responses=[{"parsed": {"organic_results": records}}])
    adapter = ZenRowsSearch(
        name="zenrows",
        api_url="https://api.zenrows.test",
        secret=SecretValue("secret"),
        http_executor=executor,
    )

    hits = await adapter.search("query")

    assert [hit.url for hit in hits] == [
        "https://www.google.com/goto?url=https%3A%2F%2Fexample.com%2Fa%253Fb%3Fx%3D1%26y%3DC%252B%252B&source=web",
        "https://www.google.com/goto?url=CAESAA_bb-12%3D%3D&source=web",
        *urls[2:],
    ]
    assert [hit.title for hit in hits] == [f"Result {index}" for index in range(len(urls))]
    assert records == original_records
    assert len(executor.requests) == 1


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        (None, "response must be an object"),
        ([], "response must be an object"),
        ("PRIVATE_ROOT", "response must be an object"),
        ({}, "parsed must be an object"),
        ({"parsed": None}, "parsed must be an object"),
        ({"parsed": []}, "parsed must be an object"),
        ({"parsed": "PRIVATE_PARSED"}, "parsed must be an object"),
        ({"parsed": {}}, "parsed.organic_results must be an array"),
        ({"parsed": {"organic_results": None}}, "parsed.organic_results must be an array"),
        ({"parsed": {"organic_results": {}}}, "parsed.organic_results must be an array"),
        (
            {"parsed": {"organic_results": "PRIVATE_RESULTS"}},
            "parsed.organic_results must be an array",
        ),
        ({"parsed": {"organic_results": False}}, "parsed.organic_results must be an array"),
    ],
)
async def test_zenrows_search_rejects_malformed_envelope(payload: object, reason: str) -> None:
    executor = RecordingHttpExecutor(json_responses=[payload])
    adapter = ZenRowsSearch(
        name="zenrows",
        api_url="https://api.zenrows.test",
        secret=SecretValue("secret"),
        http_executor=executor,
    )

    with pytest.raises(ExecutionFailure, match=reason):
        await adapter.search("query")

    assert len(executor.requests) == 1


async def test_zenrows_search_returns_metadata_only() -> None:
    records = [
        {
            "url": "https://example.com/first",
            "title": "First",
            "snippet": "Useful snippet",
            "html": "<p>PRIVATE_HTML</p>",
            "raw_content": "PRIVATE_RAW",
            "content": "PRIVATE_CONTENT",
            "markdown": "PRIVATE_MARKDOWN",
            "error": {"code": "AUTH004", "detail": "PRIVATE_RECORD_ERROR"},
            "code": "blocked_document",
            "status": 403,
        },
        {"url": "https://example.com/missing"},
        {"url": "https://example.com/null", "title": None, "snippet": None},
        {"url": "https://example.com/bad-title", "title": []},
        {"url": "https://example.com/bad-snippet", "snippet": {}},
        {"url": "https://example.com/last", "title": None, "snippet": "Last snippet"},
    ]
    payload = {
        "html": "<html>PRIVATE_PAGE</html>",
        "parsed": {
            "organic_results": records,
            "ai_overview": {"content": "PRIVATE_AI"},
            "shopping_results": [{"url": "https://shop.example.com/"}],
            "related_questions": [{"url": "https://questions.example.com/"}],
        },
    }
    adapter = ZenRowsSearch(
        name="zenrows",
        api_url="https://api.zenrows.test",
        secret=SecretValue("secret"),
        http_executor=RecordingHttpExecutor(json_responses=[payload]),
    )

    assert await adapter.search("query") == [
        KeywordSearchHit("https://example.com/first", "First", "Useful snippet"),
        KeywordSearchHit("https://example.com/missing"),
        KeywordSearchHit("https://example.com/null"),
        KeywordSearchHit("https://example.com/last", "", "Last snippet"),
    ]


@pytest.mark.parametrize("mode", ["mixed", "empty", "all-rejected"])
async def test_zenrows_search_preserves_valid_records_and_counts(
    mode: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    rejected: list[object] = [
        None,
        {},
        {"url": " \n\t"},
        {"url": None},
        {"url": 42},
        {"url": []},
        {"url": "/goto?url=CAESAA_bb-12", "title": []},
        {"url": "/goto?url=https%3A%2F%2Fexample.com", "snippet": []},
    ]
    valid = [
        {"url": "https://example.com/first", "title": "First"},
        {"url": "/goto?url=https%3A%2F%2Fexample.com%2Fsecond", "snippet": "Second"},
        {"url": "https://example.com/third", "title": None, "snippet": None},
        {"url": "/goto?url=CAESAA_bb-12", "title": "Opaque"},
    ]
    records = [rejected[0], valid[0], *rejected[1:4], valid[1], *rejected[4:], *valid[2:]]
    if mode == "empty":
        records = []
    elif mode == "all-rejected":
        records = rejected
    executor = RecordingHttpExecutor(json_responses=[{"parsed": {"organic_results": records}}])
    adapter = ZenRowsSearch(
        name="zenrows",
        api_url="https://api.zenrows.test",
        secret=SecretValue("secret"),
        http_executor=executor,
    )

    hits = await adapter.search("query")

    assert hits == (
        [
            KeywordSearchHit("https://example.com/first", "First"),
            KeywordSearchHit(
                "https://www.google.com/goto?url=https%3A%2F%2Fexample.com%2Fsecond", "", "Second"
            ),
            KeywordSearchHit("https://example.com/third"),
            KeywordSearchHit("https://www.google.com/goto?url=CAESAA_bb-12", "Opaque"),
        ]
        if mode == "mixed"
        else []
    )
    summaries = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_candidates_summary"
    ]
    assert summaries == [
        {
            "provider": "zenrows",
            "stage": "search",
            "phase": "adapter",
            "received": len(records),
            "accepted": 4 if mode == "mixed" else 0,
            "rejected": 0 if mode == "empty" else 8,
            "rejection_counts": {} if mode == "empty" else {"invalid_record": 5, "missing_url": 3},
            "rewritten": 2 if mode == "mixed" else 0,
            "processed": len(records),
            "unprocessed": 0,
        }
    ]
    assert len(executor.requests) == 1


@pytest.mark.parametrize("code", ["AUTH004", "no_data_extracted", "blocked_document"])
@pytest.mark.parametrize("with_results", [False, True])
async def test_zenrows_search_reports_documented_failure(code: str, with_results: bool) -> None:
    payload: dict[str, object] = {
        "code": code,
        "title": "PRIVATE_TITLE",
        "detail": "PRIVATE_DETAIL",
        "type": "https://errors.example/PRIVATE_TYPE",
        "instance": "/requests/PRIVATE_INSTANCE",
    }
    if code == "AUTH004":
        payload["status"] = 402
    if with_results:
        payload["parsed"] = {"organic_results": []}
    executor = RecordingHttpExecutor(json_responses=[payload])
    adapter = ZenRowsSearch(
        name="zenrows",
        api_url="https://api.zenrows.test",
        secret=SecretValue("secret"),
        http_executor=executor,
    )

    with pytest.raises(ExecutionFailure, match="provider reported failure") as caught:
        await adapter.search("query")

    diagnostics = caught.value.diagnostics
    assert diagnostics["category"] == "provider_response"
    assert diagnostics["semantic_result"] == "error"
    assert diagnostics["response_kind"] == "object"
    upstream_code = diagnostics["upstream_code"]
    assert isinstance(upstream_code, DiagnosticText)
    assert upstream_code.text == code
    expected_fields = {"category", "semantic_result", "response_kind", "upstream_code"}
    if code == "AUTH004":
        upstream_status = diagnostics["upstream_status"]
        assert isinstance(upstream_status, DiagnosticText)
        assert upstream_status.text == "402"
        expected_fields.add("upstream_status")
    assert set(diagnostics) == expected_fields
    assert "PRIVATE_" not in str(caught.value)
    assert "PRIVATE_" not in repr(diagnostics)
    assert len(executor.requests) == 1


@pytest.mark.parametrize("status", [402, "PRIVATE_STATUS", {"nested": "PRIVATE_STATUS"}, True])
async def test_zenrows_search_reports_safe_documented_failure_diagnostics(
    status: object, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    payload = {
        "code": "AUTH004",
        "status": status,
        "title": "PRIVATE_TITLE",
        "detail": "PRIVATE_DETAIL",
        "type": "https://errors.example/PRIVATE_TYPE",
        "instance": "/requests/PRIVATE_INSTANCE",
        "parsed": {"organic_results": []},
    }
    # Defensive handling of a documented problem object, not an observed HTTP 200 contract.
    response = httpx.Response(200, json=payload)
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapter = ZenRowsSearch(
            name="zenrows",
            api_url="https://api.zenrows.test",
            secret=SecretValue("secret"),
            http_executor=HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="zenrows"),
        )
        with pytest.raises(ExecutionFailure, match="provider reported failure"):
            await adapter.search("PRIVATE_QUERY")

    diagnostics = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_response_diagnostic"
    ]
    assert len(diagnostics) == 1
    assert diagnostics[0]["category"] == "provider_response"
    assert diagnostics[0]["semantic_result"] == "error"
    assert diagnostics[0]["response_kind"] == "object"
    assert diagnostics[0]["upstream_code"].text == "AUTH004"
    if type(status) is int:
        assert diagnostics[0]["upstream_status"].text == "402"
    else:
        assert "upstream_status" not in diagnostics[0]
    formatter = KeyValueFormatter(SecretRedactor())
    rendered = "\n".join(
        formatter.format(record) for record in caplog.records if hasattr(record, "gateway_event")
    )
    assert "PRIVATE_" not in rendered
    assert "upstream_message" not in rendered
    assert "provider_candidates_summary" not in rendered
    assert len(requests) == 1


@pytest.mark.parametrize(
    ("payload", "failure_reason"),
    [
        (
            {
                "parsed": {
                    "organic_results": [{"url": "https://example.com/good", "snippet": "Useful"}]
                }
            },
            None,
        ),
        ({"parsed": {"organic_results": {}}}, "organic_results must be an array"),
        ({"code": "AUTH004", "parsed": {"organic_results": []}}, "provider reported failure"),
    ],
    ids=["success", "invalid-envelope", "documented-failure"],
)
async def test_zenrows_search_keeps_validation_when_diagnostics_fail(
    payload: object, failure_reason: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    callbacks: list[ResponseContext[object]] = []

    def broken_diagnostics(
        _self: ZenRowsSearch, response: ResponseContext[object]
    ) -> dict[str, object]:
        callbacks.append(response)
        raise RuntimeError("diagnostic-only failure")

    monkeypatch.setattr(ZenRowsSearch, "_search_response_diagnostics", broken_diagnostics)
    response = httpx.Response(200, json=payload)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as client:
        adapter = ZenRowsSearch(
            name="zenrows",
            api_url="https://api.zenrows.test",
            secret=SecretValue("secret"),
            http_executor=HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="zenrows"),
        )
        if failure_reason is None:
            assert await adapter.search("query") == [
                KeywordSearchHit("https://example.com/good", "", "Useful")
            ]
        else:
            with pytest.raises(ExecutionFailure, match=failure_reason):
                await adapter.search("query")

    [context] = callbacks
    assert context.status_code == response.status_code
    assert context.payload == payload


async def test_zenrows_search_propagates_record_cancellation(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    cancellation = asyncio.CancelledError("cancelled while mapping")

    def cancel_metadata(_value: object, _provider: str, _stage: str, _label: str) -> str:
        raise cancellation

    monkeypatch.setattr(
        "agent_search_gateway.providers.native.zenrows.fetch.optional_string", cancel_metadata
    )
    executor = RecordingHttpExecutor(
        json_responses=[{"parsed": {"organic_results": [{"url": "/goto?url=CAESAA_bb-12"}]}}]
    )
    adapter = ZenRowsSearch(
        name="zenrows",
        api_url="https://api.zenrows.test",
        secret=SecretValue("secret"),
        http_executor=executor,
    )

    with pytest.raises(asyncio.CancelledError) as caught:
        await adapter.search("query")

    assert caught.value is cancellation
    assert len(executor.requests) == 1
    assert not any(
        getattr(record, "gateway_event", None) == "provider_candidates_summary"
        for record in caplog.records
    )


def _native_adapter(
    executor: HttpRequester, secret: SecretValue | None = None
) -> WebEndpoints[ZenRowsSearch, ZenRowsFetch]:
    return WebEndpoints(
        ZenRowsSearch(
            name="zenrows",
            api_url="https://zenrows.example.test",
            secret=secret if secret is not None else SecretValue("synthetic-native-key"),
            http_executor=executor,
        ),
        ZenRowsFetch(
            name="zenrows",
            api_url="https://zenrows.example.test",
            secret=secret if secret is not None else SecretValue("synthetic-native-key"),
            http_executor=executor,
        ),
    )


def _native_response(stage: str, status: int = 200) -> httpx.Response:
    if stage == "search":
        return httpx.Response(
            status,
            json={
                "parsed": {
                    "organic_results": [{"url": "https://example.com/result", "title": "Result"}]
                }
            },
        )
    return httpx.Response(status, text="# Native page\n", headers={"content-type": "text/markdown"})


async def _native_call(
    adapter: WebEndpoints[ZenRowsSearch, ZenRowsFetch], stage: str
) -> list[KeywordSearchHit] | URLFetchCandidate:
    if stage == "search":
        return await adapter.web.search("PRIVATE_QUERY")
    return await adapter.reader.fetch(normalize_url("https://example.com/page?query=PRIVATE_QUERY"))


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize("status", [401, 402, 403, 404])
async def test_zenrows_native_http_terminal_status_does_not_retry(
    stage: str, status: int, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if status == 402:
            return httpx.Response(
                402, json={"code": "AUTH004", "status": 402, "detail": "credits exhausted"}
            )
        return _native_response(stage, status)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        executor = HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="zenrows")
        with pytest.raises(HttpStatusFailure) as caught:
            await _native_call(_native_adapter(executor), stage)

    assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    assert caught.value.status_code == status
    assert caught.value.message == f"zenrows/{stage}: HTTP status {status}"
    assert caught.value.diagnostics["http_status"] == status
    assert caught.value.diagnostics["semantic_result"] == "error"
    assert len(requests) == 1
    assert not any(
        getattr(record, "gateway_event", None) in {"http_retrying", "provider_candidates_summary"}
        for record in caplog.records
    )


@pytest.mark.parametrize(("stage", "status"), [("search", 408), ("fetch", 429), ("search", 503)])
@pytest.mark.parametrize("recover", [True, False], ids=["recovers", "exhausts"])
async def test_zenrows_native_http_retry_uses_bounded_attempts(
    stage: str, status: int, recover: bool, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _native_response(stage, 200 if recover and len(requests) == 2 else status)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        executor = HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="zenrows")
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
            assert caught.value.message == f"zenrows/{stage}: HTTP status {status}"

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
async def test_zenrows_native_transport_retry_preserves_outcome(
    stage: str, error_type: type[httpx.TransportError], recover: bool
) -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if not recover or len(requests) == 1:
            raise error_type("PRIVATE_TRANSPORT_DETAIL", request=request)
        return _native_response(stage)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        executor = HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="zenrows")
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
            assert caught.value.message == "zenrows/" + stage + ": HTTP transport failure"
            assert isinstance(caught.value.__cause__, error_type)
            assert caught.value.diagnostics == {}

    assert len(requests) == (2 if recover else 3)
    assert len({(request.method, str(request.url), request.content) for request in requests}) == 1


@pytest.mark.parametrize("stage", ["search", "fetch"])
async def test_zenrows_native_transport_cancellation_has_no_later_call(
    stage: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    cancellation = asyncio.CancelledError("cancelled native request")
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise cancellation

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        executor = HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="zenrows")
        with pytest.raises(asyncio.CancelledError) as caught:
            await _native_call(_native_adapter(executor), stage)

    assert caught.value is cancellation
    assert len(requests) == 1
    assert not any(
        getattr(record, "gateway_event", None) in {"http_retrying", "provider_candidates_summary"}
        for record in caplog.records
    )


async def test_zenrows_search_diagnostic_cancellation_propagates(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    cancellation = asyncio.CancelledError("cancelled response diagnostics")
    requests: list[httpx.Request] = []

    def cancel_diagnostics(
        _self: ZenRowsSearch, _response: ResponseContext[object]
    ) -> dict[str, object]:
        raise cancellation

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _native_response("search")

    monkeypatch.setattr(ZenRowsSearch, "_search_response_diagnostics", cancel_diagnostics)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        executor = HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="zenrows")
        with pytest.raises(asyncio.CancelledError) as caught:
            await _native_adapter(executor).web.search("PRIVATE_QUERY")

    assert caught.value is cancellation
    assert len(requests) == 1
    assert not any(
        getattr(record, "gateway_event", None) in {"http_retrying", "provider_candidates_summary"}
        for record in caplog.records
    )


async def test_scrape_binds_markdown_and_search_to_different_targets() -> None:
    from agent_search_gateway.contracts.execution import KeywordSearchProvider, URLFetchProvider
    from agent_search_gateway.providers.native.registry import builtin_definitions

    catalog = builtin_definitions()
    assert "zenrows" in catalog
    provider = catalog["zenrows"]
    endpoint = provider.endpoints["fetch"]
    assert endpoint.default_interface == "fetch"
    markdown = endpoint.bindings[endpoint.default_interface]
    extract = endpoint.bindings["web"]
    assert provider.transport_kind
    automatic = provider.transport_kind({"api_url": "https://zen.test?mode=auto"}, True)
    assert automatic == "automatic"
    for binding in (markdown, extract):
        assert binding.policy is not None
        with pytest.raises(OptionError, match="Restricted"):
            prepare_options(binding.policy, {}, {"apikey": "other"})
        for key in ("url", "extract", "response_type", "js_instructions"):
            with pytest.raises(OptionError, match="Protected"):
                prepare_options(binding.policy, {}, {key: "other"})
        with pytest.raises(OptionError, match="Incompatible"):
            prepare_options(binding.policy, {}, {"js_render": True}, transport_kinds=(automatic,))

    target = normalize_url("https://example.test/article?q=a&b=c")
    executor = RecordingHttpExecutor(
        json_responses=[{"parsed": {"organic_results": [{"url": target}]}}, {"organic": []}],
        text_responses=["# Body"],
    )
    settings = dict(
        name="zenrows",
        api_url="https://zen.test",
        secret=SecretValue("synthetic"),
        http_executor=executor,
    )
    fetch = markdown.factory(**settings)
    web = extract.factory(**settings)
    assert isinstance(fetch, URLFetchProvider) and not isinstance(fetch, KeywordSearchProvider)
    assert isinstance(web, KeywordSearchProvider) and not isinstance(web, URLFetchProvider)
    assert await fetch.fetch(target) == URLFetchCandidate("# Body", "# Body")
    assert await web.search("A & B") == [KeywordSearchHit(target)]
    with pytest.raises(ExecutionFailure):
        await web.search("invalid")
    first, second, failed = executor.requests
    assert first.method == second.method == "GET"
    assert first.response_mode == "text" and second.response_mode == failed.response_mode == "json"
    assert not second.preview_bodies and not failed.preview_bodies
    assert parse_qs(urlparse(first.url).query) == {
        "apikey": ["synthetic"],
        "url": [target],
        "response_type": ["markdown"],
    }
    assert parse_qs(urlparse(second.url).query) == {
        "apikey": ["synthetic"],
        "url": ["https://www.google.com/search?q=A+%26+B"],
        "extract": ["auto"],
    }
