import asyncio
import json
import logging
from pathlib import Path

import httpx
import pytest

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
from agent_search_gateway.providers.native.valyu import contents, search
from agent_search_gateway.providers.native.web_common import JsonRequester
from agent_search_gateway.providers.response import ResponseContext
from agent_search_gateway.url_normalization import normalize_url
from tests.support.http import RecordingJsonExecutor, recording_response_transport
from tests.support.logging import without_debug_body_previews
from tests.support.web_diagnostics import assert_safe_response_diagnostic

_SECRET = SecretValue("PRIVATE_AUTH")
_FIXTURE = Path(__file__).parents[2] / "fixtures/providers/valyu/web_search.json"


def _search(executor: JsonRequester, base: str = "https://valyu.test") -> search.ValyuSearch:
    return search.ValyuSearch(name="valyu", api_url=base, secret=_SECRET, http_executor=executor)


def _contents(executor: JsonRequester, base: str = "https://valyu.test") -> contents.ValyuContents:
    return contents.ValyuContents(
        name="valyu", api_url=base, secret=_SECRET, http_executor=executor
    )


@pytest.mark.parametrize(
    ("base", "route"),
    [
        ("https://valyu.test", "https://valyu.test/v1/search"),
        ("https://valyu.test/", "https://valyu.test/v1/search"),
        ("https://valyu.test/proxy/", "https://valyu.test/proxy/v1/search"),
    ],
)
async def test_valyu_search_posts_web_only_request(base: str, route: str) -> None:
    executor = RecordingJsonExecutor([json.loads(_FIXTURE.read_text(encoding="utf-8"))])
    adapter = _search(executor, base)
    query = "  雪？ café & C++  "
    hits = await adapter.search(query)

    [request] = executor.requests
    assert (request.method, request.url, request.stage) == ("POST", route, "search")
    assert request.headers == {"X-API-Key": _SECRET.reveal()}
    assert request.params is None
    assert request.json_body == {
        "query": query,
        "search_type": "web",
    }
    assert hits == [
        KeywordSearchHit("https://first.example.test/", "First", "First summary"),
        KeywordSearchHit("https://second.example.test/", "Second", "Second summary"),
    ]
    assert all(hit.raw_content == hit.content == "" for hit in hits)


@pytest.mark.parametrize(
    "payload",
    [
        {"results": []},
        {"success": False, "results": []},
        {"success": None, "results": []},
        {"success": 0, "results": []},
        {"success": 1, "results": []},
        {"success": 1.0, "results": []},
        {"success": "true", "results": []},
        {"success": {}, "results": []},
        {"success": [], "results": []},
        [],
        {"success": True},
        {"success": True, "results": None},
        {"success": True, "results": {}},
    ],
)
async def test_search_requires_exact_success_and_results(payload: object) -> None:
    with pytest.raises(ExecutionFailure) as caught:
        await _search(RecordingJsonExecutor([payload])).search("q")
    assert caught.value.code == ErrorCode.ALL_PROVIDERS_FAILED


@pytest.mark.parametrize(
    ("items", "expected", "reasons"),
    [
        ([], [], {}),
        ([False, {}, {"url": " "}], [], {"missing_url": 2, "invalid_record": 1}),
        (
            [
                {"url": "https://first.test"},
                {"url": 7},
                {"url": "https://bad.test", "description": []},
                {"url": "https://bad.test", "title": False},
                {"url": "https://last.test", "title": None, "description": None},
            ],
            [
                KeywordSearchHit("https://first.test", "", ""),
                KeywordSearchHit("https://last.test", "", ""),
            ],
            {"invalid_record": 3},
        ),
    ],
)
async def test_search_reports_accepted_and_rejected_candidates(
    items: list[object],
    expected: list[KeywordSearchHit],
    reasons: dict[str, int],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    payload = {"success": True, "results": items}
    assert await _search(RecordingJsonExecutor([payload])).search("q") == expected
    summaries = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_candidates_summary"
    ]
    assert summaries == [
        {
            "provider": "valyu",
            "stage": "search",
            "phase": "adapter",
            "received": len(items),
            "accepted": len(expected),
            "rejected": len(items) - len(expected),
            "processed": len(items),
            "unprocessed": 0,
            "rewritten": 0,
            "rejection_counts": reasons,
        }
    ]


@pytest.mark.parametrize(
    ("status", "body", "category", "semantic", "code"),
    [
        (200, b"not-json", "decode", "unknown", ErrorCode.PROTOCOL_ERROR),
        (403, b"{}", "http_status", "error", ErrorCode.ALL_PROVIDERS_FAILED),
        (200, b"[]", "invalid_envelope", "unknown", ErrorCode.ALL_PROVIDERS_FAILED),
        (
            200,
            b'{"success":1,"results":[]}',
            "invalid_envelope",
            "unknown",
            ErrorCode.ALL_PROVIDERS_FAILED,
        ),
        (200, b'{"success":true}', "invalid_envelope", "unknown", ErrorCode.ALL_PROVIDERS_FAILED),
        (
            200,
            b'{"success":false,"results":[]}',
            "provider_response",
            "error",
            ErrorCode.ALL_PROVIDERS_FAILED,
        ),
        (
            206,
            b'{"success":true,"warnings":["source unavailable"],"error":"partial","results":[{"url":"https://ok.test"}]}',
            None,
            "success",
            None,
        ),
    ],
)
async def test_search_classifies_http_response(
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
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="valyu")
        if code is None:
            assert await _search(executor).search("query") == [
                KeywordSearchHit("https://ok.test", "", "")
            ]
        else:
            with pytest.raises(ExecutionFailure) as caught:
                await _search(executor).search("query")
            assert caught.value.code == code
    diagnostic, _ = assert_safe_response_diagnostic(caplog, semantic)
    assert diagnostic["http_status"] == status
    if category is None:
        assert diagnostic["response_kind"] == "object"
        assert "upstream_message" not in diagnostic
    else:
        assert diagnostic["category"] == category


@pytest.mark.parametrize(
    "error",
    [
        "PRIVATE_AUTH " + "界" * 550 + "PRIVATE_TAIL",
        {"message": "PRIVATE_NESTED"},
        ["PRIVATE_LIST"],
    ],
    ids=["bounded-redacted-message", "object", "array"],
)
async def test_search_selects_only_scalar_business_error(
    caplog: pytest.LogCaptureFixture, error: object
) -> None:
    caplog.set_level(logging.DEBUG)
    payload = {
        "success": False,
        "results": [{"content": "PRIVATE_BODY"}],
        "error": error,
        "warnings": ["PRIVATE_WARNING"],
        "tx_id": "PRIVATE_TRACE",
    }
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    async with httpx.AsyncClient(transport=transport) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="valyu")
        with pytest.raises(ExecutionFailure) as caught:
            await _search(executor).search("PRIVATE_QUERY")

    assert caught.value.code == ErrorCode.ALL_PROVIDERS_FAILED
    expected = {"upstream_message": DiagnosticText(error, 512)} if isinstance(error, str) else {}
    assert {
        k: v for k, v in caught.value.diagnostics.items() if k.startswith("upstream_")
    } == expected
    [diagnostic] = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_response_diagnostic"
    ]
    assert {k: v for k, v in diagnostic.items() if k.startswith("upstream_")} == expected
    formatter = KeyValueFormatter(SecretRedactor([_SECRET]))
    rendered = without_debug_body_previews("\n".join(formatter.format(r) for r in caplog.records))
    assert "PRIVATE_" not in rendered
    if expected:
        assert "<redacted>" in rendered
        assert "upstream_message_truncated=true" in rendered


@pytest.mark.parametrize("cancelled", [False, True], ids=["ordinary-exception", "cancellation"])
async def test_search_diagnostic_exception_preserves_success_or_cancellation(
    monkeypatch: pytest.MonkeyPatch, cancelled: bool
) -> None:
    cancellation = asyncio.CancelledError()

    def unavailable(response: ResponseContext[object]) -> dict[str, object]:
        if cancelled:
            raise cancellation
        raise ValueError("diagnostic unavailable")

    monkeypatch.setattr(search, "_search_response_diagnostics", unavailable)
    response = httpx.Response(200, json={"success": True, "results": [{"url": "https://ok.test"}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="valyu")
        if cancelled:
            with pytest.raises(asyncio.CancelledError) as caught:
                await _search(executor).search("query")
            assert caught.value is cancellation
        else:
            assert await _search(executor).search("query") == [
                KeywordSearchHit("https://ok.test", "", "")
            ]


async def test_search_diagnostic_exception_preserves_business_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable(root: object) -> dict[str, object]:
        raise ValueError("diagnostic unavailable")

    monkeypatch.setattr(search, "_business_failure_diagnostics", unavailable)
    response = httpx.Response(200, json={"success": False, "results": []})
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="valyu")
        with pytest.raises(ExecutionFailure) as caught:
            await _search(executor).search("query")
    assert caught.value.code == ErrorCode.ALL_PROVIDERS_FAILED
    assert caught.value.message == "valyu/search: provider reported unsuccessful search"


async def test_valyu_fetch_uses_matching_successful_contents_result() -> None:
    fixture = _FIXTURE.with_name("contents.json")
    executor = RecordingJsonExecutor([json.loads(fixture.read_text(encoding="utf-8"))])
    url = normalize_url("https://example.test/page")
    candidate = await _contents(executor, "https://valyu.test/proxy/").fetch(url)
    [request] = executor.requests
    assert (request.method, request.url, request.stage) == (
        "POST",
        "https://valyu.test/proxy/v1/contents",
        "fetch",
    )
    assert request.headers == {"X-API-Key": _SECRET.reveal()}
    assert request.params is None
    assert request.json_body == {
        "urls": [str(url)],
        "summary": False,
        "screenshot": False,
        "async": False,
    }
    body = " \n# Verified page\n\nOriginal text.\n "
    assert candidate == URLFetchCandidate(raw_content=body, content=body)


def _contents_payload(**overrides: object) -> dict[str, object]:
    return {
        "success": True,
        "results": [
            {"url": "https://example.test/page", "status": "success", "content": "Verified"}
        ],
        **overrides,
    }


@pytest.mark.parametrize("success", [False, None, 0, 1, 1.0, "true", {}, []])
async def test_fetch_requires_exact_root_success(success: object) -> None:
    with pytest.raises(ExecutionFailure) as caught:
        await _contents(RecordingJsonExecutor([_contents_payload(success=success)])).fetch(
            normalize_url("https://example.test/page")
        )
    assert caught.value.code == ErrorCode.ALL_PROVIDERS_FAILED


@pytest.mark.parametrize(
    "status", [None, False, 1, {}, [], "", "SUCCESS", "pending", "failed", "not_found"]
)
async def test_fetch_requires_successful_matching_status(status: object) -> None:
    payload = _contents_payload(
        results=[{"url": "https://example.test/page", "status": status, "content": "Verified"}]
    )
    with pytest.raises(ExecutionFailure):
        await _contents(RecordingJsonExecutor([payload])).fetch(
            normalize_url("https://example.test/page")
        )


@pytest.mark.parametrize(
    "final_url",
    [
        None,
        False,
        1,
        {},
        [],
        "",
        "not a URL",
        "https://different.test/page",
        "https://example.test/page/",
        "https://example.test/page?new",
        "https://example.test/page#new",
        "https://example.test:443/page",
    ],
)
async def test_fetch_rejects_explicit_incompatible_final_url(final_url: object) -> None:
    payload = _contents_payload(
        results=[
            {
                "url": "https://example.test/page",
                "status": "success",
                "content": "Verified",
                "final_url": final_url,
            }
        ]
    )
    with pytest.raises(ExecutionFailure):
        await _contents(RecordingJsonExecutor([payload])).fetch(
            normalize_url("https://example.test/page")
        )


async def test_fetch_ignores_malformed_unsolicited_entries() -> None:
    payload = _contents_payload(
        results=[
            None,
            False,
            {},
            {"url": 1},
            {"url": "not a URL"},
            {"url": "https://other.test", "status": "failed", "content": {"text": "Other"}},
            {"url": "https://example.test/page", "status": "success", "content": "Verified"},
        ]
    )
    candidate = await _contents(RecordingJsonExecutor([payload])).fetch(
        normalize_url("https://example.test/page")
    )
    assert candidate == URLFetchCandidate(raw_content="Verified", content="Verified")


async def test_fetch_business_failure_retains_safe_diagnostics() -> None:
    payload = _contents_payload(success=False, error="Unable to extract")
    with pytest.raises(ExecutionFailure) as caught:
        await _contents(RecordingJsonExecutor([payload])).fetch(
            normalize_url("https://example.test/page")
        )
    assert caught.value.diagnostics["category"] == "provider_response"
    assert caught.value.diagnostics["semantic_result"] == "error"
    assert caught.value.diagnostics["upstream_message"] == DiagnosticText("Unable to extract", 512)


async def test_fetch_classifies_invalid_envelope_diagnostics(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    response = httpx.Response(200, json=_contents_payload(results=[]))
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="valyu")
        with pytest.raises(ExecutionFailure) as caught:
            await _contents(executor).fetch(normalize_url("https://example.test/page"))
    assert caught.value.diagnostics["category"] == "invalid_envelope"
    diagnostic, _ = assert_safe_response_diagnostic(caplog, "error")
    assert diagnostic["category"] == "invalid_envelope"


@pytest.mark.parametrize(
    ("status", "body", "category", "semantic", "code"),
    [
        (200, b"not-json", "decode", "unknown", ErrorCode.PROTOCOL_ERROR),
        (403, b"{}", "http_status", "error", ErrorCode.ALL_PROVIDERS_FAILED),
        (
            422,
            b'{"success":false,"results":[]}',
            "http_status",
            "error",
            ErrorCode.ALL_PROVIDERS_FAILED,
        ),
        (
            200,
            b'{"success":false,"results":[]}',
            "provider_response",
            "error",
            ErrorCode.ALL_PROVIDERS_FAILED,
        ),
        (
            200,
            b'{"success":1,"results":[]}',
            "invalid_envelope",
            "error",
            ErrorCode.ALL_PROVIDERS_FAILED,
        ),
        (
            206,
            json.dumps(_contents_payload(warnings=["partial"], error="nonfatal")).encode(),
            None,
            "success",
            None,
        ),
    ],
)
async def test_fetch_classifies_http_response(
    caplog: pytest.LogCaptureFixture,
    status: int,
    body: bytes,
    category: str | None,
    semantic: str,
    code: ErrorCode | None,
) -> None:
    caplog.set_level(logging.DEBUG)
    transport, requests = recording_response_transport(status, body)
    async with httpx.AsyncClient(transport=transport) as client:
        executor = HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="valyu")
        if code is None:
            assert await _contents(executor).fetch(
                normalize_url("https://example.test/page")
            ) == URLFetchCandidate("Verified", "Verified")
        else:
            with pytest.raises(ExecutionFailure) as caught:
                await _contents(executor).fetch(normalize_url("https://example.test/page"))
            assert caught.value.code == code
    assert len(requests) == 1
    diagnostic, _ = assert_safe_response_diagnostic(caplog, semantic)
    assert diagnostic["http_status"] == status
    if category is None:
        assert diagnostic["response_kind"] == "object"
        assert "upstream_message" not in diagnostic
    else:
        assert diagnostic["category"] == category


@pytest.mark.parametrize("status", ["failed", "not_found"])
async def test_fetch_item_failure_retains_business_diagnostics(status: str) -> None:
    payload = _contents_payload(
        results=[
            {
                "url": "https://example.test/page",
                "status": status,
                "error": "Source unavailable",
                "content": "PRIVATE_BODY",
            }
        ]
    )
    with pytest.raises(ExecutionFailure) as caught:
        await _contents(RecordingJsonExecutor([payload])).fetch(
            normalize_url("https://example.test/page")
        )
    assert caught.value.diagnostics["category"] == "provider_response"
    assert caught.value.diagnostics["upstream_status"] == DiagnosticText(status, 128)
    assert caught.value.diagnostics["upstream_message"] == DiagnosticText("Source unavailable", 512)


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        "invalid",
        1,
        {
            "results": [
                {"url": "https://example.test/page", "status": "success", "content": "Verified"}
            ]
        },
        {"success": True},
        {"success": True, "results": None},
        {"success": True, "results": {}},
        {"success": True, "results": "invalid"},
        {"success": True, "job_id": "async-job", "status": "pending"},
        _contents_payload(results=[]),
        _contents_payload(
            results=[{"url": "https://other.test", "status": "success", "content": "Other"}]
        ),
    ],
)
async def test_fetch_rejects_invalid_or_async_envelope(payload: object) -> None:
    with pytest.raises(ExecutionFailure) as caught:
        await _contents(RecordingJsonExecutor([payload])).fetch(
            normalize_url("https://example.test/page")
        )
    assert caught.value.code == ErrorCode.ALL_PROVIDERS_FAILED
    assert caught.value.diagnostics == {"category": "invalid_envelope", "semantic_result": "error"}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("url", None),
        ("url", ""),
        ("url", " "),
        ("url", False),
        ("url", 1),
        ("url", "not a URL"),
        ("url", "ftp://example.test/page"),
        ("url", "https://other.test/page"),
        ("url", "https://example.test/page#other"),
        ("url", "https://example.test:443/page"),
        ("url", "http://example.test/page"),
        ("content", None),
        ("content", ""),
        ("content", " \n\t"),
        ("content", False),
        ("content", 1),
        ("content", {"text": "Structured"}),
        ("content", []),
    ],
)
async def test_fetch_rejects_invalid_matching_identity_or_text(field: str, value: object) -> None:
    item: dict[str, object] = {
        "url": "https://example.test/page",
        "status": "success",
        "content": "Verified",
    }
    item[field] = value
    payload = _contents_payload(results=[item])
    with pytest.raises(ExecutionFailure) as caught:
        await _contents(RecordingJsonExecutor([payload])).fetch(
            normalize_url("https://example.test/page")
        )
    assert caught.value.code == ErrorCode.ALL_PROVIDERS_FAILED


@pytest.mark.parametrize("missing", ["url", "status", "content"])
async def test_fetch_rejects_missing_required_result_field(missing: str) -> None:
    item = {
        "url": "https://example.test/page",
        "status": "success",
        "content": "Verified",
        "html": "<p>Do not use this fallback</p>",
    }
    del item[missing]
    with pytest.raises(ExecutionFailure):
        await _contents(RecordingJsonExecutor([_contents_payload(results=[item])])).fetch(
            normalize_url("https://example.test/page")
        )


async def test_fetch_matches_root_path_for_result_and_final_url() -> None:
    target = normalize_url("https://example.test?lang=en#top")
    echoed = "https://example.test/?lang=en#top"
    payload = _contents_payload(
        results=[{"url": echoed, "final_url": echoed, "status": "success", "content": "Verified"}]
    )
    candidate = await _contents(RecordingJsonExecutor([payload])).fetch(target)
    assert candidate == URLFetchCandidate("Verified", "Verified")


@pytest.mark.parametrize("final_url", [None, " HTTPS://EXAMPLE.TEST/page "])
async def test_fetch_accepts_existing_normalized_equivalence(final_url: str | None) -> None:
    item = {"url": " HTTPS://EXAMPLE.TEST/page ", "status": "success", "content": "  Verified\n"}
    if final_url is not None:
        item["final_url"] = final_url
    payload = _contents_payload(
        results=[
            {"url": "https://other.test", "status": "success", "content": "Other"},
            item,
            {"url": "https://last.test", "status": "success", "content": "Last"},
        ]
    )
    assert await _contents(RecordingJsonExecutor([payload])).fetch(
        normalize_url("https://example.test/page")
    ) == URLFetchCandidate("  Verified\n", "  Verified\n")


@pytest.mark.parametrize("first_status", [429, 503])
async def test_fetch_leaves_retry_to_http_executor(first_status: int) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(first_status, json={"error": "temporarily unavailable"})
        return httpx.Response(200, json=_contents_payload())

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        executor = HttpExecutor(client, RetryPolicy(2, 0, 0, 5), provider_name="valyu")
        assert await _contents(executor).fetch(
            normalize_url("https://example.test/page")
        ) == URLFetchCandidate("Verified", "Verified")
    assert [(request.method, request.url.path) for request in requests] == [
        ("POST", "/v1/contents"),
        ("POST", "/v1/contents"),
    ]
    assert requests[0].content == requests[1].content
    assert all(json.loads(request.content)["async"] is False for request in requests)


@pytest.mark.parametrize("cancelled", [False, True], ids=["ordinary-exception", "cancellation"])
async def test_fetch_diagnostic_exception_preserves_success_or_cancellation(
    monkeypatch: pytest.MonkeyPatch,
    cancelled: bool,
) -> None:
    cancellation = asyncio.CancelledError()

    def unavailable(*args: object) -> dict[str, object]:
        if cancelled:
            raise cancellation
        raise ValueError("diagnostic unavailable")

    monkeypatch.setattr(contents, "fetch_response_diagnostics", unavailable)
    response = httpx.Response(200, json=_contents_payload())
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="valyu")
        if cancelled:
            with pytest.raises(asyncio.CancelledError) as caught:
                await _contents(executor).fetch(normalize_url("https://example.test/page"))
            assert caught.value is cancellation
        else:
            assert await _contents(executor).fetch(
                normalize_url("https://example.test/page")
            ) == URLFetchCandidate("Verified", "Verified")


@pytest.mark.parametrize("item_failure", [False, True], ids=["root", "item"])
@pytest.mark.parametrize("cancelled", [False, True], ids=["ordinary-exception", "cancellation"])
async def test_fetch_business_diagnostic_exception_preserves_failure_or_cancellation(
    monkeypatch: pytest.MonkeyPatch,
    item_failure: bool,
    cancelled: bool,
) -> None:
    cancellation = asyncio.CancelledError()

    def unavailable(*args: object) -> dict[str, object]:
        if cancelled:
            raise cancellation
        raise ValueError("diagnostic unavailable")

    monkeypatch.setattr(contents, "_business_failure_diagnostics", unavailable)
    payload = (
        _contents_payload(
            results=[{"url": "https://example.test/page", "status": "failed", "error": "blocked"}]
        )
        if item_failure
        else _contents_payload(success=False, error="blocked")
    )
    response = httpx.Response(200, json=payload)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="valyu")
        if cancelled:
            with pytest.raises(asyncio.CancelledError) as caught:
                await _contents(executor).fetch(normalize_url("https://example.test/page"))
            assert caught.value is cancellation
        else:
            with pytest.raises(ExecutionFailure) as failure:
                await _contents(executor).fetch(normalize_url("https://example.test/page"))
            reason = (
                "provider reported unsuccessful contents result"
                if item_failure
                else "provider reported unsuccessful contents"
            )
            assert failure.value.message == f"valyu/fetch: {reason}"
            assert failure.value.code == ErrorCode.ALL_PROVIDERS_FAILED


@pytest.mark.parametrize("item_failure", [False, True], ids=["root", "item"])
@pytest.mark.parametrize(
    "error",
    [
        "PRIVATE_AUTH " + "界" * 550 + "PRIVATE_TAIL",
        {"message": "PRIVATE_NESTED"},
        ["PRIVATE_LIST"],
    ],
    ids=["bounded-redacted-message", "object", "array"],
)
async def test_fetch_selects_only_safe_business_diagnostics(
    caplog: pytest.LogCaptureFixture,
    item_failure: bool,
    error: object,
) -> None:
    caplog.set_level(logging.DEBUG)
    extra = {
        "error": error,
        "code": {"value": "PRIVATE_CODE"},
        "message": ["PRIVATE_MESSAGE"],
        "warnings": ["PRIVATE_WARNING"],
        "tx_id": "PRIVATE_TRACE",
        "content": "PRIVATE_BODY",
    }
    payload = (
        _contents_payload(
            results=[
                {
                    "url": "https://example.test/page",
                    "status": "not_found",
                    **extra,
                }
            ]
        )
        if item_failure
        else _contents_payload(success=False, **extra)
    )
    response = httpx.Response(200, json=payload)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="valyu")
        with pytest.raises(ExecutionFailure) as caught:
            await _contents(executor).fetch(normalize_url("https://example.test/page"))
    expected = {"upstream_message": DiagnosticText(error, 512)} if isinstance(error, str) else {}
    if item_failure:
        expected["upstream_status"] = DiagnosticText("not_found", 128)
    assert {
        k: v for k, v in caught.value.diagnostics.items() if k.startswith("upstream_")
    } == expected
    diagnostic, _ = assert_safe_response_diagnostic(caplog, "error")
    assert diagnostic["category"] == "provider_response"
    assert {k: v for k, v in diagnostic.items() if k.startswith("upstream_")} == expected
    formatter = KeyValueFormatter(SecretRedactor([_SECRET]))
    rendered = without_debug_body_previews("\n".join(formatter.format(r) for r in caplog.records))
    assert "PRIVATE_" not in rendered
    if isinstance(error, str):
        assert "<redacted>" in rendered
        assert "upstream_message_truncated=true" in rendered
