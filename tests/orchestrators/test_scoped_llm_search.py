import asyncio
import json
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from agent_search_gateway.academic.cached_resolver import CachedOAResolver
from agent_search_gateway.contracts.execution import (
    AcademicSearchProvider,
    AgentInvocation,
    ChatMessage,
    LLMClient,
    LLMInvocation,
    OAResolver,
)
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.search.execution import SearchExecutor, run_generated
from agent_search_gateway.search.plan import AgentCall, LLMCall
from agent_search_gateway.storage.result_writer import ResultWriter
from agent_search_gateway.storage.url_store import URLStore
from agent_search_gateway.url_normalization import normalize_url
from tests.support.agent_search import (
    MERGED_PAPER_ROW,
    SHARED_PAPER_ROW,
    WaitingAcademicProvider,
    shared_paper,
)
from tests.support.fakes import FakeAcademicSearchProvider, FakeLLMClient, FakeOAResolver
from tests.support.llm_stages import pooled_test_llm
from tests.support.logging import structured_test_logger
from tests.support.search_view import llm_instance, paper_instance, search_view

WEB_BLOCK = "## Result\nURL: https://example.com/web\nAbstract: Web abstract"
WEB_ROW = {"type": "web", "url": "https://example.com/web", "abstract": "Web abstract"}


@pytest.mark.parametrize("kind", ["llm", "agent"])
@pytest.mark.parametrize("response", ["   ", {"value": "PRIVATE"}, "## PRIVATE", None])
async def test_generated_failure_is_local_and_omits_payloads(kind: str, response: object) -> None:
    logger, stream = structured_test_logger("tests.search.generated.failure")
    key = InstanceKey("local", "papers")
    target = AsyncMock(return_value=response)
    client = FakeLLMClient("local")
    call: LLMCall | AgentCall
    if kind == "llm":
        invocation = LLMInvocation("local", "fixed", {"vendor": "PRIVATE"}, search_prepared=True)
        call = LLMCall(key, "academic", 0, 1, client, invocation, "PRIVATE")
    else:
        call = AgentCall(key, "academic", 0, 1, target, AgentInvocation("local"), "PRIVATE")
    with patch.object(client, "complete_text", target), pytest.raises(ExecutionFailure):
        await run_generated(call, logger=logger)
    target.assert_awaited_once()
    assert target.await_args is not None
    argument = target.await_args.args[0]
    assert argument is (call.invocation if isinstance(call, LLMCall) else None)
    logged = stream.getvalue()
    assert logged.count("event=provider_failed") == 1
    assert "event=provider_completed" not in logged and "PRIVATE" not in logged


@pytest.mark.parametrize("kind", ["llm", "agent"])
async def test_generated_cancellation_propagates_without_resending(kind: str) -> None:
    key = InstanceKey("local", "general")
    target = AsyncMock(side_effect=asyncio.CancelledError)
    client = FakeLLMClient("local")
    call: LLMCall | AgentCall
    if kind == "llm":
        call = LLMCall(key, "web", 0, 0, client, LLMInvocation("local", "fixed"), "query")
    else:
        call = AgentCall(key, "web", 0, 0, target, AgentInvocation("local"), "query")
    with patch.object(client, "complete_text", target), pytest.raises(asyncio.CancelledError):
        await run_generated(call)
    target.assert_awaited_once()


def make_orchestrator(
    tmp_path: Path,
    clients: Mapping[str, LLMClient],
    *,
    academic: Sequence[AcademicSearchProvider] = (),
    resolver: OAResolver | None = None,
    invocations: tuple[LLMInvocation, ...] | None = None,
) -> SearchExecutor:
    if invocations is None:
        invocations = tuple(LLMInvocation(name, f"{name}-model") for name in clients)
    pooled = {name: pooled_test_llm(client) for name, client in clients.items()}
    return SearchExecutor(
        search_view=search_view(
            *(
                llm_instance(
                    pooled[item.provider],
                    item,
                    instance=item.model,
                    api_endpoint="chat_completions",
                )
                for item in invocations
            ),
            *(paper_instance(provider) for provider in academic),
        ),
        store=URLStore(),
        result_writer=ResultWriter(tmp_path),
        paper_resolver=resolver,
    )


async def test_one_invalid_invocation_prevents_all_selected_work(tmp_path: Path) -> None:
    first = FakeLLMClient("first", text_result=WEB_BLOCK)
    last = FakeLLMClient("last", text_result=WEB_BLOCK)
    paper = FakeAcademicSearchProvider("crossref", [shared_paper()])
    resolver = FakeOAResolver()
    search = make_orchestrator(
        tmp_path, {"first": first, "last": last}, academic=[paper], resolver=resolver
    )
    valid = SearchEntry(extra_body={"temperature": 0.5})
    request = SearchRequest(
        question="prompt",
        providers={
            "first": (valid,),
            "last": (
                SearchEntry(),
                SearchEntry(extra_body={"messages": []}),
            ),
        },
        include_others=True,
    )
    with pytest.raises(InputFailure) as error:
        await search.search(request, request_id="12341234")
    assert error.value.code is ErrorCode.BAD_REQUEST
    assert not first.text_calls and not last.text_calls and not paper.calls and not resolver.calls
    assert search._store.get(normalize_url("https://example.com/web")) is None
    assert not list(tmp_path.iterdir())

    path = await search.search(
        SearchRequest(question="prompt", providers={"first": (valid,)}, include_others=True),
        request_id="43214321",
    )
    assert len(first.text_calls) == len(last.text_calls) == 1
    assert first.text_calls[0][0].extra_body == {"temperature": 0.5}
    assert last.text_calls[0][0].extra_body == {}
    assert paper.calls == ["prompt"] and resolver.calls == ["10.1000/shared"]
    assert [json.loads(row) for row in Path(path).read_text().splitlines()] == [
        WEB_ROW,
        SHARED_PAPER_ROW,
    ]


@pytest.mark.parametrize("include_large", [False, True])
async def test_llm_options_preserve_each_selected_invocation(
    tmp_path: Path, include_large: bool
) -> None:
    snapshots: list[LLMInvocation] = []

    class MutatingClient(FakeLLMClient):
        async def complete_text(
            self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
        ) -> str:
            snapshots.append(deepcopy(invocation))
            nested = invocation.extra_body["nested"]
            assert isinstance(nested, dict)
            if "c" in nested:
                nested["c"].append(99)
            nested.clear()
            return WEB_BLOCK

    clients = {alias: MutatingClient(alias) for alias in ("main", "other")}
    original = (
        LLMInvocation("main", "small", {"nested": {"a": 1}}),
        LLMInvocation("main", "large", {"nested": {"a": 1}}),
        LLMInvocation("other", "small", {"nested": {"b": 2}}),
    )
    configured = deepcopy(original)
    entries = [
        SearchEntry(instance="small", extra_body={"nested": {"c": [5]}}),
        SearchEntry(instance="small", extra_body={"nested": {"a": 3, "c": [5]}}),
    ]
    if include_large:
        entries.append(SearchEntry(instance="large", extra_body={"nested": {"a": 4, "c": [5]}}))
    request = SearchRequest(
        question="prompt",
        providers={"main": tuple(entries), "other": (SearchEntry(),)},
    )
    before = deepcopy(request)
    search = make_orchestrator(tmp_path, clients, invocations=configured)
    path = await search.search(request, request_id="11122233")
    expected = [
        LLMInvocation(
            "main",
            "small",
            {"nested": {"a": 1, "c": [5]}},
            options_supplied=True,
            search_prepared=True,
        ),
        LLMInvocation(
            "main",
            "small",
            {"nested": {"a": 3, "c": [5]}},
            options_supplied=True,
            search_prepared=True,
        ),
    ]
    if include_large:
        expected.append(
            LLMInvocation(
                "main",
                "large",
                {"nested": {"a": 4, "c": [5]}},
                options_supplied=True,
                search_prepared=True,
            )
        )
    expected.append(LLMInvocation("other", "small", {"nested": {"b": 2}}, search_prepared=True))
    assert snapshots == expected
    assert configured == original and request == before
    assert "nested" not in Path(path).read_text()

    snapshots.clear()
    await search.search(SearchRequest(question="plain"), request_id="11223344")
    assert snapshots == [
        LLMInvocation("main", "small", {"nested": {"a": 1}}, search_prepared=True),
        LLMInvocation("main", "large", {"nested": {"a": 1}}, search_prepared=True),
        LLMInvocation("other", "small", {"nested": {"b": 2}}, search_prepared=True),
    ]
    assert configured == original and request == before


@pytest.mark.parametrize("count", [1, 2])
async def test_unlimited_search_invocations_reach_barrier_concurrently(
    tmp_path: Path, count: int
) -> None:
    barrier = asyncio.Barrier(2 * count)

    class BarrierClient(FakeLLMClient):
        async def complete_text(
            self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
        ) -> str:
            await barrier.wait()
            return await super().complete_text(invocation, messages)

    first = BarrierClient("first", text_result=WEB_BLOCK)
    second = BarrierClient("second", text_result=WEB_BLOCK)
    clients = {client.name: pooled_test_llm(client) for client in (first, second)}
    search = make_orchestrator(tmp_path, clients)
    request = SearchRequest(
        question="prompt",
        providers={
            "first": (SearchEntry(),) * count,
            "second": (SearchEntry(),) * count,
        },
    )
    async with asyncio.timeout(1):
        path = await search.search(request, request_id="10101010")
    assert len(first.text_calls) == len(second.text_calls) == count
    assert json.loads(Path(path).read_text()) == WEB_ROW


async def test_llm_implicit_and_explicit_entries_each_write_one_typed_web_row(
    tmp_path: Path,
) -> None:
    client = FakeLLMClient("one", text_result=WEB_BLOCK)
    search = make_orchestrator(tmp_path, {"one": client})
    default = Path(await search.search(SearchRequest(question="prompt"), request_id="11111111"))
    explicit = Path(
        await search.search(
            SearchRequest(question="prompt", providers={"one": (SearchEntry(),)}),
            request_id="22222222",
        )
    )
    assert default.name == "search-11111111.jsonl"
    assert (
        default.read_bytes()
        == explicit.read_bytes()
        == b'{"type":"web","url":"https://example.com/web","abstract":"Web abstract"}\n'
    )
    assert len(client.text_calls) == 2
    assert all("## Result" in messages[0]["content"] for _, messages in client.text_calls)


async def test_llm_parser_failure_is_isolated_from_academic_aggregation(tmp_path: Path) -> None:
    malformed = FakeLLMClient("malformed", text_result="not web grammar")
    clients = {
        "good": FakeLLMClient("good", text_result=WEB_BLOCK),
        "malformed": malformed,
        "duplicate": FakeLLMClient("duplicate", text_result=WEB_BLOCK),
    }
    first = FakeAcademicSearchProvider("crossref", [shared_paper()])
    duplicate = FakeAcademicSearchProvider(
        "openalex", [replace(shared_paper(), source="openalex", source_id="W1")]
    )
    search = make_orchestrator(tmp_path, clients, academic=[first, duplicate])
    path = Path(await search.search(SearchRequest(question="prompt"), request_id="33333333"))
    web, paper = [json.loads(line) for line in path.read_text().splitlines()]
    assert web == WEB_ROW
    assert paper == MERGED_PAPER_ROW
    assert all(len(client.text_calls) == 1 for client in clients.values())

    all_bad = make_orchestrator(tmp_path / "all-bad", {"malformed": malformed})
    with pytest.raises(ExecutionFailure) as caught:
        await all_bad.search(SearchRequest(question="prompt"), request_id="44444444")
    assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    assert not list((tmp_path / "all-bad").glob("*.jsonl"))


async def test_llm_and_academic_calls_overlap_and_write_web_then_paper(tmp_path: Path) -> None:
    barrier = asyncio.Barrier(2)

    class Client(FakeLLMClient):
        async def complete_text(
            self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
        ) -> str:
            await barrier.wait()
            return await super().complete_text(invocation, messages)

    client = Client("one", text_result=WEB_BLOCK)
    resolver = FakeOAResolver()

    async def wait_once() -> None:
        if len(paper.calls) == 1:
            await barrier.wait()

    paper = WaitingAcademicProvider(wait_once)
    search = make_orchestrator(
        tmp_path, {"one": client}, academic=[paper], resolver=CachedOAResolver(resolver)
    )
    async with asyncio.timeout(1):
        path = Path(await search.search(SearchRequest(question="prompt"), request_id="55555555"))
    assert [json.loads(line) for line in path.read_text().splitlines()] == [
        WEB_ROW,
        SHARED_PAPER_ROW,
    ]
    assert len(client.text_calls) == 1 and paper.calls == ["prompt"]
    again = await search.search(
        SearchRequest(question="again", providers={"crossref": (SearchEntry(),)}),
        request_id="66666666",
    )
    assert json.loads(Path(again).read_text()) == SHARED_PAPER_ROW
    assert resolver.calls == ["10.1000/shared"]
    assert len(client.text_calls) == 1 and paper.calls == ["prompt", "again"]


@pytest.mark.parametrize(
    ("web", "paper_ok", "expected"),
    [
        ("ok", True, [WEB_ROW, SHARED_PAPER_ROW]),
        ("ok", False, [WEB_ROW]),
        ("failed", True, [SHARED_PAPER_ROW]),
        ("empty", False, []),
        ("failed", False, None),
    ],
)
async def test_llm_and_academic_partial_success_matrix(
    tmp_path: Path, web: str, paper_ok: bool, expected: list[dict[str, object]] | None
) -> None:
    client = FakeLLMClient(
        "one",
        text_result="## Result\nURL: https://example.com/empty\nAbstract:"
        if web == "empty"
        else WEB_BLOCK,
        failure=ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "model failed")
        if web == "failed"
        else None,
    )
    paper = FakeAcademicSearchProvider(
        "crossref",
        [shared_paper()],
        failure=None
        if paper_ok
        else ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "paper failed"),
    )
    search = make_orchestrator(tmp_path, {"one": client}, academic=[paper])
    request = SearchRequest(
        question="prompt",
        providers={"one": (SearchEntry(extra_body={"temperature": 0.5}),)},
        include_others=True,
    )
    if expected is None:
        with pytest.raises(ExecutionFailure) as caught:
            await search.search(request, request_id="88888888")
        assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
        assert not list(tmp_path.glob("*.jsonl"))
    else:
        path = Path(await search.search(request, request_id="66666666"))
        assert [json.loads(line) for line in path.read_text().splitlines()] == expected
    assert len(client.text_calls) == 1 and paper.calls == ["prompt"]
