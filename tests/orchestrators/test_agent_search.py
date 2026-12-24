import asyncio
import json
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from agent_search_gateway.academic.cached_resolver import CachedOAResolver
from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.contracts.execution import AgentInvocation, ChatMessage
from agent_search_gateway.contracts.results import OAResolution
from agent_search_gateway.errors import ErrorCode, ExecutionFailure
from agent_search_gateway.models import SearchEntry, SearchRequest
from agent_search_gateway.orchestrators.search import SearchOrchestrator
from agent_search_gateway.search_request import parse_search_request
from agent_search_gateway.storage.url_store import URLStore
from agent_search_gateway.url_normalization import normalize_url
from tests.support.agent_search import (
    MERGED_PAPER_ROW,
    SHARED_PAPER_ROW,
    RecordingRunner,
    WaitingAcademicProvider,
    agent_orchestrator,
    shared_paper,
    web_markdown,
)
from tests.support.fakes import FakeAcademicSearchProvider, FakeOAResolver


async def test_agent_web_search_writes_typed_web_schema(tmp_path: Path) -> None:
    assert hasattr(SearchOrchestrator, "search"), "Agent search workflow must be present"
    runner, store = RecordingRunner(), URLStore()
    search = agent_orchestrator(
        tmp_path, [AgentInvocation("agent")], {"agent": runner}, store=store
    )
    path = Path(
        await search.search(parse_search_request({"question": " query "}), request_id="11111111")
    )
    assert path.is_absolute() and path.name == "search-11111111.jsonl"
    assert path.read_bytes() == (
        b'{"type":"web","url":"https://example.test/web","abstract":"Agent result"}\n'
    )
    assert store.get(normalize_url("https://example.test/web")) is not None
    explicit = Path(
        await search.search(
            SearchRequest(question="query", providers={"agent": (SearchEntry(interface="web"),)}),
            request_id="22222222",
        )
    )
    assert explicit.read_bytes() == path.read_bytes()
    assert [call[0] for call in runner.calls] == [None, None]
    assert runner.calls[0][1][-1]["content"] == "query"


async def test_agent_web_preserves_order_and_admits_only_complete_parsed_results(
    tmp_path: Path,
) -> None:
    later_finished = asyncio.Event()

    async def first(model: str | None, messages: Sequence[ChatMessage]) -> str:
        await later_finished.wait()
        return web_markdown("https://EXAMPLE.test/first", "first")

    async def later(model: str | None, messages: Sequence[ChatMessage]) -> str:
        later_finished.set()
        return web_markdown("https://example.test/first", "duplicate") + web_markdown(
            "https://example.test/second",
            "second",
        )

    bad = RecordingRunner(
        web_markdown("https://example.test/not-admitted") + "## Result\nURL: missing-abstract"
    )
    empty = RecordingRunner(web_markdown("https://example.test/empty", ""))
    store = URLStore()
    search = agent_orchestrator(
        tmp_path,
        [AgentInvocation(name) for name in ("first", "bad", "later", "empty")],
        {"first": first, "bad": bad, "later": later, "empty": empty},
        store=store,
    )
    path = Path(await search.search(SearchRequest(question="query"), request_id="11111111"))
    assert [json.loads(line) for line in path.read_text().splitlines()] == [
        {"type": "web", "url": "https://example.test/first", "abstract": "first"},
        {"type": "web", "url": "https://example.test/second", "abstract": "second"},
    ]
    assert store.get(normalize_url("https://example.test/not-admitted")) is None
    assert store.get(normalize_url("https://example.test/empty")) is None


@pytest.mark.parametrize("successful_empty", [False, True])
async def test_agent_web_all_failure_vs_successful_empty(
    tmp_path: Path,
    successful_empty: bool,
) -> None:
    runners = {
        "a": RecordingRunner("invalid"),
        "b": RecordingRunner(
            web_markdown(abstract="") if successful_empty else "invalid",
        ),
    }
    search = agent_orchestrator(tmp_path, [AgentInvocation("a"), AgentInvocation("b")], runners)
    if successful_empty:
        path = Path(await search.search(SearchRequest(question="query"), request_id="11111111"))
        assert path.read_bytes() == b""
    else:
        with pytest.raises(ExecutionFailure) as caught:
            await search.search(SearchRequest(question="query"), request_id="11111111")
        assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
        assert not list(tmp_path.glob("*.jsonl"))


async def test_agent_and_academic_results_share_aggregation_and_admission(tmp_path: Path) -> None:
    first = FakeAcademicSearchProvider("crossref", [shared_paper()])
    second = FakeAcademicSearchProvider(
        "openalex",
        [
            replace(
                shared_paper(),
                source="openalex",
                source_id="W1",
                url="https://example.test/duplicate",
            )
        ],
    )
    broken = FakeAcademicSearchProvider(
        "core", failure=ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "failed")
    )
    runner = RecordingRunner()
    store = URLStore()
    resolver = FakeOAResolver(
        OAResolution(
            landing_url=normalize_url("https://example.test/open"),
            pdf_url=normalize_url("https://example.test/paper.pdf"),
            is_open_access=True,
            oa_status="gold",
        )
    )
    search = agent_orchestrator(
        tmp_path,
        [AgentInvocation("a")],
        {"a": runner},
        store=store,
        academic_providers=(first, second, broken),
        resolver=CachedOAResolver(resolver),
    )
    path = Path(await search.search(SearchRequest(question="papers"), request_id="11111111"))
    assert path.name == "search-11111111.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert rows == [
        {"type": "web", "url": "https://example.test/web", "abstract": "Agent result"},
        {
            **MERGED_PAPER_ROW,
            "pdf_url": "https://example.test/paper.pdf",
            "is_open_access": True,
            "oa_status": "gold",
        },
    ]
    assert resolver.calls == ["10.1000/shared"]
    assert store.get(normalize_url(rows[1]["url"])) is not None
    assert store.get(normalize_url(rows[1]["pdf_url"])) is None
    assert store.get(normalize_url("https://example.test/open")) is None
    assert first.calls == second.calls == broken.calls == ["papers"]
    again = await search.search(
        SearchRequest(
            question="again", providers={"openalex": (SearchEntry(interface="academic"),)}
        ),
        request_id="22222222",
    )
    assert json.loads(Path(again).read_text()) == {
        **rows[1],
        "sources": ["openalex"],
        "url": "https://example.test/duplicate",
        "citation_counts": {"openalex": 7},
    }
    assert second.calls == ["papers", "again"]
    assert len(runner.calls) == 1
    assert resolver.calls == ["10.1000/shared"]


async def test_agent_and_academic_aggregation_can_succeed_with_no_valid_records(
    tmp_path: Path,
) -> None:
    paper = FakeAcademicSearchProvider("crossref", [replace(shared_paper(), doi="invalid-doi")])
    runner = RecordingRunner("invalid")
    search = agent_orchestrator(
        tmp_path, [AgentInvocation("a")], {"a": runner}, academic_providers=[paper]
    )
    path = Path(await search.search(SearchRequest(question="q"), request_id="11111111"))
    assert path.read_bytes() == b""
    assert paper.calls == ["q"] and len(runner.calls) == 1


async def test_agent_and_academic_calls_overlap_and_write_web_then_paper(tmp_path: Path) -> None:
    both = asyncio.Barrier(2)
    paper = WaitingAcademicProvider(both.wait)
    calls: list[Sequence[ChatMessage]] = []

    async def runner(model: str | None, messages: Sequence[ChatMessage]) -> str:
        calls.append(messages)
        await both.wait()
        return web_markdown()

    search = agent_orchestrator(
        tmp_path, [AgentInvocation("a")], {"a": runner}, academic_providers=[paper]
    )
    async with asyncio.timeout(1):
        path = Path(await search.search(SearchRequest(question="q"), request_id="11111111"))
    assert paper.calls == ["q"] and len(calls) == 1
    assert [json.loads(line) for line in path.read_text().splitlines()] == [
        {"type": "web", "url": "https://example.test/web", "abstract": "Agent result"},
        SHARED_PAPER_ROW,
    ]


@pytest.mark.parametrize(
    ("web", "paper", "types"),
    [
        ("ok", "ok", ["web", "paper"]),
        ("ok", "bad", ["web"]),
        ("bad", "ok", ["paper"]),
        ("bad", "bad", None),
        ("empty", "bad", []),
        ("bad", "empty", []),
    ],
)
async def test_agent_academic_partial_success_matrix(
    tmp_path: Path,
    web: str,
    paper: str,
    types: list[str] | None,
) -> None:

    academic = FakeAcademicSearchProvider(
        "crossref",
        [replace(shared_paper(), doi="invalid-doi") if paper == "empty" else shared_paper()],
        failure=ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "failed")
        if paper == "bad"
        else None,
    )
    runner = RecordingRunner(
        "invalid Markdown"
        if web == "bad"
        else web_markdown(abstract="" if web == "empty" else "Agent result")
    )
    search = agent_orchestrator(
        tmp_path, [AgentInvocation("a")], {"a": runner}, academic_providers=[academic]
    )
    request = SearchRequest(question="q")
    if types is None:
        with pytest.raises(ExecutionFailure) as caught:
            await search.search(request, request_id="11111111")
        assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
        assert caught.value.message == "All search providers failed"
        assert not list(tmp_path.glob("*.jsonl"))
    else:
        path = Path(await search.search(request, request_id="11111111"))
        expected = {
            "web": {"type": "web", "url": "https://example.test/web", "abstract": "Agent result"},
            "paper": SHARED_PAPER_ROW,
        }
        assert [json.loads(line) for line in path.read_text().splitlines()] == [
            expected[kind] for kind in types
        ]
    assert len(runner.calls) == 1 and academic.calls == ["q"]


@pytest.mark.parametrize("limit", [1, 2])
async def test_agent_repeated_calls_share_the_provider_gate(tmp_path: Path, limit: int) -> None:
    gate = CapacityGate(limit)
    queued, second, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls: list[str | None] = []

    async def runner(model: str | None, messages: Sequence[ChatMessage]) -> str:
        if model == "second":
            queued.set()
        async with gate.lease():
            calls.append(model)
            if len(calls) == 2:
                second.set()
            await release.wait()
            return web_markdown()

    search = agent_orchestrator(tmp_path, [AgentInvocation("a")], {"a": runner})
    request = SearchRequest(
        question="q",
        providers={
            "a": (
                SearchEntry(model="first", interface="web"),
                SearchEntry(model="second", interface="web"),
            )
        },
    )
    task = asyncio.create_task(search.search(request, request_id="11111111"))
    try:
        async with asyncio.timeout(1):
            await queued.wait()
            if limit == 2:
                await second.wait()
            else:
                assert calls == ["first"] and not second.is_set()
            release.set()
            await task
        assert calls == ["first", "second"]
        assert gate.max_observed_in_use == limit and gate.in_use == 0
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
