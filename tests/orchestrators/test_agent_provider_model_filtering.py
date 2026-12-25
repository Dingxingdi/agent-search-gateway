import asyncio
from collections.abc import Sequence
from pathlib import Path

import pytest

from agent_search_gateway.contracts import requests
from agent_search_gateway.contracts.execution import AgentInvocation, AgentTextRunner, ChatMessage
from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest, parse_search_request
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.search.execution import SearchExecutor
from tests.support.agent_search import agent_orchestrator, web_markdown

_INVALID_PROVIDERS = (
    "Invalid search providers. Entries accept only instance and extra_body. "
    "Use 'asg status' to choose an instance."
)

INVOCATIONS = (
    AgentInvocation("a"),
    AgentInvocation("a", "m1"),
    AgentInvocation("b", "m2"),
    AgentInvocation("c", "m1"),
)


def configured(
    directory: Path,
    invocations: tuple[AgentInvocation, ...] = INVOCATIONS,
) -> tuple[SearchExecutor, list[tuple[str, str | None]]]:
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
    SearchEntry(instance="web"),
    SearchEntry(instance="m1"),
    SearchEntry(instance="web"),
)


@pytest.mark.parametrize(
    ("providers", "expected"),
    [
        (
            {
                "c": (SearchEntry(),),
                "b": (SearchEntry(),),
                "a": A_ENTRIES,
            },
            [("a", None), ("a", "m1"), ("a", None), ("b", "m2"), ("c", "m1")],
        ),
        ({"a": A_ENTRIES}, [("a", None), ("a", "m1"), ("a", None)]),
        (
            {
                "a": (SearchEntry(instance="m1"),),
                "c": (SearchEntry(instance="m1"),),
            },
            [("a", "m1"), ("c", "m1")],
        ),
        ({"a": (SearchEntry(instance="m1"),)}, [("a", "m1")]),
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
    assert calls == [("a", None), ("a", "m1"), ("b", "m2"), ("c", "m1")]


@pytest.mark.parametrize(
    ("selector", "entry", "message"),
    [
        ("missing", {}, "Search selector has no enabled match"),
        ("missing", {"instance": "absent"}, "Search selector has no enabled match"),
        ("missing", {"instance": "m1"}, "Search selector has no enabled match"),
        ("A", {}, "Search selector has no enabled match"),
        (" a ", {}, "Search selector has no enabled match"),
        ("llm-only", {}, "Search selector has no enabled match"),
        (
            "",
            {},
            _INVALID_PROVIDERS,
        ),
        (
            "a",
            {"instance": " "},
            _INVALID_PROVIDERS,
        ),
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
def test_agent_model_override_is_rejected(model: str) -> None:
    with pytest.raises(InputFailure, match="instance") as caught:
        requests.parse_search_request(
            {"question": "q", "providers": {"antigravity": [{"model": model}]}}
        )
    assert caught.value.code is ErrorCode.BAD_REQUEST
    assert model not in caught.value.message


async def test_agent_direct_input_validation_order_and_empty_config(tmp_path: Path) -> None:
    search, calls = configured(tmp_path, ())
    with pytest.raises(ValueError, match="request ID"):
        await search.search(SearchRequest(), request_id="bad")
    with pytest.raises(InputFailure) as prompt_error:
        parse_search_request({"question": " ", "providers": {"": [{}]}})
    assert prompt_error.value.code is ErrorCode.BAD_REQUEST
    assert prompt_error.value.message == "Search text must be a nonblank UTF-8 string"
    with pytest.raises(InputFailure, match="Invalid search request"):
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
            SearchRequest(question="q", providers={"b": (SearchEntry(instance="m2"),)}),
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
    assert calls == [("a", None), ("a", "m1"), ("b", "m2"), ("c", "m1")]
