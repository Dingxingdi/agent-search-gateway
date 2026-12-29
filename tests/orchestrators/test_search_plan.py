import tomllib
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from agent_search_gateway.academic.cached_resolver import CachedOAResolver
from agent_search_gateway.config.resolve import resolve_config
from agent_search_gateway.contracts import requests
from agent_search_gateway.contracts.execution import LLMInvocation
from agent_search_gateway.contracts.inputs import BoundSearch, SearchInputs
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.options import OperationPolicy, PreparedOptions
from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest, parse_search_request
from agent_search_gateway.credentials.pool import CredentialPool
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.llm import prompts
from agent_search_gateway.providers.llm.pooled import PooledLLMClient
from agent_search_gateway.providers.native.pooled import (
    PooledAcademicProvider,
    PooledOAResolver,
    PooledWebProvider,
)
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime import Runtime, build_bindings
from agent_search_gateway.search import plan, selection
from agent_search_gateway.search.selection import Selected, resolve_selection
from agent_search_gateway.storage.paths import RuntimePaths
from tests.support.fakes import (
    FakeAcademicSearchProvider,
    FakeKeywordSearchProvider,
    FakeLLMClient,
    pooled_web,
)
from tests.support.http import recording_response_transport
from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML
from tests.support.llm_stages import pooled_test_llm
from tests.support.search_input_cases import YOU_FREE
from tests.support.search_view import llm_instance, paper_instance, search_view, web_instance


async def test_invalid_ineligible_final_instance_prevents_every_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    credentials = [{"api_url": "https://search.test", "api_key_env": "SEARCH_KEY"}]
    data["providers"] = {
        "tavily": {
            "credentials": credentials,
            "instances": [
                {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
            ],
        },
        **data["providers"],
        "antigravity": {
            "credentials": [{}],
            "instances": [{"name": "web", "interface": "web", "enabled": True}],
        },
        "unpaywall": {
            "credentials": [{"contact_email_env": "OA"}],
            "instances": [
                {"name": "doi", "interface": "resolve", "endpoint": "doi", "enabled": True}
            ],
        },
        "alphaxiv": {
            "credentials": credentials,
            "instances": [
                {
                    "name": "discover_papers",
                    "interface": "academic",
                    "endpoint": "discover_papers",
                    "enabled": True,
                    "extra_body": {"difficulty": 5},
                }
            ],
        },
    }
    data["providers"]["local"]["instances"].append(
        {
            "name": "web",
            "interface": "web",
            "protocol": "openai",
            "endpoint": "responses",
            "model": "same",
            "enabled": True,
        }
    )
    config = resolve_config(
        data,
        builtin_definitions(),
        {"POST_KEY": "model", "SEARCH_KEY": "synthetic", "OA": "oa@example.test"},
    )
    transport, sent = recording_response_transport(500, b"")
    monkeypatch.setenv("HOME", str(tmp_path))
    paths = RuntimePaths.from_home(tmp_path)
    request = requests.parse_search_request(
        {
            "keywords": ["K"],
            "providers": {
                "tavily": [{}],
                "alphaxiv": [
                    {"instance": "discover_papers", "extra_body": {"question": "PRIVATE"}}
                ],
            },
            "include_others": True,
        }
    )

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport)

    async with aclosing(await build_bindings(config, http_client_factory=factory)) as bindings:
        reserve, launch, resolve, complete = AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()
        monkeypatch.setattr(CredentialPool, "try_reserve", reserve)
        monkeypatch.setattr("asyncio.create_subprocess_exec", launch)
        assert bindings.resolver is not None
        monkeypatch.setattr(bindings.resolver, "resolve", resolve)
        monkeypatch.setattr(PooledLLMClient, "complete_text", complete)

        bind = Mock(side_effect=AssertionError("binding preceded static option validation"))
        monkeypatch.setattr(PooledWebProvider, "bind_prepared_search", bind)
        with pytest.raises(InputFailure) as caught:
            plan.prepare_plan(request, bindings.search_view)
        bind.assert_not_called()
        assert caught.value.code is ErrorCode.BAD_REQUEST
        assert caught.value.message == "Invalid provider options"
        assert caught.value.__context__ is caught.value.__cause__ is None
        for probe in reserve, launch, resolve, complete:
            probe.assert_not_called()
        assert sent == []
        assert not list(paths.results_dir.glob("*"))


async def test_generated_instances_validate_without_question_and_own_their_defaults() -> None:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    data["providers"]["local"]["instances"].append(
        {
            "protocol": "openai",
            "endpoint": "responses",
            "name": "academic",
            "interface": "academic",
            "model": "fixed",
            "enabled": True,
            "extra_body": {"meta": {"fields": [0, 1], "keep": True}},
        }
    )
    data["providers"]["antigravity"] = {
        "credentials": [{}],
        "instances": [{"name": "web", "interface": "web", "enabled": True}],
    }
    config = resolve_config(data, builtin_definitions(), {"POST_KEY": "model"})
    transport, sent = recording_response_transport(500, b"")

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport)

    async with aclosing(await build_bindings(config, http_client_factory=factory)) as bindings:
        view = bindings.search_view
        for name, override in (("local", {"input": "PRIVATE"}), ("antigravity", {})):
            invalid = requests.parse_search_request(
                {"keywords": ["K"], "providers": {name: [{"extra_body": override}]}}
            )
            with pytest.raises(InputFailure) as caught:
                plan.prepare_plan(invalid, view)
            assert caught.value.code is ErrorCode.BAD_REQUEST
            assert caught.value.__context__ is None

        skipped = plan.prepare_plan(requests.SearchRequest(keywords=("K",)), view)
        assert not skipped.calls and [item.position for item in skipped.skipped] == [0, 1]
        entry = {"extra_body": {"meta": {"fields": [2]}}}
        request = requests.parse_search_request(
            {
                "question": " PRIVATE ",
                "providers": {"local": [entry, entry, {}]},
                "include_others": True,
            }
        )
        first, second, default, agent = plan.prepare_plan(request, view).require_calls()
        assert isinstance(first, plan.LLMCall) and isinstance(second, plan.LLMCall)
        assert isinstance(default, plan.LLMCall) and isinstance(agent, plan.AgentCall)
        assert first.interface == "academic" and first.invocation.model == "fixed"
        assert first.client is view[InstanceKey("local", "academic")].target
        assert first.invocation.private and first.invocation.search_prepared
        assert agent.interface == "web" and agent.invocation.model is None
        assert agent.runner is view[InstanceKey("antigravity", "web")].target
        assert first.question == agent.question == " PRIVATE "
        assert "PRIVATE" not in repr((first, agent))
        meta = first.invocation.extra_body["meta"]
        assert isinstance(meta, dict)
        meta["fields"].append(3)
        assert second.invocation.extra_body == {"meta": {"fields": [2], "keep": True}}
        assert default.invocation.extra_body == {"meta": {"fields": [0, 1], "keep": True}}
        assert (first.ordinal, second.ordinal, default.ordinal, agent.ordinal) == (0, 1, 2, 0)

        oversized = requests.parse_search_request(
            {
                "question": "Q",
                "providers": {"local": [{"extra_body": {"meta": {"value": "x" * 131_073}}}]},
                "include_others": True,
            }
        )
        large, sibling = plan.prepare_plan(oversized, view).require_calls()
        assert isinstance(large, plan.LLMCall) and isinstance(sibling, plan.AgentCall)
        with pytest.raises(ExecutionFailure) as budget:
            await large.client.complete_text(
                large.invocation, prompts.llm_search_messages(large.question)
            )
        assert budget.value.reason == "input_budget_unfit"
    assert sent == []


async def test_explicit_instance_claims_provider_even_when_input_is_missing() -> None:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    credentials = [{"api_url": "https://search.test", "api_key_env": "SEARCH_KEY"}]
    data["providers"]["linkup"] = {
        "credentials": credentials,
        "instances": [
            {
                "interface": "web",
                "endpoint": "search",
                "name": "fast",
                "enabled": True,
                "extra_body": {"depth": "fast"},
            },
            {
                "interface": "web",
                "endpoint": "search",
                "name": "deep",
                "enabled": True,
                "extra_body": {"depth": "deep"},
            },
        ],
    }
    data["providers"]["tavily"] = {
        "credentials": credentials,
        "instances": [
            {"interface": "web", "endpoint": "search", "name": "general", "enabled": True}
        ],
    }
    config = resolve_config(
        data, builtin_definitions(), {"POST_KEY": "model", "SEARCH_KEY": "synthetic"}
    )
    transport, sent = recording_response_transport(500, b"")

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport)

    request = requests.parse_search_request(
        {"question": "Q", "providers": {"linkup": [{"instance": "fast"}]}, "include_others": True}
    )
    async with aclosing(await build_bindings(config, http_client_factory=factory)) as bindings:
        view = bindings.search_view
        fast = InstanceKey("linkup", "fast")
        deep = InstanceKey("linkup", "deep")
        other = InstanceKey("tavily", "general")
        inputs = SearchInputs(None, request.question)
        for key in (fast, deep, other):
            target = view[key].target
            assert isinstance(target, PooledWebProvider)
            options = target.prepare_search_options(None)
            assert (target.bind_prepared_search(inputs, options) is None) == (key == fast)

        selected = selection.resolve_selection(request, view)
        assert [(item.key, item.ordinal, item.position) for item in selected] == [
            (fast, 0, 0),
            (other, 0, 1),
        ]
        prepared = plan.prepare_plan(request, view)
        assert [(call.key, call.position) for call in prepared.calls] == [(other, 1)]
        assert prepared.skipped == (plan.SearchPosition(fast, "web", 0, 0),)
    assert sent == []


_INVALID_PROVIDERS = (
    "Invalid search providers. Entries accept only instance and extra_body. "
    "Use 'asg status' to choose an instance."
)


def _general(name: str) -> PooledWebProvider:
    return web_instance(FakeKeywordSearchProvider(name), instance="general")


def _papers() -> PooledAcademicProvider:
    return paper_instance(FakeAcademicSearchProvider("valyu"), instance="papers")


def test_explicit_valyu_web_claims_the_entire_name() -> None:
    web = InstanceKey("valyu", "general")
    academic = InstanceKey("valyu", "papers")
    other = InstanceKey("other", "general")
    view = search_view(_general("valyu"), _papers(), _general("other"))
    request = parse_search_request(
        {
            "keywords": ["terms"],
            "providers": {"valyu": [{"instance": "general"}]},
            "include_others": True,
        }
    )
    assert [(s.key, s.ordinal) for s in resolve_selection(request, view)] == [
        (web, 0),
        (other, 0),
    ]

    expanded = parse_search_request(
        {"keywords": ["terms"], "providers": {"valyu": [{}, {"instance": "general"}]}}
    )
    assert [(s.key, s.ordinal) for s in resolve_selection(expanded, view)] == [
        (web, 0),
        (academic, 0),
        (web, 1),
    ]


@pytest.mark.parametrize("academic_first", [False, True])
def test_name_expands_in_config_order_before_include_others(academic_first: bool) -> None:
    first = InstanceKey("first", "general")
    web_valyu = InstanceKey("valyu", "general")
    academic_valyu = InstanceKey("valyu", "papers")
    main = InstanceKey("main", "general")
    entry = SearchEntry()

    valyu = (_papers(), _general("valyu")) if academic_first else (_general("valyu"), _papers())
    assert resolve_selection(
        SearchRequest(
            question="Question",
            providers={"valyu": (entry, entry)},
            include_others=True,
        ),
        search_view(_general("first"), *valyu, _general("main")),
    ) == (
        Selected(first, 0, 0, entry),
        Selected(web_valyu, 0, 1, entry),
        Selected(academic_valyu, 0, 2, entry),
        Selected(web_valyu, 1, 3, entry),
        Selected(academic_valyu, 1, 4, entry),
        Selected(main, 0, 5, entry),
    )


@pytest.mark.parametrize("reverse_selectors", [False, True], ids=["config-order", "reverse-order"])
def test_explicit_instances_keep_config_and_array_order(
    reverse_selectors: bool,
) -> None:
    first = InstanceKey("first", "general")
    web_valyu = InstanceKey("valyu", "general")
    academic_valyu = InstanceKey("valyu", "papers")
    selectors = [
        ("first", [{}]),
        (
            "valyu",
            [
                {"instance": "general", "extra_body": {"depth": "deep"}},
                {"instance": "general"},
                {"instance": "papers", "extra_body": {"max_num_results": 5}},
            ],
        ),
    ]
    if reverse_selectors:
        selectors.reverse()
    request = parse_search_request({"keywords": ["terms"], "providers": dict(selectors)})

    assert resolve_selection(
        request, search_view(_general("first"), _general("valyu"), _papers())
    ) == (
        Selected(first, 0, 0, SearchEntry()),
        Selected(web_valyu, 0, 1, SearchEntry(extra_body={"depth": "deep"}, instance="general")),
        Selected(web_valyu, 1, 2, SearchEntry(instance="general")),
        Selected(
            academic_valyu, 2, 3, SearchEntry(extra_body={"max_num_results": 5}, instance="papers")
        ),
    )


@pytest.mark.parametrize("include_others", [None, False, True])
def test_absent_provider_map_selects_all_enabled_keys(include_others: bool | None) -> None:
    view = search_view(_general("first"), _papers(), _general("main"), _general("helper"))
    keys = (
        InstanceKey("first", "general"),
        InstanceKey("valyu", "papers"),
        InstanceKey("main", "general"),
        InstanceKey("helper", "general"),
    )
    request = SearchRequest(question="Question", include_others=include_others)

    assert resolve_selection(request, view) == (
        Selected(keys[0], 0, 0, SearchEntry()),
        Selected(keys[1], 0, 1, SearchEntry()),
        Selected(keys[2], 0, 2, SearchEntry()),
        Selected(keys[3], 0, 3, SearchEntry()),
    )


def test_no_enabled_search_keys_leaves_an_empty_selection() -> None:
    assert resolve_selection(SearchRequest(question="Question"), {}) == ()


def test_name_selects_only_enabled_peer() -> None:
    academic_valyu = InstanceKey("valyu", "papers")
    entry = SearchEntry()
    assert resolve_selection(
        SearchRequest(keywords=("terms",), providers={"valyu": (entry,)}, include_others=False),
        search_view(_general("first"), _papers()),
    ) == (Selected(academic_valyu, 0, 0, entry),)


@pytest.mark.parametrize(
    "selector",
    ["unknown", "Valyu", "tinyfish", "unpaywall"],
)
def test_selector_without_enabled_match_is_rejected(selector: str) -> None:
    view = search_view(_general("valyu"), _general("main"))
    request = parse_search_request(
        {"question": "Question", "providers": {selector: [{}]}, "include_others": True}
    )

    with pytest.raises(InputFailure) as error:
        resolve_selection(request, view)

    assert error.value.code is ErrorCode.BAD_REQUEST
    assert error.value.message == "Search selector has no enabled match"


@pytest.mark.parametrize("include_others", [False, True])
@pytest.mark.parametrize("reverse_entries", [False, True])
def test_disabled_instance_rejects_entire_name(include_others: bool, reverse_entries: bool) -> None:
    view = search_view(_general("valyu"), _general("other"))
    entries = [{}, {"instance": "papers"}]
    if reverse_entries:
        entries.reverse()
    request = parse_search_request(
        {
            "question": "Question",
            "providers": {"valyu": entries},
            "include_others": include_others,
        }
    )
    with pytest.raises(InputFailure) as error:
        resolve_selection(request, view)
    assert error.value.code is ErrorCode.BAD_REQUEST
    assert error.value.message == "Search selector has no enabled match"


@pytest.mark.parametrize(
    "name", ["vendor:lab:main", "agent:vendor:lab:main", "llm:web:main", "Web:valyu"]
)
def test_colons_in_provider_names_are_rejected(name: str) -> None:
    with pytest.raises(InputFailure) as error:
        parse_search_request({"question": "Question", "providers": {name: [{}]}})
    assert error.value.code is ErrorCode.BAD_REQUEST
    assert error.value.message == _INVALID_PROVIDERS


@pytest.fixture
async def idle_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Runtime]:
    """Observe the real pools and prohibit work at all dispatch boundaries."""
    limits = {"max_concurrency": 1, "rate_limits": [{"requests": 5, "period_seconds": 60}]}
    paid = {"api_key_env": "KEY", "api_url": "https://provider.test", **limits}
    raw = {
        "providers": {
            "valyu": {
                "instances": [
                    {"interface": "web", "endpoint": "search", "name": "general", "enabled": True},
                    {
                        "endpoint": "search",
                        "name": "papers",
                        "interface": "academic",
                        "enabled": True,
                    },
                ],
                "credentials": [paid],
            },
            "epochal": {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
                ],
                "credentials": [paid],
            },
            "linkup": {
                "instances": [
                    {
                        "name": "search",
                        "interface": "web",
                        "endpoint": "search",
                        "enabled": True,
                        "extra_body": {"depth": "standard"},
                    }
                ],
                "credentials": [paid],
            },
            "youcom": {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
                ],
                "credential_strategy": "fill_first",
                "credentials": [paid, {"api_url": YOU_FREE, **limits}],
            },
            "arxiv": {
                "instances": [
                    {"name": "query", "interface": "academic", "endpoint": "query", "enabled": True}
                ],
                "credentials": [{"api_url": "https://paper.test/api?tenant=west", **limits}],
            },
            "alphaxiv": {
                "credentials": [paid],
                "instances": [
                    {
                        "name": "get_paper_content",
                        "interface": "fetch",
                        "endpoint": "get_paper_content",
                        "enabled": True,
                    },
                    {
                        "name": "discover_papers",
                        "interface": "academic",
                        "endpoint": "discover_papers",
                        "enabled": True,
                        "extra_body": {"difficulty": 5, "published_after": "2020-01-01"},
                    },
                ],
            },
            "unpaywall": {
                "instances": [
                    {"name": "doi", "interface": "resolve", "endpoint": "doi", "enabled": True}
                ],
                "credentials": [{"contact_email_env": "OA", **limits}],
            },
            "main": {
                "type": "llm",
                "instances": [
                    {
                        "name": "web",
                        "interface": "web",
                        "protocol": "openai",
                        "endpoint": "responses",
                        "enabled": True,
                        "model": "default",
                    },
                    {
                        "name": "processing",
                        "protocol": "openai",
                        "endpoint": "responses",
                        "enabled": True,
                        "interface": "processing",
                        "model": "default",
                    },
                ],
                "credentials": [paid],
            },
            "antigravity": {
                "credentials": [{}],
                "instances": [
                    {"name": "web", "interface": "web", "enabled": True, "model": "PRIVATE"}
                ],
            },
        },
        "fetch_llm": {"providers": [{"provider": "main", "instance": "processing"}]},
    }
    config = resolve_config(
        raw,
        builtin_definitions(),
        {"KEY": "test", "OA": "oa@example.test"},
    )
    paths = RuntimePaths.from_home(tmp_path)
    send = Mock(side_effect=AssertionError("unexpected HTTP request"))
    runtime = await Runtime.build(
        config,
        paths,
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(send)),
    )
    try:
        reserve, launch, resolve = AsyncMock(), AsyncMock(), AsyncMock()
        monkeypatch.setattr(CredentialPool, "try_reserve", reserve)
        monkeypatch.setattr("asyncio.create_subprocess_exec", launch)
        assert isinstance(runtime.bindings.resolver, CachedOAResolver)
        monkeypatch.setattr(runtime.bindings.resolver, "resolve", resolve)
        providers = (
            *(
                bound.target
                for bound in runtime.bindings.search_view.values()
                if bound.resolved.kind != "agent"
            ),
            runtime.bindings.resolver._resolver,
        )

        def snapshot() -> tuple[object, ...]:
            state: list[object] = []
            for provider in providers:
                assert isinstance(
                    provider,
                    (PooledWebProvider, PooledAcademicProvider, PooledLLMClient, PooledOAResolver),
                )
                state.append(provider._pool._cursor)
                for member in provider._pool._members:
                    assert member.capacity and member.rate
                    state.extend(
                        (
                            member.capacity.in_use,
                            member.capacity.max_observed_in_use,
                            member.rate._last_sent,
                        )
                    )
            return (*state, dict(runtime.store._records), tuple(paths.results_dir.glob("*")))

        before = snapshot()
        yield runtime
        assert snapshot() == before
        for probe in (reserve, launch, resolve, send):
            probe.assert_not_called()
    finally:
        await runtime.aclose()


def test_invalid_last_incompatible_entry_blocks_all_cost(idle_runtime: Runtime) -> None:
    request = SearchRequest(
        keywords=("terms",),
        include_others=True,
        providers={
            "main": (
                SearchEntry(instance="web"),
                SearchEntry(instance="web", extra_body={"model": "PRIVATE"}),
            )
        },
    )
    with pytest.raises(InputFailure) as caught:
        _prepare(idle_runtime, request)
    assert caught.value.code is ErrorCode.BAD_REQUEST
    assert caught.value.message == "Invalid provider options"
    assert caught.value.__context__ is caught.value.__cause__ is None


def _prepare(runtime: Runtime, request: SearchRequest) -> tuple[plan.SearchCall, ...]:
    return plan.prepare_plan(request, runtime.bindings.search_view).require_calls()


@pytest.mark.parametrize(
    ("selector", "entry"),
    [
        pytest.param("valyu", {"interface": "web", "model": "PRIVATE"}, id="web-model"),
        pytest.param(
            "valyu", {"instance": "general", "extra_body": {"model": "PRIVATE"}}, id="native-model"
        ),
        pytest.param("arxiv", {"interface": "academic", "model": "PRIVATE"}, id="academic-model"),
        pytest.param("antigravity", {"instance": "web", "model": "--PRIVATE"}, id="agent-flag"),
        pytest.param(
            "main", {"instance": "web", "extra_body": {"model": "PRIVATE"}}, id="llm-model"
        ),
    ],
)
def test_removed_model_fields_fail_before_planning(
    idle_runtime: Runtime, selector: str, entry: dict[str, object]
) -> None:
    with pytest.raises(InputFailure) as caught:
        parse_search_request(
            {"question": "Q", "include_others": True, "providers": {selector: [{}, entry]}}
        )
    assert caught.value.code is ErrorCode.BAD_REQUEST
    assert caught.value.message == _INVALID_PROVIDERS
    assert caught.value.__context__ is caught.value.__cause__ is None


@pytest.mark.parametrize(
    ("selector", "entry"),
    [
        pytest.param(
            "epochal",
            {"instance": "search", "extra_body": {"include_text": False}},
            id="epochal-body",
        ),
        pytest.param("epochal", {"extra_body": {"num_results": 21}}, id="epochal-limit"),
        pytest.param("alphaxiv", {"extra_body": {"difficulty": True}}, id="alpha-effort"),
        pytest.param(
            "alphaxiv",
            {"instance": "discover_papers", "extra_body": {"_meta": {}}},
            id="alpha-control",
        ),
        pytest.param(
            "alphaxiv",
            {"instance": "discover_papers", "extra_body": {"published_before": "2019-01-01"}},
            id="alpha-merged",
        ),
        pytest.param(
            "arxiv", {"instance": "query", "extra_body": {"query": "PRIVATE"}}, id="arxiv-skip"
        ),
        pytest.param(
            "arxiv",
            {"instance": "query", "extra_body": {"max_results": True}},
            id="arxiv-count",
        ),
        pytest.param(
            "arxiv", {"instance": "query", "extra_body": {"sortBy": "PRIVATE"}}, id="arxiv-sort"
        ),
        pytest.param(
            "arxiv",
            {"instance": "query", "extra_body": {"sortOrder": "PRIVATE"}},
            id="arxiv-order",
        ),
        pytest.param("antigravity", {"instance": "web", "extra_body": {}}, id="last-agent-body"),
        pytest.param(
            "main", {"instance": "web", "extra_body": {"input": "PRIVATE"}}, id="llm-input"
        ),
        pytest.param("main", {"instance": "web", "extra_body": {"store": True}}, id="llm-control"),
        pytest.param("valyu", {"extra_body": {"format": "PRIVATE"}}, id="shared-alias"),
        pytest.param("youcom", {"extra_body": {"MCP-Session-Id": "PRIVATE"}}, id="fallback"),
        pytest.param(
            "valyu", {"instance": "general", "extra_body": {"api_url": "PRIVATE"}}, id="endpoint"
        ),
        pytest.param(
            "valyu", {"instance": "general", "extra_body": {"x": {"proxy": "PRIVATE"}}}, id="proxy"
        ),
        pytest.param(
            "valyu", {"instance": "general", "extra_body": {"api_key": "PRIVATE"}}, id="credential"
        ),
        pytest.param(
            "valyu", {"instance": "general", "extra_body": {"rate_limits": []}}, id="limits"
        ),
    ],
)
def test_invalid_entry_cannot_leave_a_partial_plan(
    idle_runtime: Runtime, selector: str, entry: dict[str, object]
) -> None:
    request = parse_search_request(
        {"question": "Q", "include_others": True, "providers": {selector: [{}, entry]}}
    )
    with pytest.raises(InputFailure) as caught:
        _prepare(idle_runtime, request)
    assert caught.value.code is ErrorCode.BAD_REQUEST
    assert caught.value.message == "Invalid provider options"
    assert caught.value.__context__ is caught.value.__cause__ is None


def test_bad_implicit_llm_default_is_checked_without_a_question(idle_runtime: Runtime) -> None:
    view = dict(idle_runtime.bindings.search_view)
    key = InstanceKey("main", "web")
    bound = view[key]
    view[key] = replace(bound, resolved=replace(bound.resolved, _defaults={"input": "PRIVATE"}))
    with pytest.raises(InputFailure) as caught:
        plan.prepare_plan(SearchRequest(keywords=("K",)), view)
    assert caught.value.code is ErrorCode.BAD_REQUEST
    assert caught.value.message == "Invalid provider options"
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    ("provider", "instance"),
    [("main", "papers"), ("main", "processing"), ("alphaxiv", "get_paper_content")],
    ids=["unknown", "processing", "fetch"],
)
def test_selection_errors_precede_any_binding(
    idle_runtime: Runtime, provider: str, instance: str
) -> None:
    request = parse_search_request(
        {
            "keywords": ["K"],
            "include_others": True,
            "providers": {
                "valyu": [{"extra_body": {"query": "PRIVATE"}}],
                provider: [{"instance": instance}],
            },
        }
    )
    with pytest.raises(InputFailure) as caught:
        _prepare(idle_runtime, request)
    assert caught.value.code is ErrorCode.BAD_REQUEST
    assert caught.value.message == "Search selector has no enabled match"


@pytest.mark.parametrize("selector", [None, "arxiv", "main", "antigravity"])
def test_valid_selection_with_no_usable_input_does_not_expand(
    idle_runtime: Runtime, selector: str | None
) -> None:
    request = SearchRequest(
        keywords=None if selector == "arxiv" else ("K",),
        question="Q" if selector == "arxiv" else None,
        providers={selector: (SearchEntry(instance="query" if selector == "arxiv" else "web"),)}
        if selector
        else None,
    )
    with pytest.raises(ExecutionFailure) as caught:
        if selector is None:
            plan.prepare_plan(request, {}).require_calls()
        else:
            _prepare(idle_runtime, request)
    assert caught.value.code is ErrorCode.NO_SEARCH_PROVIDERS
    assert (
        caught.value.message
        == "No enabled search provider can use the supplied inputs and selection."
    )


def test_compatible_entries_preserve_provider_order_and_duplicate_ordinals(
    idle_runtime: Runtime,
) -> None:
    request = parse_search_request(
        {
            "keywords": [" a b ", "c "],
            "question": " PRIVATE ",
            "providers": {
                "antigravity": [{"instance": "web"}],
                "main": [
                    {"instance": "web", "extra_body": {"meta": [1]}},
                    {"instance": "web", "extra_body": {"meta": [1]}},
                ],
                "arxiv": [{"instance": "query"}],
                "valyu": [{"instance": "general", "extra_body": {"format": "json"}}],
            },
        }
    )
    calls = _prepare(idle_runtime, request)
    web, paper, first, second, agent = calls
    assert isinstance(web, plan.WebCall)
    assert web.provider is idle_runtime.bindings.search_view[InstanceKey("valyu", "general")].target
    assert web.binding.query == "a b c"
    assert web.binding.options and web.binding.options.values["format"] == "json"
    assert isinstance(paper, plan.AcademicCall)
    assert paper.provider is idle_runtime.bindings.search_view[InstanceKey("arxiv", "query")].target
    assert paper.binding.query == "a b c"
    assert isinstance(first, plan.LLMCall) and isinstance(second, plan.LLMCall)
    assert (first.ordinal, second.ordinal) == (0, 1)
    assert first.invocation.extra_body == second.invocation.extra_body == {"meta": [1]}
    assert first.invocation.extra_body["meta"] is not second.invocation.extra_body["meta"]
    assert isinstance(agent, plan.AgentCall)
    assert agent.invocation.model == "PRIVATE"
    assert first.question == second.question == agent.question == " PRIVATE "
    assert "PRIVATE" not in repr(calls)


@pytest.mark.parametrize("explicit", [False, True])
def test_alphaxiv_selection_ignores_fetch_namespace(idle_runtime: Runtime, explicit: bool) -> None:
    selector = "alphaxiv"
    fields = {"instance": "discover_papers"} if explicit else {}
    entries = [{**fields, "extra_body": {"difficulty": 3}}, fields]
    calls = _prepare(
        idle_runtime,
        parse_search_request(
            {
                "keywords": ["graph", "neural networks"],
                "question": "Q",
                "providers": {selector: entries},
                "include_others": True,
            }
        ),
    )
    papers = [c for c in calls if isinstance(c, plan.AcademicCall) and c.key.provider == "alphaxiv"]
    assert [c.ordinal for c in papers] == [0, 1]
    assert [c.binding.options.values["difficulty"] for c in papers if c.binding.options] == [3, 5]
    assert [c.ordinal for c in calls if c.key.provider == "epochal"] == [0]
    with pytest.raises(ExecutionFailure) as skipped:
        _prepare(
            idle_runtime, parse_search_request({"question": "Q", "providers": {selector: entries}})
        )
    assert skipped.value.code is ErrorCode.NO_SEARCH_PROVIDERS
    invalid_maps: tuple[dict[str, object], ...] = (
        {"alphaxiv": [{"instance": "get_paper_content"}]},
        {"alphaxiv": [{}, {"instance": "get_paper_content"}]},
    )
    for invalid in invalid_maps:
        with pytest.raises(InputFailure) as bad:
            _prepare(idle_runtime, parse_search_request({"keywords": ["K"], "providers": invalid}))
        assert bad.value.code is ErrorCode.BAD_REQUEST


def test_include_others_cannot_restore_an_incompatible_default(idle_runtime: Runtime) -> None:
    request = parse_search_request(
        {
            "question": "Q",
            "providers": {
                "arxiv": [{"instance": "query"}],
                "linkup": [{"extra_body": {"depth": "fast"}}],
                "valyu": [{"instance": "general"}, {"instance": "general"}],
            },
            "include_others": True,
        }
    )
    calls = _prepare(idle_runtime, request)
    assert [(call.interface, call.key.provider, call.ordinal) for call in calls] == [
        ("web", "valyu", 0),
        ("web", "valyu", 1),
        ("web", "epochal", 0),
        ("web", "youcom", 0),
        ("web", "main", 0),
        ("web", "antigravity", 0),
    ]


def test_preflight_checks_complete_compiled_query_and_static_pairs(idle_runtime: Runtime) -> None:
    prefix = (
        "https://paper.test/api?tenant=west&search_query=%28ti%3A%C3%A9+OR+abs%3A%C3%A9%29&pad="
    )
    padding = "x" * (65_536 - len(prefix))

    def request(pad: str) -> SearchRequest:
        return SearchRequest(
            keywords=("é",),
            providers={"arxiv": (SearchEntry(extra_body={"pad": pad}, instance="query"),)},
            include_others=True,
        )

    calls = _prepare(idle_runtime, request(padding))
    assert calls[-1].key == InstanceKey("arxiv", "query")
    skipped = plan.prepare_plan(request(padding), idle_runtime.bindings.search_view).skipped
    assert [(item.key, item.position) for item in skipped] == [
        (InstanceKey("alphaxiv", "discover_papers"), 6),
        (InstanceKey("main", "web"), 7),
        (InstanceKey("antigravity", "web"), 8),
    ]
    with pytest.raises(InputFailure) as caught:
        _prepare(idle_runtime, request(padding + "x"))
    assert caught.value.code is ErrorCode.BAD_REQUEST
    assert caught.value.message == "Invalid provider options"
    assert caught.value.__context__ is None


def test_skipped_entry_does_not_hide_invalid_static_field(idle_runtime: Runtime) -> None:
    with pytest.raises(InputFailure) as caught:
        _prepare(
            idle_runtime,
            SearchRequest(
                question="Q",
                providers={"arxiv": (SearchEntry(extra_body={"tenant": "PRIVATE"}),)},
                include_others=True,
            ),
        )
    assert caught.value.code is ErrorCode.BAD_REQUEST


def test_depth_starts_at_native_root(idle_runtime: Runtime) -> None:
    body: dict[str, object] = {"leaf": None}
    for _ in range(31):
        body = {"child": body}

    def request(fields: dict[str, object]) -> SearchRequest:
        return parse_search_request(
            {
                "question": "Q",
                "providers": {
                    "valyu": [
                        {"instance": "general"},
                        {"instance": "general", "extra_body": fields},
                    ]
                },
            }
        )

    first, second = _prepare(idle_runtime, request(body))
    assert (first.ordinal, second.ordinal) == (0, 1)
    with pytest.raises(InputFailure) as caught:
        _prepare(idle_runtime, request({"another": body}))
    assert caught.value.code is ErrorCode.BAD_REQUEST
    assert caught.value.message == _INVALID_PROVIDERS
    assert caught.value.__context__ is None


def test_planner_uses_binding_even_for_an_unfamiliar_name() -> None:
    policy = OperationPolicy(protected=(("paint", "canvas"),))
    web = pooled_web(
        FakeKeywordSearchProvider("ochre"),
        adapter_key=("search", "web"),
        policies={"search": policy},
    )
    request = SearchRequest(
        question="Q", providers={"ochre": (SearchEntry(extra_body={"paint": None}),)}
    )
    with pytest.raises(InputFailure) as caught:
        plan.prepare_plan(request, search_view(web))
    assert caught.value.code is ErrorCode.BAD_REQUEST

    def broken(fields: dict[str, object]) -> None:
        raise ValueError("policy defect")

    broken_provider = pooled_web(
        FakeKeywordSearchProvider("ochre"),
        adapter_key=("search", "web"),
        policies={"search": OperationPolicy(validate=broken)},
    )
    with pytest.raises(ValueError, match="policy defect"):
        plan.prepare_plan(SearchRequest(question="Q"), search_view(broken_provider))


@pytest.mark.parametrize(
    ("fields", "expected_terms", "expected_question", "expected_keywords"),
    [
        (
            {"keywords": [" RAG ", "open-domain QA", "RAG"], "question": " Which methods? "},
            "RAG open-domain QA RAG",
            " Which methods? ",
            ("RAG", "open-domain QA", "RAG"),
        ),
        (
            {"keywords": ["RAG open-domain QA RAG"], "question": " Which methods? "},
            "RAG open-domain QA RAG",
            " Which methods? ",
            ("RAG open-domain QA RAG",),
        ),
        (
            {"keywords": [' "東京  大学" ', "AND", "-arXiv"]},
            '"東京  大学" AND -arXiv',
            None,
            ('"東京  大学"', "AND", "-arXiv"),
        ),
        ({"question": " Which methods? "}, None, " Which methods? ", None),
    ],
    ids=["multiple-terms", "same-expression", "literal-syntax", "question-only"],
)
def test_planner_preserves_keyword_boundaries(
    fields: dict[str, object],
    expected_terms: str | None,
    expected_question: str | None,
    expected_keywords: tuple[str, ...] | None,
) -> None:
    recorded: list[SearchInputs] = []

    def bind(
        inputs: SearchInputs, options: PreparedOptions | None, policy: OperationPolicy | None
    ) -> BoundSearch:
        recorded.append(inputs)
        query = inputs.terms or inputs.question
        assert query is not None
        return BoundSearch(query, options)

    provider = web_instance(FakeKeywordSearchProvider("ochre"), bind_search=bind)
    catalog = search_view(provider)
    [call] = plan.prepare_plan(parse_search_request(fields), catalog).require_calls()

    assert isinstance(call, plan.WebCall)
    assert call.binding.query == (expected_terms or expected_question)
    [inputs] = recorded
    assert (inputs.terms, inputs.question) == (expected_terms, expected_question)
    assert inputs.keywords == expected_keywords


def test_plain_provider_only_accepts_a_plain_query() -> None:
    adapter = FakeKeywordSearchProvider("plain")
    provider = web_instance(adapter)
    [call] = plan.prepare_plan(
        SearchRequest(keywords=("K",), question="Q"), search_view(provider)
    ).require_calls()
    assert isinstance(call, plan.WebCall)
    assert call.provider is provider and call.binding == BoundSearch("Q", None)
    assert adapter.calls == []
    with pytest.raises(InputFailure) as caught:
        plan.prepare_plan(
            SearchRequest(question="Q", providers={"plain": (SearchEntry(extra_body={}),)}),
            search_view(provider),
        )
    assert caught.value.code is ErrorCode.BAD_REQUEST


def test_linkup_skips_only_the_ineligible_ordinal(idle_runtime: Runtime) -> None:
    calls = _prepare(
        idle_runtime,
        SearchRequest(
            question="Q",
            providers={
                "linkup": (
                    SearchEntry(extra_body={"depth": "fast"}),
                    SearchEntry(extra_body={"depth": "deep"}),
                )
            },
            include_others=True,
        ),
    )
    [linkup] = [call for call in calls if call.key == InstanceKey("linkup", "search")]
    assert isinstance(linkup, plan.WebCall)
    assert linkup.ordinal == 1 and linkup.binding.query == "Q"
    assert linkup.binding.options and linkup.binding.options.values["depth"] == "deep"


async def test_budget_and_compiler_failures_remain_per_invocation(idle_runtime: Runtime) -> None:
    view = dict(idle_runtime.bindings.search_view)
    key = InstanceKey("main", "web")
    bound = view[key]
    view[key] = replace(bound, resolved=replace(bound.resolved, model="x" * 131_073))
    calls = plan.prepare_plan(
        SearchRequest(
            keywords=('""',),
            question="Q",
            providers={
                "valyu": (SearchEntry(instance="general"),),
                "arxiv": (SearchEntry(extra_body={"max_results": 2}),),
                "main": (SearchEntry(instance="web"),),
            },
        ),
        view,
    ).require_calls()
    sibling, arxiv, llm = calls
    assert isinstance(sibling, plan.WebCall)
    assert isinstance(arxiv, plan.AcademicCall)
    assert arxiv.binding.query == '""'
    assert isinstance(llm, plan.LLMCall)
    with pytest.raises(ExecutionFailure) as caught:
        await llm.client.complete_text(llm.invocation, prompts.llm_search_messages(llm.question))
    assert caught.value.reason == "input_budget_unfit"


def test_missing_llm_policy_is_internal_and_does_not_echo_alias() -> None:
    client = pooled_test_llm(FakeLLMClient("PRIVATE"))
    bound = llm_instance(client, LLMInvocation("PRIVATE", "default"))
    invalid = replace(bound, resolved=replace(bound.resolved, policy=None))
    with pytest.raises(RuntimeError, match="^Missing LLM option policy$"):
        plan.prepare_plan(SearchRequest(question="Q"), search_view(invalid))
