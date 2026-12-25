import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.contracts.inputs import SearchInputs, prefer_question
from agent_search_gateway.contracts.options import OptionError, prepare_options
from agent_search_gateway.contracts.results import KeywordSearchHit, URLFetchCandidate
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.credentials.rate_limit import (
    RateGate,
    ResolvedRatePolicy,
    ResolvedRateWindow,
    SelectionBudget,
)
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ExecutionFailure
from agent_search_gateway.observability import KeyValueFormatter, SecretRedactor, SecretValue
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.epochal.fetch import EpochalFetch
from agent_search_gateway.providers.native.epochal.search import EpochalSearch
from agent_search_gateway.url_normalization import normalize_url
from tests.support.controlled import ManualClock
from tests.support.web_diagnostics import WebEndpoints

_FIXTURES = Path(__file__).parents[2] / "fixtures/providers/epochal"
_TARGET = normalize_url("https://example.com/a?PRIVATE_URL")


@asynccontextmanager
async def _record(
    payload: object,
) -> AsyncIterator[tuple[WebEndpoints[EpochalSearch, EpochalFetch], list[httpx.Request]]]:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if isinstance(payload, bytes):
            return httpx.Response(200, content=payload)
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond),
        headers={"Authorization": "unused"},
        cookies={"cookie": "unused"},
        params={"client": "unused"},
    ) as client:
        executor = HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="epochal")
        adapter = WebEndpoints(
            EpochalSearch(
                name="epochal",
                api_url="https://epochal.test/prefix/",
                secret=SecretValue("PRIVATE_AUTH"),
                http_executor=executor,
            ),
            EpochalFetch(
                name="epochal",
                api_url="https://epochal.test/prefix/",
                secret=SecretValue("PRIVATE_AUTH"),
                http_executor=executor,
            ),
        )
        yield adapter, requests


def _assert_request(requests: list[httpx.Request], stage: str, body: dict[str, object]) -> None:
    [request] = requests
    assert request.method == "POST"
    assert str(request.url) == f"https://epochal.test/prefix/v1/{stage}"
    assert request.headers.get_list("x-api-key") == ["PRIVATE_AUTH"]
    assert "authorization" not in request.headers and "cookie" not in request.headers
    actual = json.loads(request.content)
    assert json.dumps(actual, sort_keys=True) == json.dumps(body, sort_keys=True)


async def test_search_sends_only_the_bound_query_by_default() -> None:
    async with _record((_FIXTURES / "search.json").read_bytes()) as (adapter, requests):
        bound = prefer_question(SearchInputs("words", "问题？"), None, adapter.web.search_policy)
        assert bound is not None
        hits = await adapter.web.search(bound.query, effective_options=bound.options)

    _assert_request(requests, "search", {"query": "问题？"})
    assert hits == [
        KeywordSearchHit(
            url="https://example.com/a", title="Live result", snippet="Search summary"
        ),
        KeywordSearchHit(url="https://example.com/b", title="Second hit", snippet="短い説明"),
    ]


@pytest.mark.parametrize("length", [1, 1000])
async def test_search_preserves_unicode_characters(length: int) -> None:
    query = "文" * length
    async with _record({"results": []}) as (adapter, requests):
        assert await adapter.web.search(query) == []
    _assert_request(requests, "search", {"query": query})


@pytest.mark.parametrize("query", ["", "\t ", "文" * 1001], ids=["empty", "blank", "too-long"])
async def test_search_rejects_invalid_query_before_http(query: str) -> None:
    async with _record({"results": []}) as (adapter, requests):
        with pytest.raises(ExecutionFailure):
            await adapter.web.search(query)
    assert requests == []


@pytest.mark.parametrize("count", [1, 10, 11, 20])
@pytest.mark.parametrize("limit", [1, 10_000])
async def test_search_sends_native_limits(count: int, limit: int) -> None:
    async with _record({"results": []}) as (adapter, requests):
        options = prepare_options(
            adapter.web.search_policy,
            {"num_results": count},
            {"max_snippet_characters": limit, "custom": {"enabled": True}},
        )
        assert await adapter.web.search("q", effective_options=options) == []
    _assert_request(
        requests,
        "search",
        {
            "query": "q",
            "num_results": count,
            "max_snippet_characters": limit,
            "custom": {"enabled": True},
        },
    )


@pytest.mark.parametrize(
    "payload",
    [
        b"{",
        [],
        {},
        {"results": None},
        {"results": {}},
        {"results": [], "error": {"message": "PRIVATE_ERROR"}},
        {"results": [], "status": "error"},
    ],
)
async def test_search_rejects_invalid_or_declared_failure(payload: object) -> None:
    async with _record(payload) as (adapter, requests):
        with pytest.raises(ExecutionFailure):
            await adapter.web.search("q")
    assert len(requests) == 1


@pytest.mark.parametrize("keep", [False, True])
async def test_search_counts_malformed_records_and_leaves_url_staging_to_coordinator(
    caplog: pytest.LogCaptureFixture, keep: bool
) -> None:
    caplog.set_level(logging.DEBUG)
    results: list[object] = [None, {}, {"url": " \t"}, {"url": "ignored", "title": 1}]
    if keep:
        results.extend(
            [
                {"url": "https://example.com/c", "text": "not a snippet"},
                {"url": "not an absolute URL", "title": "Second"},
            ]
        )
    async with _record({"results": results}) as (adapter, _):
        hits = await adapter.web.search("q")
    expected = [
        KeywordSearchHit(url="https://example.com/c", title="", snippet=""),
        KeywordSearchHit(url="not an absolute URL", title="Second", snippet=""),
    ]
    assert hits == (expected if keep else [])
    [counts] = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_candidates_summary"
    ]
    assert counts["received"] == len(results)
    assert counts["accepted"] == len(hits)
    assert counts["rejection_counts"] == {"invalid_record": 2, "missing_url": 2}


async def test_search_skips_unencodable_metadata_before_admission(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    good = {"url": "https://example.test/ok", "title": "Résumé", "snippet": "文"}
    rows = [{**good, field: good[field] + "\ud800"} for field in ("url", "title", "snippet")]
    rows.append({**good, "text": "\ud800"})
    async with _record(json.dumps({"results": rows}).encode()) as (adapter, requests):
        assert await adapter.web.search("q") == [KeywordSearchHit(**good)]
    assert len(requests) == 1
    [counts] = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_candidates_summary"
    ]
    assert counts["received"] == 4 and counts["accepted"] == 1
    assert counts["rejection_counts"] == {"invalid_record": 3}


async def test_fetch_rejects_page_error_despite_deceptive_content() -> None:
    payload = {
        "status": "error",
        "content": "Readable but deceptive.",
        "page_error": {"http_status_code": 503, "message": "PRIVATE_ERROR"},
    }
    async with _record(payload) as (adapter, requests):
        with pytest.raises(ExecutionFailure):
            await adapter.reader.fetch(_TARGET)
    _assert_request(requests, "fetch", {"url": str(_TARGET)})


@pytest.mark.parametrize(
    "payload",
    [
        b"{",
        [],
        {"content": "text"},
        {"status": "pending", "content": "text"},
        {"status": "error", "content": "text"},
        {"status": "success", "content": "text", "error": "PRIVATE_ERROR"},
        {"status": "success", "content": "text", "page_error": {}},
        {"status": "success"},
        {"status": "success", "content": None},
        {"status": "success", "content": {}},
        {"status": "success", "content": "\t\n"},
        b'{"status":"success","content":"\xff"}',
        b'{"status":"success","content":"PRIVATE_BODY\\ud800"}',
    ],
)
async def test_fetch_needs_explicit_success_and_readable_content(payload: object) -> None:
    async with _record(payload) as (adapter, requests):
        with pytest.raises(ExecutionFailure) as caught:
            await adapter.reader.fetch(_TARGET)
    assert len(requests) == 1
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert "PRIVATE_" not in repr((caught.value.args, caught.value.diagnostics))


@pytest.mark.parametrize(
    ("source", "truncated", "limit"),
    [
        ("live", False, None),
        ("cached", False, 1_000_000),
        ("stale", False, None),
        ("live", True, 1),
    ],
)
async def test_fetch_preserves_markdown_and_only_sends_supplied_limits(
    source: str, truncated: bool, limit: int | None
) -> None:
    page = json.loads((_FIXTURES / "fetch.json").read_bytes())
    page.update(source=source, truncated=truncated)
    fields = {"max_characters": limit} if limit else {}
    async with _record(page) as (adapter, requests):
        options = prepare_options(adapter.reader.fetch_policy, {}, fields) if fields else None
        candidate = await adapter.reader.fetch(_TARGET, effective_options=options)
    _assert_request(requests, "fetch", {"url": str(_TARGET), **fields})
    text = "  # 阅读\n\nAn extracted page.\n"
    assert candidate == URLFetchCandidate(text, text)


@pytest.mark.parametrize(
    ("field", "maximum"),
    [("num_results", 20), ("max_snippet_characters", 10_000), ("max_characters", 1_000_000)],
)
def test_limits_validate_configuration_and_overrides_independently(
    field: str, maximum: int
) -> None:
    policy = EpochalFetch.fetch_policy if field == "max_characters" else EpochalSearch.search_policy
    for value in (0, maximum + 1, 1.0, "1", True, False, None):
        with pytest.raises(OptionError):
            prepare_options(policy, {field: value}, {field: 1})
        with pytest.raises(OptionError):
            prepare_options(policy, {field: 1}, {field: value})


@pytest.mark.parametrize("operation", ["search", "fetch"])
def test_gateway_controls_are_protected_even_when_false(operation: str) -> None:
    policy = EpochalFetch.fetch_policy if operation == "fetch" else EpochalSearch.search_policy
    for key in (
        "query",
        "keywords",
        "question",
        "url",
        "urls",
        "target",
        "include_text",
        "response_format",
        "response_mode",
        "stream",
        "headers",
        "webhook",
        "actions",
    ):
        with pytest.raises(OptionError):
            prepare_options(policy, {key: False}, {})
        with pytest.raises(OptionError):
            prepare_options(policy, {}, {key: False})


def _assert_private(caplog: pytest.LogCaptureFixture) -> None:
    formatter = KeyValueFormatter(SecretRedactor([]))
    records = [row for row in caplog.records if getattr(row, "gateway_event", None)]
    assert records
    for record in records:
        fields = vars(record)["gateway_fields"]
        assert "PRIVATE_" not in repr(fields)
        assert "PRIVATE_" not in formatter.format(record)
        assert fields.get("request_body_preview") is None
        assert fields.get("response_body_preview") is None


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize("override", [False, True])
async def test_reflected_errors_are_private_even_without_options(
    caplog: pytest.LogCaptureFixture, stage: str, override: bool
) -> None:
    caplog.set_level(logging.DEBUG)
    payload = {"error": {"message": "PRIVATE_ERROR", "code": "PRIVATE_CODE"}}
    fields = {"example": "PRIVATE_VALUE"} if override else {}
    async with _record(payload) as (adapter, _):
        with pytest.raises(ExecutionFailure) as caught:
            if stage == "search":
                options = prepare_options(adapter.web.search_policy, {}, fields)
                await adapter.web.search("PRIVATE_INPUT", effective_options=options)
            else:
                options = prepare_options(adapter.reader.fetch_policy, {}, fields)
                await adapter.reader.fetch(_TARGET, effective_options=options)
    failure = caught.value
    assert failure.__cause__ is None and failure.__context__ is None
    assert failure.diagnostics == {"category": "provider_response", "semantic_result": "error"}
    assert "PRIVATE_" not in repr((failure.args, failure.diagnostics))
    _assert_private(caplog)
    [diagnostic] = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_response_diagnostic"
    ]
    assert diagnostic["stage"] == stage and diagnostic["semantic_result"] == "error"
    assert diagnostic["elapsed_ms"] >= 0


@pytest.mark.parametrize(
    "fault",
    [
        302,
        400,
        401,
        402,
        403,
        404,
        422,
        408,
        429,
        503,
        "malformed-delay",
        "timeout",
        "transport",
        "page-error",
        "invalid-json",
    ],
)
async def test_retries_consume_permits_before_credential_fallback(
    caplog: pytest.LogCaptureFixture, fault: int | str
) -> None:
    caplog.set_level(logging.DEBUG)
    attempts = 3 if fault in (408, 429, 503, "malformed-delay", "timeout", "transport") else 1
    clock = ManualClock()
    sends: list[tuple[str, float, httpx.Request]] = []

    async def sleep(seconds: float) -> None:
        await clock.advance_to(clock.now + seconds)

    def respond(request: httpx.Request) -> httpx.Response:
        key = request.headers["x-api-key"]
        sends.append((key, clock.now, request))
        if key == "PRIVATE_B":
            return httpx.Response(200, json={"status": "success", "content": "PRIVATE_BODY"})
        if fault == "timeout":
            raise httpx.ReadTimeout("PRIVATE_TIMEOUT", request=request)
        if fault == "transport":
            raise httpx.ConnectError("PRIVATE_ERROR", request=request)
        if fault == "invalid-json":
            return httpx.Response(200, content=b"{PRIVATE_TEXT")
        if fault == "page-error":
            return httpx.Response(200, json={"status": "error", "page_error": {"message": "x"}})
        headers = {
            "Content-Type": "text/PRIVATE_HEADER",
            "Location": "https://elsewhere.test/PRIVATE_REDIRECT",
            "Retry-After": "invalid" if fault == "malformed-delay" else "5",
        }
        return httpx.Response(
            fault if isinstance(fault, int) else 429, headers=headers, text="PRIVATE_TEXT"
        )

    async with (
        asyncio.timeout(3),
        httpx.AsyncClient(transport=httpx.MockTransport(respond), follow_redirects=True) as client,
    ):
        members = []
        gates = []
        for key, limit in (("PRIVATE_A", attempts), ("PRIVATE_B", 1)):
            gate = RateGate(
                ResolvedRatePolicy(windows=(ResolvedRateWindow(limit, 60),)),
                monotonic=clock.monotonic,
                sleep=sleep,
            )
            adapter = EpochalFetch(
                name="epochal",
                api_url="https://epochal.test",
                secret=SecretValue(key),
                http_executor=HttpExecutor(
                    client,
                    RetryPolicy(3, 1, 1, 2),
                    provider_name="epochal",
                    rate_gate=gate,
                    sleep=sleep,
                    monotonic=clock.monotonic,
                ),
            )
            members.append(CredentialMember(adapter, rate=gate))
            gates.append(gate)
        pool = CredentialPool("web", "epochal", members)
        candidate = await pool.invoke(lambda member: member.fetch(_TARGET))
    assert candidate == URLFetchCandidate("PRIVATE_BODY", "PRIVATE_BODY")
    delay = 5 if isinstance(fault, int) else 1
    expected = [("PRIVATE_A", i * delay) for i in range(attempts)]
    assert [(key, t) for key, t, _ in sends] == [*expected, ("PRIVATE_B", expected[-1][1])]
    for _, _, request in sends:
        assert str(request.url) == "https://epochal.test/v1/fetch"
        assert json.loads(request.content) == {"url": str(_TARGET)}
    assert [gate.next_available_in_seconds() for gate in gates] == [60 - clock.now, 60]
    _assert_private(caplog)


@pytest.mark.parametrize("phase", ["permit", "dispatch", "backoff", "timeout"])
async def test_interrupted_attempt_releases_capacity_and_recovers(phase: str) -> None:
    clock = ManualClock()
    entered = asyncio.Event()
    sends: list[httpx.Request] = []
    capacity = CapacityGate(1)

    async def block() -> None:
        entered.set()
        await asyncio.Event().wait()

    async def sleep(delay: float) -> None:
        if phase == "timeout":
            await clock.advance_to(clock.now + delay)
        else:
            await block()

    async def respond(request: httpx.Request) -> httpx.Response:
        sends.append(request)
        if len(sends) == 1:
            if phase == "dispatch":
                await block()
            elif phase == "backoff":
                return httpx.Response(503)
        return httpx.Response(200, json={"results": []})

    gate = RateGate(
        ResolvedRatePolicy(min_interval_seconds=5), monotonic=clock.monotonic, sleep=sleep
    )
    async with (
        asyncio.timeout(3),
        httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client,
    ):
        adapter = EpochalSearch(
            name="epochal",
            api_url="https://epochal.test",
            secret=SecretValue("PRIVATE_AUTH"),
            http_executor=HttpExecutor(
                client,
                RetryPolicy(2, 1, 1, 10),
                provider_name="epochal",
                rate_gate=gate,
                sleep=sleep,
                monotonic=clock.monotonic,
            ),
        )
        pool = CredentialPool("web", "epochal", [CredentialMember(adapter, capacity, gate)])

        async def search(member: EpochalSearch) -> list[KeywordSearchHit]:
            if phase in ("permit", "timeout"):
                # Simulate contention after selection but before the first physical request.
                await gate.permit(timeout_seconds=0)
            return await member.search("PRIVATE_INPUT")

        if phase == "timeout":
            with pytest.raises(ExecutionFailure) as caught:
                await pool.invoke(search, budget=SelectionBudget(1))
            assert caught.value.reason == "rate_limit_wait_timeout"
        else:
            async with asyncio.TaskGroup() as tasks:
                task = tasks.create_task(pool.invoke(search))
                await entered.wait()
                assert capacity.in_use == 1
                task.cancel()
            assert task.cancelled()
        assert len(sends) == (0 if phase in ("permit", "timeout") else 1)
        assert capacity.in_use == 0
        await clock.advance_to(10)
        assert await pool.invoke(lambda member: member.search("after")) == []
        assert json.loads(sends[-1].content) == {"query": "after"}


@pytest.mark.parametrize("stage", ["search", "fetch"])
async def test_diagnostic_extraction_cannot_replace_results_or_swallow_cancellation(
    stage: str,
) -> None:
    diagnostic = "_search_diagnostics" if stage == "search" else "fetch_response_diagnostics"
    path = f"agent_search_gateway.providers.native.epochal.{stage}.{diagnostic}"
    async with _record({"results": [], "status": "success", "content": "page"}) as (
        adapter,
        requests,
    ):

        async def invoke() -> object:
            if stage == "search":
                return await adapter.web.search("q")
            return await adapter.reader.fetch(_TARGET)

        expected: object = [] if stage == "search" else URLFetchCandidate("page", "page")
        with patch(path, side_effect=ValueError("PRIVATE_DIAGNOSTIC")) as broken:
            assert await invoke() == expected
            broken.assert_called_once()
        with patch(path, side_effect=asyncio.CancelledError), pytest.raises(asyncio.CancelledError):
            await invoke()
        assert await invoke() == expected
    assert len(requests) == 3
