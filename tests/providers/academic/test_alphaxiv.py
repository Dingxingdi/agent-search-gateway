import asyncio
import json
import logging
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from agent_search_gateway.academic.aggregator import PaperAggregator
from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.contracts.execution import AcademicSearchProvider, NativeAdapters
from agent_search_gateway.contracts.inputs import SearchInputs
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.options import (
    OptionError,
    PreparedOptions,
    prepare_options,
    resolve_options,
)
from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest
from agent_search_gateway.contracts.results import PaperSearchHit
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.credentials.rate_limit import (
    RateGate,
    ResolvedRatePolicy,
    ResolvedRateWindow,
    SelectionBudget,
    consume_initial_rate_budget,
    initial_rate_budget,
)
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import (
    ConfigFailure,
    ErrorCode,
    ExecutionFailure,
    InputFailure,
    ProtocolFailure,
)
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.observability.context import current_invocation
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.alphaxiv.discover_papers import DiscoverPapers
from agent_search_gateway.providers.native.pooled import PooledAcademicProvider
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime.bindings import BoundInstance
from agent_search_gateway.search.execution import PaperBatch, SearchExecutor
from agent_search_gateway.search.plan import AcademicCall, SearchPlan, prepare_plan
from agent_search_gateway.storage.result_writer import ResultWriter
from agent_search_gateway.storage.url_store import URLStore
from tests.support.academic_diagnostics import assert_candidate_counts, event_fields
from tests.support.alphaxiv import AlphaXivRecorder, ToolCall, read_call, tool_response
from tests.support.controlled import ManualClock
from tests.support.endpoint_cases import ENDPOINT_CASES
from tests.support.native_search import native_view

_FIXTURES = Path(__file__).parents[2] / "fixtures" / "providers" / "alphaxiv"
_LOOKUP = json.loads((_FIXTURES / "lookup.json").read_text(encoding="utf-8"))
_DISCOVERY = json.loads((_FIXTURES / "discovery.json").read_text(encoding="utf-8"))
_ENDPOINT = "https://alpha.example/mcp"

_TERMS = ("RAG", "open-domain QA")
_QUERY = "RAG open-domain QA"
_DISCOVER = "discover_papers"
_FIND = "lookup_paper"
_BOTH = (_DISCOVER, _FIND)
_DEFAULTS: dict[str, dict[str, object]] = {_DISCOVER: {"difficulty": 5}, _FIND: {}}
_View = dict[InstanceKey, BoundInstance]


def test_discovery_keeps_question_equal_to_joined_terms() -> None:
    view = native_view(CredentialPool("native", "alphaxiv", []), _DEFAULTS, interface="academic")
    [discovery, lookup_call] = _plan(view, _QUERY, options={"difficulty": 3}).calls
    assert isinstance(discovery, AcademicCall) and isinstance(lookup_call, AcademicCall)
    assert discovery.key.instance == _DISCOVER
    assert lookup_call.key.instance == _FIND
    bound = discovery.binding
    assert bound.options is not None
    assert bound.query == _QUERY
    assert bound.options.goal == _QUERY
    assert bound.options.keywords == _TERMS
    assert bound.options.private
    assert bound.options.values == {"difficulty": 3}

    only_terms = _plan(view)
    [skipped] = only_terms.skipped
    assert skipped.key.instance == _DISCOVER
    [call] = only_terms.calls
    assert isinstance(call, AcademicCall) and call.key.instance == _FIND
    lookup = call.binding
    assert lookup.options is not None
    assert lookup.query == _QUERY
    assert lookup.options.goal is None
    assert lookup.options.values == {}
    assert view[discovery.key].resolved.defaults == {"difficulty": 5}
    question = SearchRequest(question="Why?")
    assert not prepare_plan(question, view).calls
    with pytest.raises(InputFailure) as exc:
        prepare_plan(
            SearchRequest(
                question="Why?",
                providers={"alphaxiv": (SearchEntry(_DISCOVER, {"difficulty": True}),)},
            ),
            view,
        )
    assert exc.value.code == ErrorCode.BAD_REQUEST


@pytest.mark.parametrize("effort", [1, 5, 10, 4.5])
@pytest.mark.parametrize("priority", ["default", "historical", "recency", "popular"])
def test_effort_priority_and_inclusive_dates(effort: float, priority: str) -> None:
    fields = {
        "difficulty": effort,
        "prioritize": priority,
        "published_after": "2024-02-29",
        "published_before": "2024-02-29",
    }
    assert resolve_options(DiscoverPapers.search_policy, fields, {}) == fields


@pytest.mark.parametrize(
    ("field", "value"),
    [
        *(("difficulty", v) for v in (0.999, 10.001, True, False, None, "5", [1], {"x": 1})),
        *(("difficulty", v) for v in (float("nan"), float("inf"), float("-inf"))),
        *(("prioritize", v) for v in ("", "Popular", "recent", False, None, [1])),
        *(("published_after", v) for v in ("2024-02-30", "2023-02-29", "20240229", None)),
        *(("published_before", v) for v in ("2024-02-2", "2024-W01-1", "2024-02-29Z", 2024)),
    ],
)
def test_invalid_options_cannot_be_repaired(field: str, value: object) -> None:
    valid = {
        "difficulty": 5,
        "prioritize": "default",
        "published_after": "2024-01-01",
        "published_before": "2024-01-01",
    }
    policy = DiscoverPapers.search_policy
    with pytest.raises(OptionError):
        resolve_options(policy, {**valid, field: value}, valid)
    with pytest.raises(OptionError):
        resolve_options(policy, valid, {field: value})


def test_missing_effort_or_reversed_publication_range() -> None:
    policy = DiscoverPapers.search_policy
    with pytest.raises(OptionError):
        resolve_options(policy, {}, {"difficulty": 5})
    with pytest.raises(OptionError):
        resolve_options(
            policy,
            {"difficulty": 5, "published_before": "2024-02-28"},
            {"published_after": "2024-02-29"},
        )
    with pytest.raises(OptionError):
        DiscoverPapers.bind_search(SearchInputs(_QUERY, None), None, policy)


@pytest.mark.parametrize(
    "field",
    [
        "query",
        "queries",
        "keywords",
        "question",
        "url",
        "fullText",
        "full_text",
        "format",
        "output",
        "callbackUrl",
        "tool",
        "tools",
        "toolName",
        "name",
        "arguments",
        "jsonrpc",
        "method",
        "params",
        "id",
        "_meta",
        "protocolVersion",
        "session_id",
        "MCP-Session-Id",
        "mcpName",
        "mcp_method",
        "MCP-Protocol-Version",
        "ACCEPT",
        "Content-Type",
        "content_type",
        "headers",
        "api_url",
        "Authorization",
    ],
)
def test_inputs_and_protocol_cannot_be_overridden(field: str) -> None:
    with pytest.raises(OptionError):
        resolve_options(DiscoverPapers.search_policy, {"difficulty": 5}, {field: "sentinel"})


def _pooled(
    client: httpx.AsyncClient,
    *capacities: CapacityGate,
    executor: HttpExecutor | None = None,
    gate: RateGate | None = None,
    defaults: Mapping[str, dict[str, object]] = _DEFAULTS,
) -> _View:
    executor = executor or HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="alphaxiv")
    members = []
    endpoints = builtin_definitions()["alphaxiv"].endpoints
    for index, capacity in enumerate(capacities or (CapacityGate(2),)):
        key = SecretValue(f"key-{index}")
        adapters = NativeAdapters(
            {
                (tool, "academic"): endpoints[tool]
                .bindings["academic"]
                .factory(executor, api_url=_ENDPOINT, api_key=key)
                for tool in defaults
            }
        )
        members.append(CredentialMember(adapters, capacity, rate=gate))
    pool = CredentialPool("native", "alphaxiv", members, strategy="fill_first")
    return native_view(pool, defaults, interface="academic")


def _plan(
    view: _View,
    question: str | None = None,
    *,
    terms: tuple[str, ...] = _TERMS,
    options: dict[str, object] | None = None,
) -> SearchPlan:
    entries = (SearchEntry(_DISCOVER, options), SearchEntry(_FIND))
    return prepare_plan(SearchRequest(terms, question, {"alphaxiv": entries}), view)


async def _collect(view: _View, plan: SearchPlan) -> list[PaperSearchHit]:
    executor = SearchExecutor(
        search_view=view, store=URLStore(), result_writer=Mock(spec=ResultWriter)
    )
    batches = await executor._collect_calls(plan.require_calls())
    hits: list[PaperSearchHit] = []
    for batch in batches:
        assert isinstance(batch, PaperBatch)
        hits.extend(batch.hits)
    return hits


async def _search(
    view: _View,
    question: str | None = None,
    *,
    terms: tuple[str, ...] = _TERMS,
    options: dict[str, object] | None = None,
) -> list[PaperSearchHit]:
    return await _collect(view, _plan(view, question, terms=terms, options=options))


async def _lookup_without_aggregation(view: _View) -> None:
    [call] = _plan(view).require_calls()
    assert isinstance(call, AcademicCall) and call.key.instance == _FIND
    await call.provider.search(call.binding.query, effective_options=call.binding.options)


async def test_lookup_uses_one_expression_and_stable_link_identity(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    recorder = AlphaXivRecorder({"lookup_paper": _LOOKUP["ranked"]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        provider = _pooled(client)
        hits = await _search(provider, options={"prioritize": "recency", "difficulty": 4.5})
        [call] = recorder.calls
        assert call.name == "lookup_paper"
        assert call.arguments == {"query": _QUERY}
        assert hits == [
            PaperSearchHit(
                "alphaxiv",
                "2401.12345",
                "Exact work",
                arxiv_id="2401.12345",
                url="https://www.alphaxiv.org/abs/2401.12345v2",
            ),
            PaperSearchHit(
                "alphaxiv",
                "paper-7a56",
                "Local work",
                url="https://www.alphaxiv.org/abs/paper-7a56",
            ),
        ]
        assert_candidate_counts(caplog.records, "alphaxiv", 3, 2, {"invalid_url": 1})
        recorder.replies = {"lookup_paper": _LOOKUP["reuse"]}
        more = await _search(provider)
    original = PaperSearchHit(
        "arxiv", "2401.12345v1", "Original title", url="https://arxiv.org/abs/2401.12345v1"
    )
    merged = PaperAggregator(["arxiv", "alphaxiv"]).aggregate([original, *hits, *more])
    assert [paper.title for paper in merged] == ["Original title", "Local work", "Another work"]
    assert merged[0].sources == ("arxiv", "alphaxiv")


async def test_recognized_bad_records_are_counted(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    recorder = AlphaXivRecorder({"lookup_paper": _LOOKUP["rejected"]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        assert await _search(_pooled(client)) == []
    assert_candidate_counts(
        caplog.records,
        "alphaxiv",
        3,
        0,
        {"missing_title": 1, "invalid_url": 1, "missing_source_id": 1},
    )


@pytest.mark.parametrize(
    "text",
    [
        "Quota exhausted",
        "No results",
        "PRIVATE_FORMAT",
        "[ID=1] Unknown shape",
        "Error with link\n" + _LOOKUP["success"],
    ],
)
async def test_unknown_lookup_layout_is_not_a_success(text: str) -> None:
    recorder = AlphaXivRecorder({"lookup_paper": text})
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        with pytest.raises(ProtocolFailure) as exc:
            await _lookup_without_aggregation(_pooled(client))
    assert exc.value.reason == "invalid_results_envelope"
    assert text not in repr(exc.value.args)
    assert exc.value.__context__ is None and exc.value.__cause__ is None
    assert len(recorder.calls) == 1


@pytest.mark.parametrize(
    "text",
    [
        "No exact title match. Example alternatives follow.\n1. [ID=A] **Title without link**",
        "[ID=A] **Title without link**\n[ID=B] **Another title**",
    ],
)
async def test_rejected_lookup_rows_do_not_replay_on_another_key(
    text: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    recorder = AlphaXivRecorder({"lookup_paper": text})
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        assert await _search(_pooled(client, CapacityGate(1), CapacityGate(1))) == []
    count = text.count("[ID=")
    assert len(recorder.calls) == 1
    assert_candidate_counts(caplog.records, "alphaxiv", count, 0, {"invalid_record_shape": count})


async def test_lookup_no_match_requires_the_verified_whole_response() -> None:
    text = _LOOKUP["no_match"]
    recorder = AlphaXivRecorder({"lookup_paper": text})
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        provider = _pooled(client)
        assert await _search(provider) == []
        recorder.replies = {"lookup_paper": text + " Quota exceeded."}
        with pytest.raises(ProtocolFailure):
            await _lookup_without_aggregation(provider)


@pytest.mark.parametrize("first", ["lookup_paper", "discover_papers"])
async def test_both_inputs_start_two_tools_and_return_discovery_first(first: str) -> None:
    replies = {"lookup_paper": _LOOKUP["success"], "discover_papers": _DISCOVERY["success"]}
    release = {tool: asyncio.Event() for tool in replies}
    started = asyncio.Event()
    completed = asyncio.Event()
    calls: dict[str, ToolCall] = {}
    capacity = CapacityGate(2)

    async def handler(request: httpx.Request) -> httpx.Response:
        call = read_call(request)
        calls[call.name] = call
        if len(calls) == 2:
            started.set()
        await release[call.name].wait()
        completed.set()
        return tool_response(request, replies[call.name], sse=call.name == "discover_papers")

    question = "Which RAG methods improve open-domain QA?"
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        task = asyncio.create_task(_search(_pooled(client, capacity), question))
        try:
            async with asyncio.timeout(2):
                await started.wait()
                assert capacity.in_use == 2
                release[first].set()
                await completed.wait()
                assert not task.done()
                for event in release.values():
                    event.set()
                hits = await task
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert capacity.in_use == 0
    lookup, discovery = calls["lookup_paper"], calls["discover_papers"]
    assert lookup.id != discovery.id
    assert lookup.arguments == {"query": _QUERY}
    assert discovery.arguments == {
        "keywords": ["RAG", "open-domain QA"],
        "question": question,
        "difficulty": 5,
    }
    assert [hit.title for hit in hits] == ["Example discovery", "Example lookup"]
    assert hits[0] == PaperSearchHit(
        "alphaxiv",
        "2402.12345",
        "Example discovery",
        arxiv_id="2402.12345",
        url="https://www.alphaxiv.org/abs/2402.12345",
        published_date=date(2024, 2, 1),
    )


@pytest.mark.parametrize(
    "terms",
    [("entire phrase",), ('"图   论"', "OR", "+B", "-A", "+B")],
)
async def test_discovery_preserves_each_term_and_only_explicit_settings(
    terms: tuple[str, ...],
) -> None:
    question = " ".join(terms)
    settings: dict[str, object] = {
        "difficulty": 4.5,
        "prioritize": "historical",
        "published_after": "2024-02-29",
        "published_before": "2024-03-31",
        "synthetic_argument": {"notes": ["extra"]},
    }
    recorder = AlphaXivRecorder()
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        provider = _pooled(client)
        await _search(provider, question, terms=terms, options=settings)
        await _search(provider, question, terms=terms)
    assert len(recorder.calls) == 4
    assert all(call.arguments == {"query": question} for call in recorder.by_tool["lookup_paper"])
    modified, ordinary = recorder.by_tool["discover_papers"]
    inputs = {"keywords": list(terms), "question": question}
    assert modified.arguments == {**inputs, **settings}
    assert ordinary.arguments == {**inputs, "difficulty": 5}


@pytest.mark.parametrize("discovery", ["hits", "empty", "failure"])
@pytest.mark.parametrize("lookup", ["hits", "empty", "failure"])
async def test_only_failed_tools_replay_on_spare_credential(
    discovery: str, lookup: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    # All-rejected discovery is a valid empty collection. An unverified notice is not.
    discover_reply = {
        "hits": _DISCOVERY["success"],
        "empty": _DISCOVERY["rejected"],
        "failure": _LOOKUP["no_match"],
    }[discovery]
    lookup_reply = {
        "hits": _LOOKUP["success"],
        "empty": _LOOKUP["no_match"],
        "failure": "Unknown format",
    }[lookup]
    recorder = AlphaXivRecorder({"discover_papers": discover_reply, "lookup_paper": lookup_reply})
    primary, spare = CapacityGate(2), CapacityGate(2)
    failed = discovery == lookup == "failure"
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        provider = _pooled(client, primary, spare)
        if failed:
            with pytest.raises(ExecutionFailure) as exc:
                await _search(provider, "Why?")
            assert exc.value.code == ErrorCode.ALL_PROVIDERS_FAILED
            assert exc.value.__context__ is None and exc.value.__cause__ is None
        else:
            hits = await _search(provider, "Why?")
            assert [hit.title for hit in hits] == [
                title
                for outcome, title in [(discovery, "Example discovery"), (lookup, "Example lookup")]
                if outcome == "hits"
            ]
    assert primary.in_use == spare.in_use == 0
    assert primary.max_observed_in_use == 2
    outcomes = {_DISCOVER: discovery, _FIND: lookup}
    failed_tools = {name for name, outcome in outcomes.items() if outcome == "failure"}
    assert spare.max_observed_in_use == len(failed_tools)
    failures = event_fields(caplog.records, "provider_failed")
    assert len(failures) == len(failed_tools)
    assert {item["endpoint"] for item in failures} == failed_tools
    for item in failures:
        assert item["reason"] == "invalid_results_envelope"
        assert item["error_type"] == "ProtocolFailure"
    completed = event_fields(caplog.records, "provider_completed")
    assert len(completed) == 2 - len(failed_tools)
    assert {item["endpoint"]: item["results"] for item in completed} == {
        name: int(outcome == "hits") for name, outcome in outcomes.items() if outcome != "failure"
    }
    assert not event_fields(caplog.records, "provider_partial_failure")
    assert set(recorder.by_tool) == set(_BOTH)
    for tool, calls in recorder.by_tool.items():
        assert [call.request.headers["Authorization"] for call in calls] == (
            ["Bearer key-0", "Bearer key-1"] if tool in failed_tools else ["Bearer key-0"]
        )


@pytest.mark.parametrize("cancel", [False, True])
async def test_parallel_tools_release_their_own_capacity_slots(cancel: bool) -> None:
    clock = ManualClock()
    capacity = CapacityGate(2)
    waiting = asyncio.Event()
    lookup = asyncio.Event()
    release = asyncio.Event()
    settled = asyncio.Event()
    sends: list[tuple[str, float]] = []

    async def wait(delay: float) -> None:
        waiting.set()
        await clock.sleep(delay)

    async def handler(request: httpx.Request) -> httpx.Response:
        name = read_call(request).name
        sends.append((name, clock.now))
        if name == "lookup_paper":
            task = asyncio.current_task()
            assert task is not None
            task.add_done_callback(lambda _: lookup.set())
            return tool_response(request, _LOOKUP["success"])
        try:
            await release.wait()
            return tool_response(request, _DISCOVERY["success"])
        finally:
            settled.set()

    gate = RateGate(
        ResolvedRatePolicy(min_interval_seconds=1), monotonic=clock.monotonic, sleep=wait
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        executor = HttpExecutor(
            client, RetryPolicy(1, 0, 0, 5), provider_name="alphaxiv", rate_gate=gate
        )
        # Both slots are reserved before the HTTP gate can grant the second permit.
        provider = _pooled(client, capacity, executor=executor)
        task = asyncio.create_task(_search(provider, "Why?"))
        try:
            async with asyncio.timeout(2):
                await waiting.wait()
                assert sends == [("discover_papers", 0)]
                assert capacity.in_use == 2
                discovery = provider[InstanceKey("alphaxiv", _DISCOVER)].target
                assert isinstance(discovery, PooledAcademicProvider)
                assert await discovery._pool.try_reserve(set()) is None
                await clock.advance_to(1)
                await lookup.wait()
                await clock.advance_to(2)
                assert sends == [("discover_papers", 0), ("lookup_paper", 1)]
                assert gate.next_available_in_seconds() == 0
                assert capacity.in_use == 1
                assert capacity.max_observed_in_use == 2
                if cancel:
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                else:
                    release.set()
                    assert len(await task) == 2
                assert settled.is_set()
                assert len(await _search(provider)) == 1
                assert sends[2:] == [("lookup_paper", 2)]
                assert capacity.in_use == 0 and not clock.sleepers
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_only_retrying_branch_consumes_a_third_permit(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    clock = ManualClock()
    gate = RateGate(
        ResolvedRatePolicy(windows=(ResolvedRateWindow(3, 60),)),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    capacity = CapacityGate(2)
    delayed = asyncio.Event()
    lookup_done = asyncio.Event()
    started = asyncio.Event()
    calls: list[ToolCall] = []

    async def backoff(seconds: float) -> None:
        delayed.set()
        await clock.sleep(seconds)

    async def handler(request: httpx.Request) -> httpx.Response:
        call = read_call(request)
        calls.append(call)
        if len(calls) == 2:
            started.set()
        if call.name == "lookup_paper":
            current = asyncio.current_task()
            assert current is not None
            current.add_done_callback(lambda _: lookup_done.set())
            return tool_response(request, _LOOKUP["success"])
        if not delayed.is_set():
            # Both branches have sent before discovery receives the cooldown.
            await started.wait()
            return httpx.Response(429, headers={"Retry-After": "5"})
        return tool_response(request, _DISCOVERY["success"])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        executor = HttpExecutor(
            client,
            RetryPolicy(2, 1, 1, 10),
            provider_name="alphaxiv",
            rate_gate=gate,
            monotonic=clock.monotonic,
            sleep=backoff,
        )
        provider = _pooled(client, capacity, executor=executor, gate=gate)
        async with asyncio.timeout(2):
            task = asyncio.create_task(_search(provider, "Why?"))
            await started.wait()
            await delayed.wait()
            await lookup_done.wait()
            assert capacity.max_observed_in_use == 2
            assert capacity.in_use == 1
            assert list(clock.sleepers.values()) == [5]
            await clock.advance_to(5)
            hits = await task
        assert len(event_fields(caplog.records, "credential_selected")) == 2
        assert capacity.in_use == 0 and gate.next_available_in_seconds() == 55
        assert [hit.title for hit in hits] == ["Example discovery", "Example lookup"]
        assert len(calls) == 3
        first, retry = [call for call in calls if call.name == "discover_papers"]
        assert first.id == retry.id
        assert first.arguments == retry.arguments
        await clock.advance_to(65)
        assert len(await _search(provider, "Why?")) == 2


@pytest.mark.parametrize("status", [302, 400, 401, 402, 403, 404, 422])
async def test_complete_failure_advances_both_branches_to_next_credential(status: int) -> None:
    calls: list[ToolCall] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        call = read_call(request)
        calls.append(call)
        if request.headers["Authorization"] == "Bearer key-0":
            return httpx.Response(status, headers={"Location": "https://other.example/"})
        body = _DISCOVERY if call.name == "discover_papers" else _LOOKUP
        return tool_response(request, body["success"])

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
    ) as client:
        executor = HttpExecutor(client, RetryPolicy(2, 0, 0, 5), provider_name="alphaxiv")
        provider = _pooled(client, CapacityGate(2), CapacityGate(2), executor=executor)
        assert len(await _search(provider, "Why?", options={"difficulty": 8})) == 2
    assert len(calls) == 4 and all(str(call.request.url) == _ENDPOINT for call in calls)
    for tool in ("discover_papers", "lookup_paper"):
        first, second = [call for call in calls if call.name == tool]
        assert first.request.headers["Authorization"] == "Bearer key-0"
        assert second.request.headers["Authorization"] == "Bearer key-1"
        assert first.id != second.id
        assert first.arguments == second.arguments
        if tool == "discover_papers":
            assert first.arguments["difficulty"] == 8


@pytest.mark.parametrize("phase", ["permit", "backoff", "dispatch"])
async def test_repeated_cancellation_waits_for_stream_and_other_branch(phase: str) -> None:
    clock = ManualClock()
    waiting = asyncio.Event()
    reading = asyncio.Event()
    cleaning = asyncio.Event()
    cleaned = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()
    sends: list[ToolCall] = []
    primary, spare = CapacityGate(2), CapacityGate(2)

    async def wait(delay: float) -> None:
        waiting.set()
        try:
            await clock.sleep(delay)
        finally:
            cleaning.set()
            await release.wait()
            cleaned.set()

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'data: {"jsonrpc":"2.0",'
            reading.set()
            await clock.sleep(1)

        async def aclose(self) -> None:
            closed.set()

    async def handler(request: httpx.Request) -> httpx.Response:
        call = read_call(request)
        sends.append(call)
        if release.is_set():
            return tool_response(request, _LOOKUP["success"])
        if len(sends) == 1:
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, stream=Stream()
            )
        if phase == "dispatch":
            await wait(1)
        return httpx.Response(503)

    gate = RateGate(
        ResolvedRatePolicy(windows=(ResolvedRateWindow(1 if phase == "permit" else 2, 60),)),
        monotonic=clock.monotonic,
        sleep=wait,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        executor = HttpExecutor(
            client,
            RetryPolicy(2, 1, 1, 10),
            provider_name="alphaxiv",
            rate_gate=gate,
            monotonic=clock.monotonic,
            sleep=wait,
        )
        # Exercise permit waiting after both reservations, independently of pool selection.
        provider = _pooled(client, primary, spare, executor=executor)
        async with asyncio.timeout(2):
            task = asyncio.create_task(_search(provider, "Why?"))
            try:
                await reading.wait()
                await waiting.wait()
                task.cancel()
                await cleaning.wait()
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done() and not cleaned.is_set()
                assert primary.max_observed_in_use == 2 and primary.in_use == 1
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert closed.is_set() and cleaned.is_set() and not clock.sleepers
            assert primary.in_use == spare.in_use == spare.max_observed_in_use == 0
            assert len(sends) == (1 if phase == "permit" else 2)
            await clock.advance_to(60)
            assert len(await _search(provider)) == 1


async def test_missing_effort_or_missing_discovery_terms_never_dispatch() -> None:
    recorder = AlphaXivRecorder()
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="alphaxiv")
        adapter = DiscoverPapers(executor, api_url=_ENDPOINT, api_key=SecretValue("key"))
        for options in (
            None,
            PreparedOptions({}, True),
            PreparedOptions({"difficulty": 5}, True, goal="What?"),
        ):
            with pytest.raises(OptionError):
                await adapter.search(_QUERY, effective_options=options)
    assert not recorder.calls


async def test_each_tool_spends_its_own_remaining_selection_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock()
    both_waiting = asyncio.Event()

    async def wait(delay: float) -> None:
        if clock.sleepers:
            both_waiting.set()
        await clock.sleep(delay)

    gate = RateGate(
        ResolvedRatePolicy(min_interval_seconds=2), monotonic=clock.monotonic, sleep=wait
    )
    # Another invocation wins the permit after selection. One second remains on this member.
    await gate.permit(timeout_seconds=0)
    budget = SelectionBudget(1, 4)
    lookup_budget = SelectionBudget(5)

    @contextmanager
    def selected(_gate: RateGate | None, _budget: SelectionBudget) -> Iterator[None]:
        # Model a permit race after selection with different waits already charged to each call.
        invocation = current_invocation()
        assert invocation is not None
        remaining = budget if invocation.endpoint == _DISCOVER else lookup_budget
        with initial_rate_budget(gate, remaining):
            try:
                yield
            finally:
                assert consume_initial_rate_budget(gate) is None

    monkeypatch.setattr("agent_search_gateway.credentials.pool.initial_rate_budget", selected)
    recorder = AlphaXivRecorder()
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        executor = HttpExecutor(
            client,
            RetryPolicy(1, 0, 0, 5),
            provider_name="alphaxiv",
            rate_gate=gate,
            monotonic=clock.monotonic,
        )
        view = _pooled(client, executor=executor)
        task = asyncio.create_task(_search(view, "Why?", options={"difficulty": 3}))
        try:
            async with asyncio.timeout(2):
                await both_waiting.wait()
                assert sorted(clock.sleepers.values()) == [1, 2]
                await clock.advance_to(1)
                await clock.advance_to(2)
                assert len(await task) == 1
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert [call.name for call in recorder.calls] == ["lookup_paper"]
    assert budget == SelectionBudget(0, 5)
    assert lookup_budget == SelectionBudget(3, 2)
    assert not clock.sleepers


async def test_second_tool_gets_its_own_attempt_timeout(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    clock = ManualClock()

    async def advance(delay: float) -> None:
        await clock.advance_to(clock.now + delay)

    gate = RateGate(
        ResolvedRatePolicy(min_interval_seconds=20),
        monotonic=clock.monotonic,
        sleep=advance,
    )
    recorder = AlphaXivRecorder()
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        executor = HttpExecutor(
            client,
            RetryPolicy(2, 1, 1, 3),
            provider_name="alphaxiv",
            rate_gate=gate,
            monotonic=clock.monotonic,
            sleep=advance,
        )
        provider = _pooled(client, executor=executor)
        assert len(await _search(provider, "Why?")) == 1
        assert clock.now == 3 and len(recorder.calls) == 1
        [partial] = event_fields(caplog.records, "provider_failed")
        assert partial["endpoint"] == _FIND
        assert partial["reason"] == "rate_limit_wait_timeout"
        [timeout] = event_fields(caplog.records, "rate_limit_wait_timeout")
        assert timeout["endpoint"] == _FIND and timeout["reason"] == "rate_limit_wait_timeout"
        assert timeout["elapsed_ms"] == 3000
        await clock.advance_to(20)
        assert len(await _search(provider)) == 1


async def test_authenticated_list_layouts_keep_wrapped_titles_and_ignore_previews() -> None:
    recorder = AlphaXivRecorder(
        {
            "lookup_paper": _LOOKUP["verified_ranked"],
            "discover_papers": _DISCOVERY["verified_list"],
        }
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        hits = await _search(_pooled(client), "What works?")
    assert [(hit.title, hit.published_date) for hit in hits] == [
        ("Discovered first", date(2024, 3, 1)),
        ("Discovered second", date(2024, 4, 2)),
        ("Synthetic multi-line title", None),
        ("A second paper", None),
    ]
    assert (hits[0].source_id, hits[0].arxiv_id) == ("2403.12345", "2403.12345")
    assert hits[0].url == "https://www.alphaxiv.org/abs/2403.12345?source=example"
    assert hits[1].url == "https://www.alphaxiv.org/abs/2404.12345?sample=1&ref=example"
    assert all(not hit.abstract and not hit.authors and hit.citation_count is None for hit in hits)


@pytest.mark.parametrize(
    "link",
    [
        "https://www.alphaxiv.org/abs/2402.12345?ref=one#part",
        "https://www.alphaxiv.org/abs/2402.12345?ref=%xy",
        "https://www.alphaxiv.org/abs/2402.12345?",
        "https://www.alphaxiv.org/abs/2402.12345#",
        "https://www.alphaxiv.org/abs/2402.12345%2Finvalid?ref=one",
        "https://www.alphaxiv.org/other/2402.12345?ref=one",
        "https://www.alphaxiv.org:8080/abs/2402.12345?ref=one",
        str(httpx.URL("https://www.alphaxiv.org/abs/2402.12345?ref=one", username="user")),
        "https://www.alphaxiv.org.example/abs/2402.12345?ref=one",
        "https://www.alphaxiv.org/abs/1?ref=one",
    ],
)
async def test_bad_discovery_links_do_not_supply_an_identity(link: str) -> None:
    text = _DISCOVERY["success"].replace("https://www.alphaxiv.org/abs/2402.12345", link)
    recorder = AlphaXivRecorder({"discover_papers": text, "lookup_paper": _LOOKUP["no_match"]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        assert await _search(_pooled(client), "Why?") == []


async def test_verified_exact_title_label_is_metadata() -> None:
    recorder = AlphaXivRecorder({"lookup_paper": _LOOKUP["verified_exact"]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        hits = await _search(_pooled(client), terms=("Exact work",))
    assert [(hit.title, hit.source_id) for hit in hits] == [
        ("Exact work", "2401.12345"),
        ("Related work", "2402.12345"),
    ]


async def test_cancel_at_decode_boundary_also_cancels_sibling() -> None:
    started = asyncio.Event()
    cleaned = asyncio.Event()
    sends: list[ToolCall] = []
    primary, spare = CapacityGate(2), CapacityGate(2)

    class CancelOnClose(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            await started.wait()
            first = next(call for call in sends if call.name == "discover_papers")
            yield tool_response(first.request, _DISCOVERY["success"]).content

        async def aclose(self) -> None:
            # A completed stream can request cancellation just before synchronous decoding.
            task = asyncio.current_task()
            if task is not None:
                task.cancel()

    async def handler(request: httpx.Request) -> httpx.Response:
        call = read_call(request)
        sends.append(call)
        if cleaned.is_set():
            return tool_response(request, _LOOKUP["success"])
        if call.name == "discover_papers":
            return httpx.Response(
                200, headers={"content-type": "application/json"}, stream=CancelOnClose()
            )
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = _pooled(client, primary, spare)
        with pytest.raises(asyncio.CancelledError):
            async with asyncio.timeout(2):
                await _search(provider, "Why?")
        assert cleaned.is_set() and len(sends) == 2
        assert primary.in_use == spare.in_use == spare.max_observed_in_use == 0
        async with asyncio.timeout(2):
            assert len(await _search(provider)) == 1


async def test_combined_failure_uses_sanitized_discovery_diagnostics(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    async def handler(request: httpx.Request) -> httpx.Response:
        if read_call(request).name == "discover_papers":
            return httpx.Response(401, text="private credential error")
        return tool_response(request, "private invalid layout")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ExecutionFailure) as exc:
            await _search(_pooled(client), "private query")
    error = exc.value
    assert error.code == ErrorCode.ALL_PROVIDERS_FAILED
    assert error.diagnostics == {}
    failures = event_fields(caplog.records, "provider_failed")
    assert len(failures) == 2
    by_endpoint = {item["endpoint"]: item for item in failures}
    [discovery] = [
        row
        for row in event_fields(caplog.records, "provider_response_diagnostic")
        if row["endpoint"] == _DISCOVER
    ]
    assert discovery["category"] == "http_status"
    assert discovery["http_status"] == 401
    assert by_endpoint[_DISCOVER]["http_status"] == 401
    assert by_endpoint[_FIND]["reason"] == "invalid_results_envelope"
    assert error.__cause__ is None and error.__context__ is None
    assert "private" not in repr((error.args, error.diagnostics, error.reason, failures))


async def test_lookup_with_both_inputs_calls_only_lookup_paper() -> None:
    terms = ('"deep  learning"', 'site:"example.org"')
    inputs = SearchInputs(" ".join(terms), "  A different question?  ", terms)
    recorder = AlphaXivRecorder()
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        hits = await _native_search(client, "lookup_paper", inputs)
    assert [hit.title for hit in hits] == ["Example lookup"]
    [call] = recorder.calls
    assert call.name == "lookup_paper"
    assert call.arguments == {"query": '"deep  learning" site:"example.org"'}


def test_native_alphaxiv_contracts() -> None:
    provider = builtin_definitions()["alphaxiv"]
    discovery = provider.endpoints["discover_papers"].bindings["academic"]
    assert discovery.policy is DiscoverPapers.search_policy
    assert discovery.policy.required_defaults == ("difficulty",)
    assert provider.authentication == "required" and provider.contact == "none"
    assert provider.allowed_config_keys == provider.required_config_keys == {"api_url"}
    assert provider.validate_config
    with pytest.raises(ConfigFailure):
        provider.validate_config({"api_url": "http://example.test"}, True)
    assert [
        (name, endpoint.default_interface, tuple(endpoint.bindings))
        for name, endpoint in provider.endpoints.items()
    ] == [
        (case.endpoint, case.default_interface, case.interfaces)
        for case in ENDPOINT_CASES
        if case.provider == "alphaxiv"
    ]


@pytest.mark.parametrize("field", ["difficulty", "prioritize", "published_after", "query", "tool"])
def test_native_lookup_rejects_discovery_and_control_fields(field: str) -> None:
    policy = builtin_definitions()["alphaxiv"].endpoints["lookup_paper"].bindings["academic"].policy
    assert policy and not policy.required_defaults
    with pytest.raises(OptionError):
        prepare_options(policy, {field: 5}, {})
    with pytest.raises(OptionError):
        prepare_options(policy, {}, {field: 5})


async def _native_search(
    client: httpx.AsyncClient, tool: str, inputs: SearchInputs
) -> list[PaperSearchHit]:
    endpoints = builtin_definitions()["alphaxiv"].endpoints
    assert tool in endpoints
    binding = endpoints[tool].bindings["academic"]
    assert binding.policy and binding.bind_search
    assert binding.result_type is PaperSearchHit and binding.supports_url is None
    defaults = {"difficulty": 4.5} if tool == "discover_papers" else {}
    options = prepare_options(binding.policy, defaults, {})
    bound = binding.bind_search(inputs, options, binding.policy)
    if bound is None:
        return []
    executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="alphaxiv")
    adapter = binding.factory(executor, api_url=_ENDPOINT, api_key=SecretValue("key"))
    assert isinstance(adapter, AcademicSearchProvider)
    return await adapter.search(bound.query, effective_options=bound.options)


_DUAL = SearchInputs(_QUERY, "  Question?  ", _TERMS)


@pytest.mark.parametrize(
    ("enabled", "selected", "inputs", "expected"),
    [
        ((_DISCOVER,), None, _DUAL, [_DISCOVER]),
        ((_FIND,), None, _DUAL, [_FIND]),
        (_BOTH, None, _DUAL, [_DISCOVER, _FIND]),
        (_BOTH, _DISCOVER, _DUAL, [_DISCOVER]),
        (_BOTH, None, SearchInputs(_QUERY, None, _TERMS), [_FIND]),
        (_BOTH, None, SearchInputs(None, "Question?"), []),
    ],
)
async def test_native_tool_calls(
    enabled: tuple[str, ...], selected: str | None, inputs: SearchInputs, expected: list[str]
) -> None:
    recorder = AlphaXivRecorder()
    defaults: dict[str, dict[str, object]] = {
        tool: {"difficulty": 4.5} if tool == _DISCOVER else {} for tool in enabled
    }
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        view = _pooled(client, defaults=defaults)
        providers = {"alphaxiv": (SearchEntry(selected),)} if selected is not None else None
        request = SearchRequest(inputs.keywords, inputs.question, providers)
        plan = prepare_plan(request, view)
        assert [call.key.instance for call in plan.calls] == expected
        if not expected:
            with pytest.raises(ExecutionFailure) as exc:
                await _collect(view, plan)
            assert exc.value.code == ErrorCode.NO_SEARCH_PROVIDERS
            assert recorder.calls == []
            return
        hits = await _collect(view, plan)
    assert sorted(recorder.tool_names) == sorted(expected)
    titles = {_DISCOVER: "Example discovery", _FIND: "Example lookup"}
    assert [hit.title for hit in hits] == [titles[name] for name in expected]
    for call in recorder.calls:
        if call.name == _DISCOVER:
            assert call.arguments == {
                "keywords": ["RAG", "open-domain QA"],
                "question": "  Question?  ",
                "difficulty": 4.5,
            }
        else:
            assert call.arguments == {"query": "RAG open-domain QA"}


@pytest.mark.parametrize("tool", _BOTH)
async def test_native_cancel_only_cleans_up_the_started_tool(tool: str) -> None:
    started = asyncio.Event()
    closed = asyncio.Event()
    sends = []

    async def handler(request: httpx.Request) -> httpx.Response:
        sends.append(read_call(request).name)
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()
        raise AssertionError

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        async with asyncio.timeout(2):
            task = asyncio.create_task(_native_search(client, tool, _DUAL))
            try:
                await started.wait()
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
    assert closed.is_set() and sends == [tool]


async def test_native_no_match_is_tool_specific() -> None:
    recorder = AlphaXivRecorder({_DISCOVER: _LOOKUP["no_match"], _FIND: _LOOKUP["no_match"]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        assert await _native_search(client, _FIND, _DUAL) == []
        with pytest.raises(ProtocolFailure):
            await _native_search(client, _DISCOVER, _DUAL)
        recorder.replies = {_DISCOVER: _DISCOVERY["rejected"]}
        assert await _native_search(client, _DISCOVER, _DUAL) == []
    assert recorder.tool_names == [_FIND, _DISCOVER, _DISCOVER]


@pytest.mark.parametrize("control", ["method", "toolName", "MCP-Session-Id", "format"])
async def test_discovery_rejects_injected_controls_before_dispatch(control: str) -> None:
    binding = builtin_definitions()["alphaxiv"].endpoints[_DISCOVER].bindings["academic"]
    recorder = AlphaXivRecorder()
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="alphaxiv")
        adapter = binding.factory(executor, api_url=_ENDPOINT, api_key=SecretValue("key"))
        assert isinstance(adapter, AcademicSearchProvider)
        options = PreparedOptions(
            {"difficulty": 5, control: "sentinel"}, True, goal="Question?", keywords=_TERMS
        )
        with pytest.raises(OptionError):
            await adapter.search(_QUERY, effective_options=options)
    assert recorder.calls == []
