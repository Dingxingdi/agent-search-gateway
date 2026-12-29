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
from agent_search_gateway.providers.native.nimble import extract, search
from agent_search_gateway.providers.native.pooled import PooledWebProvider
from agent_search_gateway.providers.native.web_common import JsonRequester
from agent_search_gateway.providers.response import ResponseContext
from agent_search_gateway.runtime.bindings import build_bindings
from agent_search_gateway.url_normalization import normalize_url
from tests.support.http import RecordingJsonExecutor, recording_response_transport
from tests.support.live_config import provider_template
from tests.support.logging import without_debug_body_previews
from tests.support.native_config import resolve_with_postprocessor
from tests.support.web_diagnostics import assert_safe_response_diagnostic

_FIXTURE = Path(__file__).parents[2] / "fixtures/providers/nimble/search.json"
_EXTRACT_FIXTURE = _FIXTURE.with_name("extract.json")
_TARGET = normalize_url("https://example.test/guide")
_SUCCESS = {"status": "success", "url": str(_TARGET)}


@pytest.mark.parametrize("operation", ["search", "extract"])
@pytest.mark.parametrize(
    ("failure", "attempts"), [(None, 1), (401, 1), (404, 1), ("timeout", 2), ("decode", 1)]
)
async def test_nimble_template_routes_and_credential_fallback(
    operation: str, failure: int | str | None, attempts: int
) -> None:
    provider = provider_template("nimble")
    for row in provider["instances"]:
        row["enabled"] = True
    provider["credentials"].append(
        {"api_url": "https://gateway.test/prefix/", "api_key_env": "SECOND"}
    )
    config = resolve_with_postprocessor(
        {
            "providers": {"nimble": provider},
            "retry": {"max_attempts": 2, "base_delay_seconds": 0.001},
        },
        {"NIMBLE_API_KEY": "first", "SECOND": "second"},
    )
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if failure and request.url.host != "gateway.test":
            if failure == "timeout":
                raise httpx.ReadTimeout("unavailable", request=request)
            if failure == "decode":
                return httpx.Response(200, content=b"not JSON")
            assert isinstance(failure, int)
            return httpx.Response(failure)
        fixture = _FIXTURE if operation == "search" else _EXTRACT_FIXTURE
        return httpx.Response(200, content=fixture.read_bytes())

    bindings = await build_bindings(
        config,
        http_client_factory=lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        assert not requests
        if operation == "search":
            web = bindings.search_view[InstanceKey("nimble", "search")].target
            assert isinstance(web, PooledWebProvider)
            assert await web.search("graph") == [
                KeywordSearchHit("https://first.example.test/", "First title", "First description"),
                KeywordSearchHit(
                    "https://second.example.test/", "Second title", "Second description"
                ),
            ]
            body = {"query": "graph", "full_content": False, "include_answer": False}
            route = "/v2/search"
        else:
            fetch = bindings.fetch_view[InstanceKey("nimble", "extract")].fetch_provider()
            markdown = "# Guide\n\n  Example code.\n"
            assert await fetch.fetch(_TARGET) == URLFetchCandidate(markdown, markdown)
            body = {"url": str(_TARGET), "formats": ["markdown"]}
            route = "/v2/extract"
    finally:
        await bindings.aclose()

    expected = [("https://api.nimbleway.com" + route, "Bearer first")] * attempts
    if failure:
        expected.append(("https://gateway.test/prefix" + route, "Bearer second"))
    assert [(str(req.url), req.headers["Authorization"]) for req in requests] == expected
    for request in requests:
        assert request.method == "POST"
        assert json.loads(request.content) == body


def _search_adapter(
    executor: JsonRequester, base: str = "https://nimble.example.test"
) -> search.NimbleSearch:
    return search.NimbleSearch(
        name="nimble", api_url=base, secret=SecretValue("PRIVATE_AUTH"), http_executor=executor
    )


def _fetch_adapter(
    executor: JsonRequester, base: str = "https://nimble.example.test"
) -> extract.NimbleExtract:
    return extract.NimbleExtract(
        name="nimble", api_url=base, secret=SecretValue("PRIVATE_AUTH"), http_executor=executor
    )


@pytest.mark.parametrize(
    ("base", "route"),
    [
        ("https://nimble.example.test", "https://nimble.example.test/v2/search"),
        ("https://nimble.example.test/", "https://nimble.example.test/v2/search"),
        ("https://nimble.example.test/prefix/", "https://nimble.example.test/prefix/v2/search"),
    ],
)
async def test_nimble_search_posts_metadata_only_request(base: str, route: str) -> None:
    executor = RecordingJsonExecutor([json.loads(_FIXTURE.read_text(encoding="utf-8"))])
    adapter = _search_adapter(executor, base)
    query = "  café！ 雪?  "
    hits = await adapter.search(query)

    [request] = executor.requests
    assert (request.method, request.url, request.stage) == ("POST", route, "search")
    assert request.headers == {"Authorization": "Bearer PRIVATE_AUTH"}
    assert request.params is None
    assert request.json_body == {
        "query": query,
        "full_content": False,
        "include_answer": False,
    }
    assert hits == [
        KeywordSearchHit("https://first.example.test/", "First title", "First description"),
        KeywordSearchHit("https://second.example.test/", "Second title", "Second description"),
    ]
    assert all(hit.raw_content == hit.content == "" for hit in hits)


@pytest.mark.parametrize("metadata", [{}, {"title": None, "description": None}])
async def test_nimble_search_accepts_optional_metadata(metadata: dict[str, object]) -> None:
    url = "https://example.test/"
    adapter = _search_adapter(RecordingJsonExecutor([{"results": [{"url": url, **metadata}]}]))
    assert await adapter.search("query") == [KeywordSearchHit(url, "", "")]


async def test_nimble_search_ignores_unsolicited_content() -> None:
    url = "https://example.test/"
    payload = {"answer": {"text": "unrequested"}, "results": [{"url": url, "content": [42]}]}
    assert await _search_adapter(RecordingJsonExecutor([payload])).search("q") == [
        KeywordSearchHit(url, "", "")
    ]


@pytest.mark.parametrize("payload", [[], {}, {"results": None}, {"results": {}}])
async def test_nimble_search_requires_results_array(payload: object) -> None:
    with pytest.raises(ExecutionFailure) as caught:
        await _search_adapter(RecordingJsonExecutor([payload])).search("q")
    assert caught.value.code == ErrorCode.ALL_PROVIDERS_FAILED


async def test_nimble_search_retains_valid_neighbors() -> None:
    first, last = "https://first.example.test/", "https://last.example.test/"
    results = [
        {"url": first},
        None,
        {},
        {"url": " "},
        {"url": 3},
        {"url": first, "title": False},
        {"url": first, "description": []},
        {"url": last},
    ]
    assert await _search_adapter(RecordingJsonExecutor([{"results": results}])).search("q") == [
        KeywordSearchHit(first, "", ""),
        KeywordSearchHit(last, "", ""),
    ]


@pytest.mark.parametrize(
    ("items", "accepted", "reasons"),
    [
        ([], 0, {}),
        (
            [None, {}, {"url": ""}, {"url": "u", "title": []}],
            0,
            {"invalid_record": 2, "missing_url": 2},
        ),
        ([{"url": "https://ok.test/"}, {"url": 7}], 1, {"invalid_record": 1}),
    ],
)
async def test_nimble_search_reports_one_candidate_summary(
    caplog: pytest.LogCaptureFixture,
    items: list[object],
    accepted: int,
    reasons: dict[str, int],
) -> None:
    caplog.set_level(logging.DEBUG)
    hits = await _search_adapter(RecordingJsonExecutor([{"results": items}])).search("q")
    assert len(hits) == accepted
    summaries = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_candidates_summary"
    ]
    assert summaries == [
        {
            "provider": "nimble",
            "stage": "search",
            "phase": "adapter",
            "received": len(items),
            "accepted": accepted,
            "rejected": len(items) - accepted,
            "rejection_counts": reasons,
            "processed": len(items),
            "unprocessed": 0,
            "rewritten": 0,
        }
    ]


@pytest.mark.parametrize(
    ("status", "body", "category", "semantic", "code"),
    [
        (200, b"not-json", "decode", "unknown", ErrorCode.PROTOCOL_ERROR),
        (200, b'{"results":null}', "invalid_envelope", "unknown", ErrorCode.ALL_PROVIDERS_FAILED),
        (200, b"[]", "invalid_envelope", "unknown", ErrorCode.ALL_PROVIDERS_FAILED),
        (
            401,
            b'{"message":"access denied"}',
            "http_status",
            "error",
            ErrorCode.ALL_PROVIDERS_FAILED,
        ),
        (200, b'{"results":[]}', None, "success", None),
    ],
)
async def test_nimble_search_classifies_http_response(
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
        executor = HttpExecutor(client, RetryPolicy(2, 0, 0, 5), provider_name="nimble")
        if code is None:
            assert await _search_adapter(executor).search("query") == []
        else:
            with pytest.raises(ExecutionFailure) as caught:
                await _search_adapter(executor).search("query")
            assert caught.value.code == code
            if status == 401:
                assert caught.value.message == "nimble/search: HTTP status 401"
    assert len(requests) == 1
    diagnostic, _ = assert_safe_response_diagnostic(caplog, semantic)
    assert diagnostic["http_status"] == status
    if category:
        assert diagnostic["category"] == category
    else:
        assert diagnostic["response_kind"] == "object"


async def test_nimble_search_diagnostic_exception_preserves_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable(response: ResponseContext[object]) -> dict[str, object]:
        raise ValueError("diagnostics unavailable")

    monkeypatch.setattr(search, "_search_response_diagnostics", unavailable)
    url = "https://example.test/"
    response = httpx.Response(200, json={"results": [{"url": url}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="nimble")
        assert await _search_adapter(executor).search("query") == [KeywordSearchHit(url, "", "")]


async def test_nimble_search_keeps_unselected_text_out_of_diagnostics(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    payload = {
        "request_id": "PRIVATE_ID",
        "answer": "PRIVATE_ANSWER",
        "results": [
            {"url": "https://example.test/", "content": "PRIVATE_BODY", "title": "PRIVATE_TITLE"}
        ],
    }
    response = httpx.Response(200, json=payload)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="nimble")
        assert await _search_adapter(executor).search("PRIVATE_QUERY") == [
            KeywordSearchHit("https://example.test/", "PRIVATE_TITLE", "")
        ]
    formatter = KeyValueFormatter(SecretRedactor([SecretValue("PRIVATE_AUTH")]))
    rendered = without_debug_body_previews("\n".join(formatter.format(r) for r in caplog.records))
    assert "PRIVATE_" not in rendered


async def test_nimble_fetch_requires_successful_matching_markdown() -> None:
    payload = json.loads(_EXTRACT_FIXTURE.read_text(encoding="utf-8"))
    executor = RecordingJsonExecutor([payload])
    candidate = await _fetch_adapter(executor, "https://nimble.example.test/prefix/").fetch(_TARGET)
    [request] = executor.requests
    assert (request.method, request.url, request.stage) == (
        "POST",
        "https://nimble.example.test/prefix/v2/extract",
        "fetch",
    )
    assert request.headers == {"Authorization": "Bearer PRIVATE_AUTH"}
    assert request.params is None
    assert request.json_body == {"url": str(_TARGET), "formats": ["markdown"]}
    markdown = "# Guide\n\n  Example code.\n"
    assert candidate == URLFetchCandidate(raw_content=markdown, content=markdown)


async def test_nimble_fetch_accepts_an_explicit_root_path() -> None:
    target = normalize_url("https://example.test")
    payload = {"status": "success", "url": "https://example.test/", "data": {"markdown": "Guide"}}
    candidate = await _fetch_adapter(RecordingJsonExecutor([payload])).fetch(target)
    assert candidate == URLFetchCandidate("Guide", "Guide")


async def test_nimble_fetch_diagnostic_exception_preserves_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable(*args: object) -> dict[str, object]:
        raise ValueError("diagnostics unavailable")

    monkeypatch.setattr(extract, "fetch_response_diagnostics", unavailable)
    response = httpx.Response(200, content=_EXTRACT_FIXTURE.read_bytes())
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        adapter = _fetch_adapter(
            HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="nimble")
        )
        assert (await adapter.fetch(_TARGET)).content == "# Guide\n\n  Example code.\n"


async def test_nimble_fetch_propagates_exhausted_transport_failure() -> None:
    requests: list[httpx.Request] = []

    def disconnected(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise httpx.ConnectError("unavailable", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(disconnected)) as client:
        adapter = _fetch_adapter(
            HttpExecutor(client, RetryPolicy(2, 0, 0, 5), provider_name="nimble")
        )
        with pytest.raises(ExecutionFailure) as caught:
            await adapter.fetch(_TARGET)
    assert caught.value.code == ErrorCode.ALL_PROVIDERS_FAILED
    assert len(requests) == 2
    assert all(request.url.path == "/v2/extract" for request in requests)


@pytest.mark.parametrize(
    ("status", "body", "category", "semantic", "code"),
    [
        (200, b"not-json", "decode", "unknown", ErrorCode.PROTOCOL_ERROR),
        (200, b"{}", "invalid_envelope", "error", ErrorCode.ALL_PROVIDERS_FAILED),
        (200, b'{"status":"error"}', "provider_response", "error", ErrorCode.ALL_PROVIDERS_FAILED),
        (401, b'{"status":"success"}', "http_status", "error", ErrorCode.ALL_PROVIDERS_FAILED),
        (200, None, None, "success", None),
    ],
)
async def test_nimble_fetch_classifies_http_response(
    caplog: pytest.LogCaptureFixture,
    status: int,
    body: bytes | None,
    category: str | None,
    semantic: str,
    code: ErrorCode | None,
) -> None:
    caplog.set_level(logging.DEBUG)
    if body is None:
        body = _EXTRACT_FIXTURE.read_bytes()
    response = httpx.Response(status, content=body)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        adapter = _fetch_adapter(
            HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="nimble")
        )
        if code is None:
            assert (await adapter.fetch(_TARGET)).content == "# Guide\n\n  Example code.\n"
        else:
            with pytest.raises(ExecutionFailure) as caught:
                await adapter.fetch(_TARGET)
            assert caught.value.code == code
    fields, _ = assert_safe_response_diagnostic(caplog, semantic)
    assert fields["http_status"] == status
    if category:
        assert fields["category"] == category
    else:
        assert fields["response_kind"] == "object"


@pytest.mark.parametrize("nested", [False, True])
async def test_nimble_fetch_selects_only_scalar_business_diagnostics(nested: bool) -> None:
    payload = {
        "status": "blocked",
        "status_code": {"detail": "internal"} if nested else 403,
        "message": ["internal"] if nested else "target blocked",
        "data": {"markdown": "page content"},
        "trace": "extra",
    }
    with pytest.raises(ExecutionFailure) as caught:
        await _fetch_adapter(RecordingJsonExecutor([payload])).fetch(_TARGET)
    fields = caught.value.diagnostics
    assert fields["category"] == "provider_response"
    assert fields["semantic_result"] == "error"
    texts = {key: value.text for key, value in fields.items() if isinstance(value, DiagnosticText)}
    expected = {"upstream_status": "blocked"}
    if not nested:
        expected.update(upstream_code="403", upstream_message="target blocked")
    assert texts == expected
    assert set(fields) == {"category", "semantic_result", *expected}


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        "success",
        _SUCCESS,
        {**_SUCCESS, "data": None},
        {**_SUCCESS, "data": []},
        {**_SUCCESS, "data": "page"},
        {**_SUCCESS, "data": {}},
        {**_SUCCESS, "data": {"markdown": None}},
        {**_SUCCESS, "data": {"markdown": ""}},
        {**_SUCCESS, "data": {"markdown": " \n"}},
        {**_SUCCESS, "data": {"markdown": 42}},
        {**_SUCCESS, "data": {"html": "<p>Unrequested</p>"}},
    ],
)
async def test_nimble_fetch_marks_invalid_markdown_envelopes(payload: object) -> None:
    with pytest.raises(ExecutionFailure) as caught:
        await _fetch_adapter(RecordingJsonExecutor([payload])).fetch(_TARGET)
    assert caught.value.diagnostics == {"category": "invalid_envelope", "semantic_result": "error"}


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"url": None},
        {"url": []},
        {"url": "  "},
        {"url": "invalid"},
        {"url": "https://elsewhere.test/guide"},
        {"url": "https://example.test/other"},
    ],
)
async def test_nimble_fetch_requires_matching_final_url(fields: dict[str, object]) -> None:
    payload = {"status": "success", "data": {"markdown": "page"}, **fields}
    with pytest.raises(ExecutionFailure):
        await _fetch_adapter(RecordingJsonExecutor([payload])).fetch(_TARGET)


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"status": None},
        {"status": []},
        {"status": True},
        {"status": ""},
        *[
            {"status": state}
            for state in (
                "pending",
                "failed",
                "error",
                "skipped",
                "fatal",
                "postponed",
                "ignored",
                "rejected",
                "blocked",
                "Success",
                "success ",
            )
        ],
    ],
)
async def test_nimble_fetch_requires_exact_success_status(fields: dict[str, object]) -> None:
    payload = {"url": str(_TARGET), "data": {"markdown": "page"}, **fields}
    executor = RecordingJsonExecutor([payload])
    with pytest.raises(ExecutionFailure) as caught:
        await _fetch_adapter(executor).fetch(_TARGET)
    assert caught.value.code == ErrorCode.ALL_PROVIDERS_FAILED
    assert len(executor.requests) == 1
