import asyncio
import json
import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from io import StringIO
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.contracts.results import KeywordSearchHit, URLFetchCandidate
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, ProtocolFailure
from agent_search_gateway.observability import DiagnosticText, SecretValue
from agent_search_gateway.providers.http import HttpExecutor, HttpStatusFailure
from agent_search_gateway.providers.native.apify.web_fetch import ApifyWebFetch
from agent_search_gateway.providers.native.apify.web_search import ApifyWebSearch
from agent_search_gateway.providers.native.web_common import JsonRequester
from agent_search_gateway.url_normalization import normalize_url
from tests.support.http import RecordingJsonExecutor
from tests.support.logging import structured_test_logger
from tests.support.web_diagnostics import WebEndpoints

_SEARCH_URL = "https://search.test/custom/path/?variant=native"
_FETCH_URL = "https://fetch.test/custom/path/"
_SEARCH_FIXTURE = Path(__file__).parents[2] / "fixtures/providers/apify/search.json"


def _adapter(executor: JsonRequester) -> WebEndpoints[ApifyWebSearch, ApifyWebFetch]:
    return WebEndpoints(
        ApifyWebSearch(
            name="apify",
            search_api_url=_SEARCH_URL,
            fetch_api_url=_FETCH_URL,
            secret=SecretValue("member-token"),
            http_executor=executor,
        ),
        ApifyWebFetch(
            name="apify",
            search_api_url=_SEARCH_URL,
            fetch_api_url=_FETCH_URL,
            secret=SecretValue("member-token"),
            http_executor=executor,
        ),
    )


async def test_registered_web_endpoints_use_separate_actor_addresses() -> None:
    from agent_search_gateway.contracts.execution import KeywordSearchProvider, URLFetchProvider
    from agent_search_gateway.contracts.inputs import SearchInputs
    from agent_search_gateway.contracts.options import OptionError, prepare_options
    from agent_search_gateway.errors import ConfigFailure
    from agent_search_gateway.providers.native.registry import builtin_definitions

    catalog = builtin_definitions()
    assert "apify" in catalog
    definition = catalog["apify"]
    assert tuple(definition.endpoints) == ("web_search", "web_fetch")
    assert definition.authentication == "required"
    addresses = {"search_api_url": _SEARCH_URL, "fetch_api_url": _FETCH_URL}
    assert definition.required_config_keys == definition.credential_option_keys == set(addresses)
    assert definition.validate_config is not None
    definition.validate_config(addresses, True)
    for field in addresses:
        with pytest.raises(ConfigFailure):
            definition.validate_config({**addresses, field: "relative"}, True)
    search = definition.endpoints["web_search"].bindings["web"]
    fetch = definition.endpoints["web_fetch"].bindings["fetch"]
    assert search.policy is not None and search.bind_search is not None
    assert fetch.policy is not None and fetch.supports_url is None
    for policy in (search.policy, fetch.policy):
        with pytest.raises(OptionError):
            prepare_options(policy, {}, {"actorId": "other"})

    target = "https://example.test/page"
    executor = RecordingJsonExecutor(
        [{"results": []}, {"url": target, "fetch": {"httpStatusCode": 200}, "markdown": "ok"}]
    )
    secret = SecretValue("member-token")
    member = search.factory(name="apify", secret=secret, http_executor=executor, **addresses)
    reader = fetch.factory(name="apify", secret=secret, http_executor=executor, **addresses)
    assert isinstance(member, KeywordSearchProvider) and isinstance(reader, URLFetchProvider)
    bound = search.bind_search(
        SearchInputs("terms", "question"), prepare_options(search.policy, {}, {}), search.policy
    )
    assert bound is not None
    assert await member.search(bound.query, effective_options=bound.options) == []
    assert await reader.fetch(normalize_url(target)) == URLFetchCandidate("ok", "ok")
    first, second = executor.requests
    assert first.headers == second.headers == {"Authorization": "Bearer member-token"}
    assert first.url == _SEARCH_URL and first.json_body == {"query": "question"}
    assert second.url == _FETCH_URL and second.json_body == {"url": target, "formats": ["markdown"]}


async def test_search_posts_query_only() -> None:
    executor = RecordingJsonExecutor([{"results": []}])
    query = "  雪，天气?! café  "
    await _adapter(executor).web.search(query)

    [request] = executor.requests
    assert (request.method, request.url, request.stage) == ("POST", _SEARCH_URL, "search")
    assert request.headers == {"Authorization": "Bearer member-token"}
    assert request.params is None
    assert request.json_body == {"query": query}


async def test_search_maps_only_ordered_metadata() -> None:
    payload = json.loads(_SEARCH_FIXTURE.read_text(encoding="utf-8"))
    hits = await _adapter(RecordingJsonExecutor([payload])).web.search("query")
    assert hits == [
        KeywordSearchHit("https://first.test/", "First", "First snippet"),
        KeywordSearchHit("https://second.test/", "Second", "Second snippet"),
    ]
    assert all(hit.content == hit.raw_content == "" for hit in hits)


@pytest.mark.parametrize(
    "metadata", [{}, {"title": None, "snippet": None}, {"title": "", "snippet": ""}]
)
async def test_search_optional_metadata(metadata: dict[str, object]) -> None:
    url = "https://result.test/"
    executor = RecordingJsonExecutor([{"results": [{"url": url, **metadata}]}])
    assert await _adapter(executor).web.search("q") == [KeywordSearchHit(url, "", "")]


@pytest.mark.parametrize(
    ("items", "hits", "reasons"),
    [
        ([], [], {}),
        (
            [
                {"url": "https://first.test/"},
                {},
                {"url": " "},
                {"url": 4},
                {"url": "https://bad.test/", "title": []},
                {"url": "https://bad.test/", "snippet": 0},
                False,
                {"url": "https://last.test/"},
            ],
            [
                KeywordSearchHit("https://first.test/", "", ""),
                KeywordSearchHit("https://last.test/", "", ""),
            ],
            {"missing_url": 2, "invalid_record": 4},
        ),
        ([None, {"url": None}], [], {"invalid_record": 1, "missing_url": 1}),
    ],
    ids=["empty", "mixed", "all-rejected"],
)
async def test_search_candidate_counts(
    items: list[object],
    hits: list[KeywordSearchHit],
    reasons: dict[str, int],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    executor = RecordingJsonExecutor([{"results": items}])
    assert await _adapter(executor).web.search("q") == hits
    assert len(executor.requests) == 1
    summaries = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_candidates_summary"
    ]
    assert summaries == [
        {
            "provider": "apify",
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
    ("target", "original", "loaded", "status"),
    [
        ("https://origin.test/page", "https://origin.test/page", "https://origin.test/page", 200),
        ("https://origin.test", "https://origin.test/", "https://origin.test/", 299),
        ("https://origin.test/", "https://origin.test", "https://origin.test", 200),
        ("https://origin.test/page", "https://origin.test/page", "https://dest.test/", 200),
    ],
    ids=["normal", "root-slash", "root-no-slash", "redirect"],
)
async def test_fetch_matches_original_url(
    target: str, original: str, loaded: str, status: int
) -> None:
    payload = json.loads(_SEARCH_FIXTURE.with_name("fetch.json").read_text(encoding="utf-8"))
    payload.update(url=original, fetch={"loadedUrl": loaded, "httpStatusCode": status})
    executor = RecordingJsonExecutor([payload])
    candidate = await _adapter(executor).reader.fetch(normalize_url(target))
    markdown = payload["markdown"]
    assert candidate == URLFetchCandidate(raw_content=markdown, content=markdown)
    [request] = executor.requests
    assert (request.method, request.url, request.stage) == ("POST", _FETCH_URL, "fetch")
    assert request.headers == {"Authorization": "Bearer member-token"}
    assert request.json_body == {"url": target, "formats": ["markdown"]}
    assert request.params is None


_TARGET = "https://origin.test/page"
_MISSING = object()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("root", []),
        ("markdown", _MISSING),
        ("markdown", None),
        ("markdown", "  "),
        ("markdown", 123),
        ("url", _MISSING),
        ("url", None),
        ("url", 4),
        ("url", " "),
        ("url", "relative/path"),
        ("url", "https://other.test/page"),
        ("fetch", _MISSING),
        ("fetch", []),
        ("fetch", {}),
        ("fetch", {"httpStatusCode": None}),
        ("fetch", {"httpStatusCode": True}),
        ("fetch", {"httpStatusCode": "200"}),
        ("fetch", {"httpStatusCode": 200.0}),
    ],
)
async def test_fetch_rejects_invalid_payload(field: str, value: object) -> None:
    root = json.loads(_SEARCH_FIXTURE.with_name("fetch.json").read_text(encoding="utf-8"))
    root["fetch"]["loadedUrl"] = _TARGET
    if value is _MISSING:
        del root[field]
    else:
        root[field] = value
    executor = RecordingJsonExecutor([value if field == "root" else root])
    with pytest.raises(ExecutionFailure) as caught:
        await _adapter(executor).reader.fetch(normalize_url(_TARGET))
    assert caught.value.diagnostics["category"] == "invalid_envelope"
    assert len(executor.requests) == 1


@pytest.mark.parametrize("status", [199, 300, 404, 429, 503])
async def test_fetch_rejects_target_error_page(status: int) -> None:
    payload = {
        "url": _TARGET,
        "fetch": {"httpStatusCode": status},
        "markdown": "# Error page",
    }
    executor = RecordingJsonExecutor([payload])
    with pytest.raises(ExecutionFailure) as caught:
        await _adapter(executor).reader.fetch(normalize_url(_TARGET))
    diagnostics = caught.value.diagnostics
    assert diagnostics["category"] == "provider_response"
    upstream = diagnostics["upstream_status"]
    assert isinstance(upstream, DiagnosticText) and upstream.text == str(status)
    assert len(executor.requests) == 1


async def test_fetch_vendor_error_precedes_url_validation() -> None:
    executor = RecordingJsonExecutor([{"error": {"type": "actor-error"}}])
    with pytest.raises(ExecutionFailure) as caught:
        await _adapter(executor).reader.fetch(normalize_url(_TARGET))
    assert caught.value.diagnostics["category"] == "provider_response"


@asynccontextmanager
async def _http_attempts(
    responses: Sequence[httpx.Response | BaseException],
) -> AsyncIterator[tuple[WebEndpoints[ApifyWebSearch, ApifyWebFetch], list[str], StringIO]]:
    logger, stream = structured_test_logger(
        "tests.apify.http", secrets=[SecretValue("member-token")]
    )
    urls: list[str] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        response = responses[len(urls)]
        urls.append(str(request.url))
        if isinstance(response, BaseException):
            raise response
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        executor = HttpExecutor(
            client, RetryPolicy(2, 0, 0, 1), provider_name="apify", logger=logger
        )
        yield _adapter(executor), urls, stream


async def _call(
    adapter: WebEndpoints[ApifyWebSearch, ApifyWebFetch], stage: str
) -> list[KeywordSearchHit] | URLFetchCandidate:
    if stage == "search":
        return await adapter.web.search("query")
    return await adapter.reader.fetch(normalize_url(_TARGET))


def _valid_payload(stage: str) -> dict[str, object]:
    if stage == "search":
        return {"results": []}
    return {"url": _TARGET, "fetch": {"httpStatusCode": 200}, "markdown": "# Target body"}


@pytest.mark.parametrize("stage", ["search", "fetch"])
async def test_apify_http_diagnostics_vendor_error(stage: str) -> None:
    payload = {
        **_valid_payload(stage),
        "code": "INVALID_INPUT",
        "error": "invalid member-token " + "x" * 600 + "PRIVATE_TAIL",
    }
    async with _http_attempts([httpx.Response(200, json=payload)]) as (adapter, urls, stream):
        with pytest.raises(ExecutionFailure) as caught:
            await _call(adapter, stage)
    assert urls == [_SEARCH_URL if stage == "search" else _FETCH_URL]
    assert caught.value.code == ErrorCode.ALL_PROVIDERS_FAILED
    fields = caught.value.diagnostics
    assert fields["category"] == "provider_response"
    code = fields["upstream_code"]
    assert isinstance(code, DiagnosticText) and code.text == "INVALID_INPUT"
    logged = stream.getvalue()
    assert "upstream_code=INVALID_INPUT" in logged and "upstream_message=" in logged
    assert "PRIVATE_TAIL" not in logged
    assert "member-token" not in logged + repr(caught.value) + repr(fields)


@pytest.mark.parametrize("payload", [[], {}, {"results": None}, {"results": {}}])
async def test_apify_http_diagnostics_invalid_search_envelope(payload: object) -> None:
    async with _http_attempts([httpx.Response(200, json=payload)]) as (adapter, urls, stream):
        with pytest.raises(ExecutionFailure) as caught:
            await adapter.web.search("query")
    assert caught.value.code == ErrorCode.ALL_PROVIDERS_FAILED
    assert caught.value.diagnostics["category"] == "invalid_envelope"
    assert urls == [_SEARCH_URL]
    assert "category=invalid_envelope" in stream.getvalue()


@pytest.mark.parametrize("stage", ["search", "fetch"])
async def test_apify_http_diagnostics_restricts_logged_fields(stage: str) -> None:
    payload = {
        **_valid_payload(stage),
        "code": {"nested": "PRIVATE_CODE"},
        "error": {"message": "PRIVATE_NESTED"},
        "markdown": "PRIVATE_TARGET",
    }
    async with _http_attempts([httpx.Response(200, json=payload)]) as (adapter, urls, stream):
        with pytest.raises(ExecutionFailure) as caught:
            await _call(adapter, stage)
    assert urls == [_SEARCH_URL if stage == "search" else _FETCH_URL]
    fields = caught.value.diagnostics
    assert fields["category"] == "provider_response"
    assert "upstream_code" not in fields and "upstream_message" not in fields
    logged = stream.getvalue() + repr(caught.value) + repr(fields)
    assert "PRIVATE_" not in logged
    assert "Authorization" not in logged


@pytest.mark.parametrize("stage", ["search", "fetch"])
async def test_apify_http_diagnostics_invalid_json(stage: str) -> None:
    async with _http_attempts([httpx.Response(200, content=b"PRIVATE_JSON")]) as (
        adapter,
        urls,
        stream,
    ):
        with pytest.raises(ProtocolFailure) as caught:
            await _call(adapter, stage)
    assert urls == [_SEARCH_URL if stage == "search" else _FETCH_URL]
    assert caught.value.code == ErrorCode.PROTOCOL_ERROR
    assert caught.value.diagnostics["category"] == "decode"
    assert "category=decode" in stream.getvalue()
    assert "PRIVATE_JSON" not in stream.getvalue() + repr(caught.value)


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize("status", [400, 401, 402, 403, 404])
async def test_apify_http_diagnostics_terminal_status(stage: str, status: int) -> None:
    response = httpx.Response(status, json={"code": "DENIED", "error": "Not allowed"})
    async with _http_attempts([response]) as (adapter, urls, stream):
        with pytest.raises(HttpStatusFailure) as caught:
            await _call(adapter, stage)
    assert urls == [_SEARCH_URL if stage == "search" else _FETCH_URL]
    assert caught.value.code == ErrorCode.ALL_PROVIDERS_FAILED
    assert caught.value.status_code == caught.value.diagnostics["http_status"] == status
    [failed] = [s for s in stream.getvalue().splitlines() if "event=http_failed" in s]
    assert "category=status" in failed and "upstream_code=DENIED" in failed


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize("first", [408, 429, 503, "timeout", "network"])
async def test_apify_http_diagnostics_retry(stage: str, first: int | str) -> None:
    outcome: httpx.Response | BaseException
    if isinstance(first, int):
        outcome = httpx.Response(
            first, headers={"Retry-After": "0"}, json={"code": "BUSY", "error": "try again"}
        )
    elif first == "timeout":
        outcome = httpx.ReadTimeout("PRIVATE_TRANSPORT")
    else:
        outcome = httpx.ConnectError("PRIVATE_TRANSPORT")
    responses = [outcome, httpx.Response(200, json=_valid_payload(stage))]
    async with _http_attempts(responses) as (adapter, urls, stream):
        candidate = await _call(adapter, stage)
    assert candidate == (
        [] if stage == "search" else URLFetchCandidate("# Target body", "# Target body")
    )
    assert urls == [_SEARCH_URL if stage == "search" else _FETCH_URL] * 2
    [retry] = [s for s in stream.getvalue().splitlines() if "event=http_retrying" in s]
    assert retry.startswith("WARNING ") and "attempt=1" in retry
    if isinstance(first, int):
        assert "category=status" in retry and f"http_status={first}" in retry
        assert "delay_source=retry_after" in retry
    else:
        assert "category=transport" in retry
    assert "PRIVATE_TRANSPORT" not in stream.getvalue()


@pytest.mark.parametrize("status", [429, 503])
async def test_apify_http_diagnostics_target_status(status: int) -> None:
    payload = {
        "url": _TARGET,
        "fetch": {"httpStatusCode": status},
        "markdown": "PRIVATE_ERROR_PAGE",
    }
    async with _http_attempts([httpx.Response(200, json=payload)]) as (adapter, urls, stream):
        with pytest.raises(ExecutionFailure) as caught:
            await adapter.reader.fetch(normalize_url(_TARGET))
    assert urls == [_FETCH_URL]
    assert caught.value.diagnostics["category"] == "provider_response"
    [line] = [
        s for s in stream.getvalue().splitlines() if "event=provider_response_diagnostic" in s
    ]
    assert line.startswith("DEBUG ") and "http_status=200" in line
    assert f"upstream_status={status}" in line and "category=provider_response" in line
    assert "PRIVATE_ERROR_PAGE" not in stream.getvalue()
    assert "event=http_retrying" not in stream.getvalue()


@pytest.mark.parametrize("stage", ["search", "fetch"])
async def test_apify_http_diagnostics_cancellation(stage: str) -> None:
    async with _http_attempts([asyncio.CancelledError()]) as (adapter, urls, stream):
        with pytest.raises(asyncio.CancelledError):
            await _call(adapter, stage)
    assert urls == [_SEARCH_URL if stage == "search" else _FETCH_URL]
    assert "event=http_retrying" not in stream.getvalue()


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize("cancel", [False, True])
async def test_apify_http_diagnostics_extractor_failure(
    stage: str, cancel: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    def broken(*args: object, **kwargs: object) -> None:
        nonlocal calls
        calls += 1
        if cancel:
            raise asyncio.CancelledError
        raise RuntimeError("PRIVATE_DIAGNOSTIC")

    if stage == "search":
        monkeypatch.setattr(ApifyWebSearch, "_search_response_diagnostics", broken)
    else:
        monkeypatch.setattr(
            "agent_search_gateway.providers.native.apify.web_fetch.fetch_response_diagnostics",
            broken,
        )
    payload = _valid_payload(stage)
    expected: list[KeywordSearchHit] | URLFetchCandidate = URLFetchCandidate(
        "# Target body", "# Target body"
    )
    if stage == "search":
        payload["results"] = [{"url": _TARGET}]
        expected = [KeywordSearchHit(_TARGET, "", "")]
    async with _http_attempts([httpx.Response(200, json=payload)]) as (adapter, urls, stream):
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await _call(adapter, stage)
        else:
            assert await _call(adapter, stage) == expected
    assert calls == 1 and urls == [_SEARCH_URL if stage == "search" else _FETCH_URL]
    assert "PRIVATE_DIAGNOSTIC" not in stream.getvalue()
