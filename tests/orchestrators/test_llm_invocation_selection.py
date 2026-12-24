import pytest

from agent_search_gateway.contracts.execution import LLMInvocation
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.models import SearchEntry, SearchRequest
from agent_search_gateway.orchestrators.search_plan import LLMCall, prepare_calls
from agent_search_gateway.search_request import parse_search_request


def _invocations() -> tuple[LLMInvocation, ...]:
    return (
        LLMInvocation("openai_main", "gpt-5", {"temperature": 0.1}),
        LLMInvocation("deepseek_main", "deepseek-v3"),
        LLMInvocation("azure_main", "gpt-5"),
    )


def _plan(request: SearchRequest, invocations: tuple[LLMInvocation, ...]) -> list[LLMCall]:
    calls = prepare_calls(
        request,
        llm_invocations=invocations,
        llm_protocols={item.provider: ("openai", "chat_completions") for item in invocations},
    )
    selected = [call for call in calls if isinstance(call, LLMCall)]
    assert len(calls) == len(selected)
    return selected


@pytest.mark.parametrize(
    ("providers", "expected"),
    [
        (
            None,
            [
                ("openai_main", "gpt-5", 0),
                ("deepseek_main", "deepseek-v3", 0),
                ("azure_main", "gpt-5", 0),
            ],
        ),
        (
            {
                "openai_main": (
                    SearchEntry(interface="web"),
                    SearchEntry(model="gpt-5-mini", interface="web"),
                )
            },
            [("openai_main", "gpt-5", 0), ("openai_main", "gpt-5-mini", 1)],
        ),
        (
            {
                "azure_main": (SearchEntry(model="gpt-5", interface="web"),),
                "openai_main": (SearchEntry(model="gpt-5", interface="web"),),
            },
            [("openai_main", "gpt-5", 0), ("azure_main", "gpt-5", 0)],
        ),
        (
            {"openai_main": (SearchEntry(model="gpt-5", interface="web"),)},
            [("openai_main", "gpt-5", 0)],
        ),
    ],
)
def test_llm_selection_matrix_preserves_alias_and_entry_order(
    providers: dict[str, tuple[SearchEntry, ...]] | None, expected: list[tuple[str, str, int]]
) -> None:
    defaults = _invocations()
    selected = _plan(SearchRequest(question="q", providers=providers), defaults)
    assert [
        (call.key.provider, call.invocation.model, call.ordinal) for call in selected
    ] == expected
    assert all(call.invocation is not default for call in selected for default in defaults)
    assert defaults == _invocations()


def test_duplicate_pair_retains_distinct_extra_body_and_identity() -> None:
    defaults = _invocations()
    first = SearchEntry(interface="web")
    second = SearchEntry(extra_body={"temperature": 0.9}, interface="web")
    request = SearchRequest(question="q", providers={"openai_main": (first, second, first)})
    calls = _plan(request, defaults)
    assert [call.ordinal for call in calls] == [0, 1, 2]
    assert [call.invocation.model for call in calls] == ["gpt-5"] * 3
    assert [call.invocation.extra_body for call in calls] == [
        {"temperature": 0.1},
        {"temperature": 0.9},
        {"temperature": 0.1},
    ]
    assert len({id(call.invocation) for call in calls}) == 3
    assert len({id(call.invocation.extra_body) for call in calls}) == 3
    assert defaults == _invocations()
    assert second.extra_body == {"temperature": 0.9}


@pytest.mark.parametrize(
    ("selector", "entry", "message"),
    [
        ("OPENAI_MAIN", {}, "Search selector has no enabled match"),
        (" openai_main ", {}, "Search selector has no enabled match"),
        ("", {}, "Invalid search providers"),
        (" \t ", {"model": "gpt-5"}, "Invalid search providers"),
        ("openai_main", {"model": ""}, "Invalid search providers"),
        ("openai_main", {"model": " \t "}, "Invalid search providers"),
    ],
)
def test_llm_selector_exactness_and_blank_values(
    selector: str, entry: dict[str, str], message: str
) -> None:
    with pytest.raises(InputFailure) as error:
        request = parse_search_request({"question": "q", "providers": {selector: [entry]}})
        _plan(request, _invocations())
    assert error.value.code is ErrorCode.BAD_REQUEST
    assert error.value.message == message


def test_llm_empty_runtime_distinguishes_invalid_and_unavailable_selection() -> None:
    with pytest.raises(ExecutionFailure) as error:
        _plan(SearchRequest(question="q"), ())
    assert error.value.code is ErrorCode.NO_SEARCH_PROVIDERS
    assert (
        error.value.message
        == "No enabled search provider can use the supplied inputs and selection."
    )
    with pytest.raises(InputFailure, match="Search selector has no enabled match"):
        _plan(
            SearchRequest(
                question="q",
                providers={"missing": (SearchEntry(model="missing-model", interface="web"),)},
            ),
            (),
        )


@pytest.mark.parametrize("selector", ["azure_main", "openai_main", "fetch_only"])
def test_llm_options_cannot_target_a_separate_alias(selector: str) -> None:
    with pytest.raises(InputFailure) as error:
        parse_search_request(
            {
                "question": "prompt",
                "providers": {"deepseek_main": [{"interface": "web"}]},
                "options": {selector: {}},
            }
        )
    assert error.value.code is ErrorCode.BAD_REQUEST
    assert error.value.message == "Unknown search request field"
