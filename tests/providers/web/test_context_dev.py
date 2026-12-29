import json
import logging
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.results import KeywordSearchHit, URLFetchCandidate
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ErrorCode, ExecutionFailure
from agent_search_gateway.observability import (
    DiagnosticText,
    KeyValueFormatter,
    SecretRedactor,
    SecretValue,
)
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.context_dev import search, web_scrape
from agent_search_gateway.providers.native.pooled import PooledWebProvider
from agent_search_gateway.providers.native.web_common import JsonRequester
from agent_search_gateway.providers.response import ResponseContext
from agent_search_gateway.runtime.bindings import build_bindings
from agent_search_gateway.url_normalization import normalize_url
from tests.support.http import RecordingJsonExecutor
from tests.support.live_config import provider_template
from tests.support.logging import without_debug_body_previews
from tests.support.native_config import resolve_with_postprocessor
from tests.support.web_diagnostics import assert_safe_response_diagnostic

# Synthetic POST /v1/search samples based on the Search API and web index examples:
# https://docs.context.dev/api-reference/web-scraping/search.md
# https://docs.context.dev/search/web
# results[].url and title pass through, description supplies snippet. No body is cached.
_FIXTURE = Path(__file__).parents[2] / "fixtures/providers/context_dev/search.json"
_SCRAPE_FIXTURE = _FIXTURE.with_name("scrape.json")
_TARGET = normalize_url("https://example.test/guide")


async def test_search_posts_to_v1_search_with_the_original_selector() -> None:
    key = InstanceKey("context_dev", "web_search")
    provider = provider_template(key.provider)
    for row in provider["instances"]:
        row["enabled"] = True
    token = "fixture"
    config = resolve_with_postprocessor(
        {"providers": {key.provider: provider}}, {"CONTEXT_DEV_API_KEY": token}
    )
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=_FIXTURE.read_bytes())

    bindings = await build_bindings(
        config,
        http_client_factory=lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        bound = bindings.search_view[key]
        assert isinstance(bound.target, PooledWebProvider)
        hits = await bound.target.search("graph")
        [request] = requests
        assert str(request.url) == "https://api.context.dev/v1/search"
        assert bound.resolved.endpoint == "search"
        assert InstanceKey("context_dev", "web_scrape") in bindings.fetch_view
        assert request.method == "POST"
        assert request.headers["Authorization"] == f"Bearer {token}"
        assert json.loads(request.content) == {"query": "graph"}
        assert hits == [
            KeywordSearchHit("https://example.test/first", "First", "First description"),
            KeywordSearchHit("https://example.test/second", "Second", "Second description"),
        ]
    finally:
        await bindings.aclose()


def _search_adapter(
    executor: JsonRequester, base: str = "https://api.test"
) -> search.ContextDevWebSearch:
    return search.ContextDevWebSearch(
        name="context_dev", api_url=base, secret=SecretValue("PRIVATE_AUTH"), http_executor=executor
    )


def _fetch_adapter(
    executor: JsonRequester, base: str = "https://api.test"
) -> web_scrape.ContextDevWebScrape:
    return web_scrape.ContextDevWebScrape(
        name="context_dev", api_url=base, secret=SecretValue("PRIVATE_AUTH"), http_executor=executor
    )


@pytest.mark.parametrize(
    "base", ["https://api.test", "https://api.test/", "https://api.test/prefix/"]
)
async def test_context_dev_search_posts_metadata_only_request(base: str) -> None:
    executor = RecordingJsonExecutor([json.loads(_FIXTURE.read_text(encoding="utf-8"))])
    adapter = _search_adapter(executor, base)
    query = "  雪 • café?!  "
    hits = await adapter.search(query)

    [request] = executor.requests
    assert (request.method, request.url, request.stage) == (
        "POST",
        base.rstrip("/") + "/v1/search",
        "search",
    )
    assert request.headers == {"Authorization": "Bearer PRIVATE_AUTH"}
    assert request.params is None
    assert request.json_body == {"query": query}
    assert "markdownOptions" not in request.json_body
    assert "highlightsOptions" not in request.json_body
    assert hits == [
        KeywordSearchHit("https://example.test/first", "First", "First description"),
        KeywordSearchHit("https://example.test/second", "Second", "Second description"),
    ]
    assert all(hit.raw_content == hit.content == "" for hit in hits)


@pytest.mark.parametrize("query", ["", "雪" * 501], ids=["empty", "above_limit"])
async def test_context_dev_search_rejects_out_of_range_query_before_http(query: str) -> None:
    executor = RecordingJsonExecutor([{"results": []}])
    with pytest.raises(ExecutionFailure) as caught:
        await _search_adapter(executor).search(query)
    assert caught.value.code == ErrorCode.ALL_PROVIDERS_FAILED
    assert executor.requests == []


@pytest.mark.parametrize("size", [1, 500])
async def test_context_dev_search_passes_boundary_query_unchanged(size: int) -> None:
    executor = RecordingJsonExecutor([{"results": []}])
    query = "雪" * size
    assert await _search_adapter(executor).search(query) == []
    [request] = executor.requests
    assert request.json_body == {"query": query}


@pytest.mark.parametrize("payload", [[], {}, {"results": None}, {"results": {}}])
async def test_context_dev_search_requires_results_array(payload: object) -> None:
    with pytest.raises(ExecutionFailure) as caught:
        await _search_adapter(RecordingJsonExecutor([payload])).search("q")
    assert caught.value.code == ErrorCode.ALL_PROVIDERS_FAILED


@pytest.mark.parametrize(
    ("items", "hits", "reasons"),
    [
        ([], [], {}),
        (
            [False, {}, {"url": "  "}, {"url": 7}],
            [],
            {"invalid_record": 2, "missing_url": 2},
        ),
        (
            [
                {"url": "https://first.test/", "markdown": 9, "highlights": {"bad": True}},
                {},
                {"url": "https://bad.test/", "description": []},
                {"url": "https://bad.test/", "title": False},
                {"url": "https://last.test/", "title": None, "description": None},
            ],
            [
                KeywordSearchHit("https://first.test/", "", ""),
                KeywordSearchHit("https://last.test/", "", ""),
            ],
            {"invalid_record": 2, "missing_url": 1},
        ),
    ],
)
async def test_context_dev_search_preserves_partial_hits_and_counts(
    caplog: pytest.LogCaptureFixture,
    items: list[object],
    hits: list[KeywordSearchHit],
    reasons: dict[str, int],
) -> None:
    caplog.set_level(logging.DEBUG)
    payload = {"partial": True, "results": items}
    assert await _search_adapter(RecordingJsonExecutor([payload])).search("q") == hits
    summaries = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_candidates_summary"
    ]
    assert summaries == [
        {
            "provider": "context_dev",
            "stage": "search",
            "phase": "adapter",
            "received": len(items),
            "processed": len(items),
            "unprocessed": 0,
            "accepted": len(hits),
            "rejected": len(items) - len(hits),
            "rejection_counts": reasons,
            "rewritten": 0,
        }
    ]


@pytest.mark.parametrize(
    ("failure", "attempts"), [(401, 1), (404, 1), ("timeout", 2), ("decode", 1)]
)
async def test_search_failures_never_fall_back_to_the_previous_route(
    failure: int | str, attempts: int
) -> None:
    paths: list[str] = []

    def fail(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if failure == "timeout":
            raise httpx.ReadTimeout("unavailable", request=request)
        if failure == "decode":
            return httpx.Response(200, content=b"not JSON")
        assert isinstance(failure, int)
        return httpx.Response(failure)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as client:
        executor = HttpExecutor(client, RetryPolicy(2, 0, 0, 5), provider_name="context_dev")
        with pytest.raises(ExecutionFailure):
            await _search_adapter(executor, "https://api.test/prefix/").search("graph")
    assert paths == ["/prefix/v1/search"] * attempts


async def test_context_dev_search_rejects_explicit_business_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    # https://docs.context.dev/optimization/troubleshooting.md
    # Simulate the documented quota error in a 2xx envelope with misleading results.
    payload = {
        "error_code": "USAGE_EXCEEDED",
        "message": "usage exceeded",
        "request_id": "00000000-0000-4000-8000-000000000002",
        "results": [{"url": "https://example.test/", "markdown": "PRIVATE_BODY"}],
    }
    response = httpx.Response(200, json=payload)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="context_dev")
        with pytest.raises(ExecutionFailure) as caught:
            await _search_adapter(executor).search("PRIVATE_QUERY")
    assert caught.value.code == ErrorCode.ALL_PROVIDERS_FAILED
    code = caught.value.diagnostics["upstream_code"]
    assert isinstance(code, DiagnosticText)
    assert code.text == "USAGE_EXCEEDED"
    selected = caught.value.diagnostics["upstream_message"]
    assert isinstance(selected, DiagnosticText)
    assert selected.text == "usage exceeded"
    formatter = KeyValueFormatter(SecretRedactor([SecretValue("PRIVATE_AUTH")]))
    rendered = without_debug_body_previews("\n".join(formatter.format(r) for r in caplog.records))
    assert str(payload["request_id"]) not in rendered
    assert "PRIVATE_" not in rendered


@pytest.mark.parametrize(
    ("status", "body", "category", "semantic", "code"),
    [
        (200, b"bad-json", "decode", "unknown", ErrorCode.PROTOCOL_ERROR),
        (200, b'{"results":null}', "invalid_envelope", "unknown", ErrorCode.ALL_PROVIDERS_FAILED),
        (
            200,
            b'{"error_code":"INVALID_INPUT","message":"invalid input"}',
            "provider_response",
            "error",
            ErrorCode.ALL_PROVIDERS_FAILED,
        ),
        (403, b'{"message":"forbidden"}', "http_status", "error", ErrorCode.ALL_PROVIDERS_FAILED),
        (200, b'{"partial":true,"results":[]}', None, "success", None),
    ],
)
async def test_context_dev_search_classifies_http_response(
    caplog: pytest.LogCaptureFixture,
    status: int,
    body: bytes,
    category: str | None,
    semantic: str,
    code: ErrorCode | None,
) -> None:
    caplog.set_level(logging.DEBUG)
    response = httpx.Response(status, content=body)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="context_dev")
        if code is None:
            assert await _search_adapter(executor).search("q") == []
        else:
            with pytest.raises(ExecutionFailure) as caught:
                await _search_adapter(executor).search("q")
            assert caught.value.code == code
    diagnostic, _ = assert_safe_response_diagnostic(caplog, semantic)
    assert diagnostic["http_status"] == status
    if category is None:
        assert diagnostic["response_kind"] == "object"
    else:
        assert diagnostic["category"] == category
    if category == "provider_response":
        upstream_code = diagnostic["upstream_code"]
        assert isinstance(upstream_code, DiagnosticText)
        assert upstream_code.text == "INVALID_INPUT"


async def test_context_dev_search_diagnostic_exception_preserves_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable(response: ResponseContext[object]) -> dict[str, object]:
        raise ValueError("diagnostics unavailable")

    monkeypatch.setattr(search, "_search_response_diagnostics", unavailable)
    url = "https://example.test/"
    response = httpx.Response(200, json={"results": [{"url": url}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="context_dev")
        assert await _search_adapter(executor).search("q") == [KeywordSearchHit(url, "", "")]


async def test_context_dev_search_diagnostic_exception_preserves_business_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable(root: object) -> dict[str, object]:
        raise ValueError("diagnostics unavailable")

    monkeypatch.setattr(search, "_error_fields", unavailable)
    response = httpx.Response(200, json={"error_code": "INVALID_INPUT", "message": "wrong input"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="context_dev")
        with pytest.raises(ExecutionFailure) as caught:
            await _search_adapter(executor).search("q")
    assert caught.value.message == "context_dev/search: provider reported failure"


async def test_context_dev_fetch_requires_markdown_success() -> None:
    executor = RecordingJsonExecutor([json.loads(_SCRAPE_FIXTURE.read_text(encoding="utf-8"))])
    candidate = await _fetch_adapter(executor, "https://api.test/prefix/").fetch(_TARGET)
    [request] = executor.requests
    assert (request.method, request.url, request.stage) == (
        "POST",
        "https://api.test/prefix/v1/web/scrape",
        "fetch",
    )
    assert request.headers == {"Authorization": "Bearer PRIVATE_AUTH"}
    assert request.params is None
    assert request.json_body == {
        "url": str(_TARGET),
        "formats": {"markdown": True},
    }
    markdown = "# Guide\n\n  Context example.\n"
    assert candidate == URLFetchCandidate(raw_content=markdown, content=markdown)


@pytest.mark.parametrize(
    ("requested", "echoed"),
    [
        ("https://example.test", "https://example.test/"),
        ("https://example.test/", "https://example.test"),
    ],
)
async def test_context_dev_fetch_accepts_equivalent_root_paths(requested: str, echoed: str) -> None:
    payload = {"url": echoed, "markdown": {"success": True, "data": "Guide"}}
    candidate = await _fetch_adapter(RecordingJsonExecutor([payload])).fetch(
        normalize_url(requested)
    )
    assert candidate == URLFetchCandidate("Guide", "Guide")


@pytest.mark.parametrize(
    "echoed",
    [
        "https://other.test/?q=1#top",
        "https://example.test:443/?q=1#top",
        "https://example.test/other?q=1#top",
        "https://example.test/?q=2#top",
        "https://example.test/?q=1#other",
    ],
)
async def test_context_dev_fetch_preserves_other_root_url_components(echoed: str) -> None:
    target = normalize_url("https://example.test?q=1#top")
    payload = {"url": echoed, "markdown": {"success": True, "data": "Unrelated body"}}
    with pytest.raises(ExecutionFailure):
        await _fetch_adapter(RecordingJsonExecutor([payload])).fetch(target)


@pytest.mark.parametrize(
    "status",
    [
        {},
        {"success": None},
        {"success": False},
        {"success": 1},
        {"success": "true"},
        {"success": []},
        {"success": {}},
    ],
)
async def test_context_dev_fetch_requires_boolean_markdown_success(
    status: dict[str, object],
) -> None:
    payload = {
        "url": str(_TARGET),
        "markdown": {"data": "unverified body", **status},
        "html": {"success": True, "data": "<p>unrequested</p>"},
    }
    executor = RecordingJsonExecutor([payload])
    with pytest.raises(ExecutionFailure) as caught:
        await _fetch_adapter(executor).fetch(_TARGET)
    assert caught.value.code == ErrorCode.ALL_PROVIDERS_FAILED
    assert len(executor.requests) == 1


@pytest.mark.parametrize(
    "identity",
    [
        {},
        {"url": None},
        {"url": 7},
        {"url": "  "},
        {"url": "invalid"},
        {"url": "https://example.test/elsewhere"},
        {"url": "https://elsewhere.test/guide"},
    ],
)
async def test_context_dev_fetch_checks_final_url(identity: dict[str, object]) -> None:
    payload = {**identity, "markdown": {"success": True, "data": "unrelated body"}}
    with pytest.raises(ExecutionFailure) as caught:
        await _fetch_adapter(RecordingJsonExecutor([payload])).fetch(_TARGET)
    assert caught.value.code == ErrorCode.ALL_PROVIDERS_FAILED


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        "invalid",
        {"url": str(_TARGET)},
        *[{"url": str(_TARGET), "markdown": invalid} for invalid in (None, [0], "body")],
        {"url": str(_TARGET), "markdown": {"success": True}},
        *[
            {"url": str(_TARGET), "markdown": {"success": True, "data": invalid}}
            for invalid in (None, "", " \n", 7, {"text": "body"})
        ],
        {"url": str(_TARGET), "markdown": {"data": "body"}},
        {"url": str(_TARGET), "markdown": {"success": 1, "data": "body"}},
    ],
)
async def test_context_dev_fetch_classifies_invalid_envelopes(payload: object) -> None:
    with pytest.raises(ExecutionFailure) as caught:
        await _fetch_adapter(RecordingJsonExecutor([payload])).fetch(_TARGET)
    assert caught.value.diagnostics == {"category": "invalid_envelope", "semantic_result": "error"}


@pytest.mark.parametrize("root_error", [False, True], ids=["markdown", "root"])
@pytest.mark.parametrize("nested", [False, True], ids=["scalar", "nested"])
async def test_context_dev_fetch_classifies_only_documented_business_errors(
    root_error: bool, nested: bool
) -> None:
    error = {
        "error_code": {"inner": "PRIVATE_CODE"} if nested else "SCRAPE_FAILED",
        "message": ["PRIVATE_MESSAGE"] if nested else "target blocked",
        "trace": "PRIVATE_TRACE",
    }
    payload = (
        error
        if root_error
        else {
            "url": str(_TARGET),
            "markdown": {"success": False, "data": "PRIVATE_BODY", **error},
            "html": {"success": True, "data": "PRIVATE_HTML"},
        }
    )
    with pytest.raises(ExecutionFailure) as caught:
        await _fetch_adapter(RecordingJsonExecutor([payload])).fetch(_TARGET)
    fields = caught.value.diagnostics
    assert fields["category"] == "provider_response"
    assert fields["semantic_result"] == "error"
    selected = {k: v.text for k, v in fields.items() if isinstance(v, DiagnosticText)}
    expected = (
        {} if nested else {"upstream_code": "SCRAPE_FAILED", "upstream_message": "target blocked"}
    )
    assert selected == expected
    assert set(fields) == {"category", "semantic_result", *expected}


@pytest.mark.parametrize(
    ("status", "body", "category", "semantic", "code"),
    [
        (200, b"not-json", "decode", "unknown", ErrorCode.PROTOCOL_ERROR),
        (
            200,
            b'{"url":"https://other.test/"}',
            "invalid_envelope",
            "error",
            ErrorCode.ALL_PROVIDERS_FAILED,
        ),
        (
            200,
            b'{"url":"https://example.test/guide","markdown":{"success":false,'
            b'"error_code":"SCRAPE_FAILED","message":"target blocked"}}',
            "provider_response",
            "error",
            ErrorCode.ALL_PROVIDERS_FAILED,
        ),
        (403, b'{"message":"forbidden"}', "http_status", "error", ErrorCode.ALL_PROVIDERS_FAILED),
        (200, None, None, "success", None),
    ],
)
async def test_context_dev_fetch_classifies_http_response(
    caplog: pytest.LogCaptureFixture,
    status: int,
    body: bytes | None,
    category: str | None,
    semantic: str,
    code: ErrorCode | None,
) -> None:
    caplog.set_level(logging.DEBUG)
    response = httpx.Response(
        status, content=body if body is not None else _SCRAPE_FIXTURE.read_bytes()
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="context_dev")
        if code is None:
            assert (
                await _fetch_adapter(executor).fetch(_TARGET)
            ).content == "# Guide\n\n  Context example.\n"
        else:
            with pytest.raises(ExecutionFailure) as caught:
                await _fetch_adapter(executor).fetch(_TARGET)
            assert caught.value.code == code
    fields, _ = assert_safe_response_diagnostic(caplog, semantic)
    assert fields["http_status"] == status
    if category is None:
        assert fields["response_kind"] == "object"
    else:
        assert fields["category"] == category
    if category == "provider_response":
        message = fields["upstream_message"]
        assert isinstance(message, DiagnosticText)
        assert message.text == "target blocked"


async def test_context_dev_fetch_accepts_markdown_when_another_format_fails() -> None:
    payload = {
        "url": str(_TARGET),
        "isPartial": True,
        "markdown": {"success": True, "data": "verified body"},
        "html": {"success": False, "error_code": "FAILED", "message": "HTML unavailable"},
    }
    candidate = await _fetch_adapter(RecordingJsonExecutor([payload])).fetch(_TARGET)
    assert candidate == URLFetchCandidate("verified body", "verified body")


@pytest.mark.parametrize("invalid", [False, True], ids=["valid", "business_failure"])
async def test_context_dev_fetch_diagnostic_exception_preserves_outcome(
    monkeypatch: pytest.MonkeyPatch, invalid: bool
) -> None:
    def unavailable(*args: object) -> dict[str, object]:
        raise ValueError("diagnostics unavailable")

    payload = json.loads(_SCRAPE_FIXTURE.read_text(encoding="utf-8"))
    if invalid:
        payload["markdown"] = {"success": False, "message": "target blocked"}
        monkeypatch.setattr(web_scrape, "_error_fields", unavailable)
    else:
        monkeypatch.setattr(web_scrape, "fetch_response_diagnostics", unavailable)
    response = httpx.Response(200, json=payload)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="context_dev")
        if invalid:
            with pytest.raises(ExecutionFailure) as caught:
                await _fetch_adapter(executor).fetch(_TARGET)
            assert (
                caught.value.message
                == "context_dev/fetch: provider reported unsuccessful Markdown scrape"
            )
        else:
            assert (
                await _fetch_adapter(executor).fetch(_TARGET)
            ).content == "# Guide\n\n  Context example.\n"


async def test_context_dev_fetch_leaves_retry_to_http_executor() -> None:
    requests: list[httpx.Request] = []

    def unavailable(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise httpx.ConnectError("temporarily unavailable", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(unavailable)) as client:
        executor = HttpExecutor(client, RetryPolicy(2, 0, 0, 5), provider_name="context_dev")
        with pytest.raises(ExecutionFailure) as caught:
            await _fetch_adapter(executor).fetch(_TARGET)
    assert caught.value.code == ErrorCode.ALL_PROVIDERS_FAILED
    assert [(request.method, request.url.path) for request in requests] == [
        ("POST", "/v1/web/scrape"),
        ("POST", "/v1/web/scrape"),
    ]
