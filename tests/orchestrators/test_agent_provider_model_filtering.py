import asyncio
from collections.abc import Sequence
from pathlib import Path

import pytest

from agent_search_gateway.contracts.execution import AgentInvocation, AgentTextRunner, ChatMessage
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.models import SearchEntry, SearchRequest
from agent_search_gateway.orchestrators.search import SearchOrchestrator
from agent_search_gateway.search_request import parse_search_request
from tests.support.agent_search import agent_orchestrator, web_markdown

INVOCATIONS = (
    AgentInvocation("a"),
    AgentInvocation("b", "m2"),
    AgentInvocation("c", "m1"),
)


def configured(
    directory: Path,
    invocations: tuple[AgentInvocation, ...] = INVOCATIONS,
) -> tuple[SearchOrchestrator, list[tuple[str, str | None]]]:
    calls: list[tuple[str, str | None]] = []

    def for_alias(alias: str) -> AgentTextRunner:
        async def runner(model: str | None, messages: Sequence[ChatMessage]) -> str:
            calls.append((alias, model))
            assert "## Result" in messages[0]["content"]
            return web_markdown(f"https://{alias}.test/{model or 'default'}", alias)

        return runner

    runners = {name: for_alias(name) for name in ("a", "b", "c")}
    return agent_orchestrator(directory, invocations, runners), calls


A_ENTRIES = (
    SearchEntry(interface="web"),
    SearchEntry(model="m1", interface="web"),
    SearchEntry(interface="web"),
)


@pytest.mark.parametrize(
    ("providers", "expected"),
    [
        (
            {
                "c": (SearchEntry(interface="web"),),
                "b": (SearchEntry(interface="web"),),
                "a": A_ENTRIES,
            },
            [("a", None), ("a", "m1"), ("a", None), ("b", "m2"), ("c", "m1")],
        ),
        ({"a": A_ENTRIES}, [("a", None), ("a", "m1"), ("a", None)]),
        (
            {
                "a": (SearchEntry(model="m1", interface="web"),),
                "c": (SearchEntry(model="m1", interface="web"),),
            },
            [("a", "m1"), ("c", "m1")],
        ),
        ({"a": (SearchEntry(model="m1", interface="web"),)}, [("a", "m1")]),
    ],
)
async def test_agent_selection_executes_only_requested_entries(
    tmp_path: Path,
    providers: dict[str, tuple[SearchEntry, ...]],
    expected: list[tuple[str, str | None]],
) -> None:
    search, calls = configured(tmp_path)
    path = Path(
        await search.search(
            SearchRequest(question="query", providers=providers), request_id="11111111"
        )
    )
    assert calls == expected
    assert path.name == "search-11111111.jsonl"
    calls.clear()
    await search.search(SearchRequest(question="query"), request_id="22222222")
    assert calls == [("a", None), ("b", "m2"), ("c", "m1")]


@pytest.mark.parametrize(
    ("selector", "entry", "message"),
    [
        ("missing", {}, "Search selector has no enabled match"),
        ("missing", {"model": "absent"}, "Search selector has no enabled match"),
        ("missing", {"model": "m1"}, "Search selector has no enabled match"),
        ("A", {}, "Search selector has no enabled match"),
        (" a ", {}, "Search selector has no enabled match"),
        ("llm-only", {}, "Search selector has no enabled match"),
        ("", {}, "Invalid search providers"),
        ("a", {"model": " "}, "Invalid search providers"),
    ],
)
async def test_agent_selectors_fail_before_any_generation(
    tmp_path: Path, selector: str, entry: dict[str, str], message: str
) -> None:
    search, calls = configured(tmp_path)
    with pytest.raises(InputFailure) as caught:
        await search.search(
            parse_search_request({"question": "query", "providers": {selector: [entry]}}),
            request_id="11111111",
        )
    assert caught.value.code is ErrorCode.BAD_REQUEST
    assert caught.value.message == message
    assert not calls and not list(tmp_path.glob("*.jsonl"))


@pytest.mark.parametrize("model", ["saved-harness-model", "M1", "m2", "absent"])
async def test_agent_model_override_preserves_unpinned_default(tmp_path: Path, model: str) -> None:
    search, calls = configured(tmp_path)
    await search.search(
        SearchRequest(question="q", providers={"a": (SearchEntry(model=model, interface="web"),)}),
        request_id="11111111",
    )
    await search.search(
        SearchRequest(question="q", providers={"a": (SearchEntry(interface="web"),)}),
        request_id="22222222",
    )
    assert calls == [("a", model), ("a", None)]


async def test_agent_direct_input_validation_order_and_empty_config(tmp_path: Path) -> None:
    search, calls = configured(tmp_path, ())
    with pytest.raises(ValueError, match="request ID"):
        await search.search(SearchRequest(), request_id="bad")
    with pytest.raises(InputFailure) as prompt_error:
        parse_search_request({"question": " ", "providers": {"": [{}]}})
    assert prompt_error.value.code is ErrorCode.BAD_REQUEST
    assert prompt_error.value.message == "Search text must be a nonblank UTF-8 string"
    with pytest.raises(InputFailure, match="Unknown search request field"):
        parse_search_request({"question": "q", "scope": "bad"})
    with pytest.raises(ExecutionFailure) as missing:
        await search.search(SearchRequest(question="q"), request_id="11111111")
    assert missing.value.code is ErrorCode.NO_SEARCH_PROVIDERS
    assert (
        missing.value.message
        == "No enabled search provider can use the supplied inputs and selection."
    )
    assert not calls and not list(tmp_path.glob("*.jsonl"))


async def test_concurrent_agent_selectors_do_not_change_configuration(tmp_path: Path) -> None:
    search, calls = configured(tmp_path)
    await asyncio.gather(
        search.search(
            SearchRequest(question="q", providers={"a": A_ENTRIES}), request_id="11111111"
        ),
        search.search(
            SearchRequest(
                question="q", providers={"b": (SearchEntry(model="m2", interface="web"),)}
            ),
            request_id="22222222",
        ),
    )
    assert sorted((alias, model or "") for alias, model in calls) == [
        ("a", ""),
        ("a", ""),
        ("a", "m1"),
        ("b", "m2"),
    ]
    calls.clear()
    await search.search(SearchRequest(question="q"), request_id="33333333")
    assert calls == [("a", None), ("b", "m2"), ("c", "m1")]
