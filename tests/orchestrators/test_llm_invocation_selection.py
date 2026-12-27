import tomllib
from collections.abc import AsyncIterator, Mapping
from contextlib import aclosing

import httpx
import pytest

from agent_search_gateway.config.resolve import resolve_config
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest, parse_search_request
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime.bindings import BoundInstance, build_bindings
from agent_search_gateway.search.plan import LLMCall, prepare_plan
from tests.support.http import recording_response_transport
from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML


@pytest.fixture
async def view() -> AsyncIterator[Mapping[InstanceKey, BoundInstance]]:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    for name, model in (
        ("openai_main", "gpt-5"),
        ("deepseek_main", "deepseek-v3"),
        ("azure_main", "gpt-5"),
    ):
        rows: list[dict[str, object]] = [
            {
                "name": "web",
                "interface": "web",
                "protocol": "openai",
                "endpoint": "chat_completions",
                "enabled": True,
                "model": model,
            }
        ]
        if name == "openai_main":
            rows[0]["extra_body"] = {"temperature": 0.1}
            rows.append(
                {
                    "interface": "web",
                    "protocol": "openai",
                    "endpoint": "chat_completions",
                    "enabled": True,
                    "name": "small",
                    "model": "gpt-5-mini",
                }
            )
        data["providers"][name] = {
            "type": "llm",
            "credentials": [{"api_url": "https://llm.test", "api_key_env": "POST_KEY"}],
            "instances": rows,
        }
    config = resolve_config(data, builtin_definitions(), {"POST_KEY": "synthetic"})
    transport, sent = recording_response_transport(500, b"")

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport)

    async with aclosing(await build_bindings(config, http_client_factory=factory)) as bindings:
        yield bindings.search_view
    assert not sent


def _plan(request: SearchRequest, view: Mapping[InstanceKey, BoundInstance]) -> list[LLMCall]:
    calls = prepare_plan(request, view).require_calls()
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
                ("openai_main", "gpt-5-mini", 0),
                ("deepseek_main", "deepseek-v3", 0),
                ("azure_main", "gpt-5", 0),
            ],
        ),
        (
            {
                "openai_main": (
                    SearchEntry("web"),
                    SearchEntry("small"),
                )
            },
            [("openai_main", "gpt-5", 0), ("openai_main", "gpt-5-mini", 1)],
        ),
        (
            {
                "azure_main": (SearchEntry("web"),),
                "openai_main": (SearchEntry("web"),),
            },
            [("openai_main", "gpt-5", 0), ("azure_main", "gpt-5", 0)],
        ),
        (
            {"openai_main": (SearchEntry("web"),)},
            [("openai_main", "gpt-5", 0)],
        ),
    ],
)
def test_llm_selection_matrix_preserves_alias_and_entry_order(
    view: Mapping[InstanceKey, BoundInstance],
    providers: dict[str, tuple[SearchEntry, ...]] | None,
    expected: list[tuple[str, str, int]],
) -> None:
    defaults = [item.resolved.invocation for item in view.values()]
    request = SearchRequest(question="q", providers=providers)
    selected = _plan(request, view)
    assert [
        (call.key.provider, call.invocation.model, call.ordinal) for call in selected
    ] == expected
    repeated = _plan(request, view)
    for first, second in zip(selected, repeated, strict=True):
        assert first.client is second.client
        assert first.invocation == second.invocation
        assert first.invocation is not second.invocation
        assert first.invocation.extra_body is not second.invocation.extra_body
    assert defaults == [item.resolved.invocation for item in view.values()]


def test_duplicate_pair_retains_distinct_extra_body_and_identity(
    view: Mapping[InstanceKey, BoundInstance],
) -> None:
    defaults = [item.resolved.invocation for item in view.values()]
    first = SearchEntry("web")
    second = SearchEntry("web", {"temperature": 0.9})
    request = SearchRequest(question="q", providers={"openai_main": (first, second, first)})
    calls = _plan(request, view)
    assert [call.ordinal for call in calls] == [0, 1, 2]
    assert [call.invocation.model for call in calls] == ["gpt-5"] * 3
    assert [call.invocation.extra_body for call in calls] == [
        {"temperature": 0.1},
        {"temperature": 0.9},
        {"temperature": 0.1},
    ]
    assert len({id(call.invocation) for call in calls}) == 3
    assert len({id(call.invocation.extra_body) for call in calls}) == 3
    assert defaults == [item.resolved.invocation for item in view.values()]
    assert second.extra_body == {"temperature": 0.9}


_INVALID = (
    "Invalid search providers. Entries accept only instance and extra_body. "
    "Use 'asg status' to choose an instance."
)


@pytest.mark.parametrize(
    ("selector", "entry", "message"),
    [
        ("OPENAI_MAIN", {}, "Search selector has no enabled match"),
        (" openai_main ", {}, "Search selector has no enabled match"),
        ("", {}, _INVALID),
        (" \t ", {"model": "gpt-5"}, _INVALID),
        ("openai_main", {"model": ""}, _INVALID),
        ("openai_main", {"model": " \t "}, _INVALID),
    ],
)
def test_llm_selector_exactness_and_blank_values(
    view: Mapping[InstanceKey, BoundInstance], selector: str, entry: dict[str, str], message: str
) -> None:
    with pytest.raises(InputFailure) as error:
        request = parse_search_request({"question": "q", "providers": {selector: [entry]}})
        _plan(request, view)
    assert error.value.code is ErrorCode.BAD_REQUEST
    assert error.value.message == message


def test_llm_empty_runtime_distinguishes_invalid_and_unavailable_selection() -> None:
    with pytest.raises(ExecutionFailure) as error:
        _plan(SearchRequest(question="q"), {})
    assert error.value.code is ErrorCode.NO_SEARCH_PROVIDERS
    assert (
        error.value.message
        == "No enabled search provider can use the supplied inputs and selection."
    )
    with pytest.raises(InputFailure, match="Search selector has no enabled match"):
        _plan(
            SearchRequest(
                question="q",
                providers={"missing": (SearchEntry("missing"),)},
            ),
            {},
        )


@pytest.mark.parametrize("selector", ["azure_main", "openai_main", "fetch_only"])
def test_llm_options_cannot_target_a_separate_alias(selector: str) -> None:
    with pytest.raises(InputFailure) as error:
        parse_search_request(
            {
                "question": "prompt",
                "providers": {"deepseek_main": [{"instance": "web"}]},
                "options": {selector: {}},
            }
        )
    assert error.value.code is ErrorCode.BAD_REQUEST
    assert error.value.message == "Invalid search request. See 'asg status' for instances."
