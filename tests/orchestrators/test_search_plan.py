from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from agent_search_gateway.academic.cached_resolver import CachedOAResolver
from agent_search_gateway.config import resolve_config
from agent_search_gateway.credential_pool import CredentialPool
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.llm import prompts
from agent_search_gateway.models import AgentInvocation, LLMInvocation, SearchEntry, SearchRequest
from agent_search_gateway.orchestrators import search_plan
from agent_search_gateway.orchestrators.search_plan import SearchKey, Selected, resolve_selection
from agent_search_gateway.paths import RuntimePaths
from agent_search_gateway.provider_options import OperationPolicy, PreparedOptions
from agent_search_gateway.providers.academic.defaults import (
    build_default_academic_registry,
    build_default_oa_resolver_registry,
)
from agent_search_gateway.providers.defaults import build_default_registry
from agent_search_gateway.providers.pooled import (
    PooledAcademicProvider,
    PooledLLMClient,
    PooledOAResolver,
    PooledWebProvider,
)
from agent_search_gateway.providers.search_inputs import BoundSearch, SearchInputs
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.search_request import parse_search_request
from tests.support.fakes import FakeKeywordSearchProvider, pooled_web
from tests.support.search_input_cases import YOU_FREE


def test_bare_alias_expands_in_config_order_before_include_others() -> None:
    first = SearchKey("web", "first")
    web_valyu = SearchKey("web", "valyu")
    academic_valyu = SearchKey("academic", "valyu")
    main = SearchKey("llm", "main")
    entry = SearchEntry()

    assert resolve_selection(
        (first, web_valyu, academic_valyu, main),
        SearchRequest(
            question="Question",
            providers={"valyu": (entry, entry)},
            include_others=True,
        ),
    ) == (
        Selected(first, 0, entry),
        Selected(web_valyu, 0, entry),
        Selected(web_valyu, 1, entry),
        Selected(academic_valyu, 0, entry),
        Selected(academic_valyu, 1, entry),
        Selected(main, 0, entry),
    )


@pytest.mark.parametrize("reverse_selectors", [False, True], ids=["config-order", "reverse-order"])
def test_disjoint_qualified_selectors_keep_config_and_array_order(
    reverse_selectors: bool,
) -> None:
    first = SearchKey("web", "first")
    web_valyu = SearchKey("web", "valyu")
    academic_valyu = SearchKey("academic", "valyu")
    selectors = [
        ("web:valyu", [{"extra_body": {"depth": "deep"}}, {}]),
        ("academic:valyu", [{"extra_body": {"max_num_results": 5}}]),
    ]
    if reverse_selectors:
        selectors.reverse()
    request = parse_search_request({"keywords": ["terms"], "providers": dict(selectors)})

    assert resolve_selection((first, web_valyu, academic_valyu), request) == (
        Selected(web_valyu, 0, SearchEntry(extra_body={"depth": "deep"})),
        Selected(web_valyu, 1, SearchEntry()),
        Selected(academic_valyu, 0, SearchEntry(extra_body={"max_num_results": 5})),
    )


@pytest.mark.parametrize("include_others", [None, False, True])
def test_absent_provider_map_selects_all_enabled_keys(include_others: bool | None) -> None:
    keys = (
        SearchKey("web", "first"),
        SearchKey("academic", "valyu"),
        SearchKey("llm", "main"),
        SearchKey("agent", "main"),
    )
    request = SearchRequest(question="Question", include_others=include_others)

    assert resolve_selection(keys, request) == (
        Selected(keys[0], 0, SearchEntry()),
        Selected(keys[1], 0, SearchEntry()),
        Selected(keys[2], 0, SearchEntry()),
        Selected(keys[3], 0, SearchEntry()),
    )


def test_no_enabled_search_keys_leaves_an_empty_selection() -> None:
    assert resolve_selection((), SearchRequest(question="Question")) == ()


def test_bare_alias_selects_only_enabled_peer() -> None:
    academic_valyu = SearchKey("academic", "valyu")
    entry = SearchEntry()
    assert resolve_selection(
        (SearchKey("web", "first"), academic_valyu),
        SearchRequest(keywords=("terms",), providers={"valyu": (entry,)}, include_others=False),
    ) == (Selected(academic_valyu, 0, entry),)


@pytest.mark.parametrize(
    "selector",
    ["unknown", "Valyu", "Web:valyu", "academic:valyu", "tinyfish", "unpaywall", "web:"],
)
def test_selector_without_enabled_match_is_rejected(selector: str) -> None:
    keys = (SearchKey("web", "valyu"), SearchKey("llm", "main"))
    request = parse_search_request(
        {"question": "Question", "providers": {selector: [{}]}, "include_others": True}
    )

    with pytest.raises(InputFailure) as error:
        resolve_selection(keys, request)

    assert error.value.code is ErrorCode.BAD_REQUEST
    assert error.value.message == "Search selector has no enabled match"


@pytest.mark.parametrize("include_others", [False, True])
@pytest.mark.parametrize("reverse_selectors", [False, True], ids=["bare-first", "qualified-first"])
def test_bare_and_qualified_overlap_is_rejected(
    include_others: bool, reverse_selectors: bool
) -> None:
    keys = (SearchKey("web", "valyu"), SearchKey("academic", "valyu"))
    selectors = [("valyu", [{}]), ("academic:valyu", [{"extra_body": {"depth": "deep"}}])]
    if reverse_selectors:
        selectors.reverse()
    request = parse_search_request(
        {
            "question": "Question",
            "providers": dict(selectors),
            "include_others": include_others,
        }
    )

    with pytest.raises(InputFailure) as error:
        resolve_selection(keys, request)

    assert error.value.code is ErrorCode.BAD_REQUEST
    assert error.value.message == "Search selectors overlap"


@pytest.mark.parametrize(
    "selector",
    ["vendor:lab:main", "agent:vendor:lab:main", "llm:web:main"],
)
def test_selector_preserves_colons_in_alias(selector: str) -> None:
    agent_main = SearchKey("agent", "vendor:lab:main")
    llm_main = SearchKey("llm", "web:main")
    keys = (SearchKey("web", "main"), llm_main, agent_main)
    entry = SearchEntry(model="selected-model")
    request = SearchRequest(question="Question", providers={selector: (entry,)})

    expected = llm_main if selector == "llm:web:main" else agent_main
    assert resolve_selection(keys, request) == (Selected(expected, 0, entry),)


@pytest.fixture
async def idle_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Runtime]:
    """Observe the real pools and prohibit work at all dispatch boundaries."""
    limits = {"max_concurrency": 1, "rate_limits": [{"requests": 5, "period_seconds": 60}]}
    paid = {"api_key_env": "KEY", "api_url": "https://provider.test", **limits}
    raw = {
        "web_providers": {
            "valyu": {"enable_search": True, "credentials": [paid]},
            "epochal": {"enable_search": True, "credentials": [paid]},
            "alphaxiv": {"enable_fetch": True, "credentials": [paid]},
            "linkup": {
                "enable_search": True,
                "credentials": [paid],
                "extra_body": {"search": {"depth": "standard"}},
            },
            "youcom": {
                "enable_search": True,
                "credential_strategy": "fill_first",
                "credentials": [paid, {"api_url": YOU_FREE, **limits}],
            },
        },
        "academic_providers": {
            "valyu": {"enabled": True, "credentials": [paid]},
            "arxiv": {
                "enabled": True,
                "credentials": [{"api_url": "https://paper.test/api?tenant=west", **limits}],
            },
            "alphaxiv": {
                "enabled": True,
                "credentials": [paid],
                "extra_body": {"search": {"difficulty": 5, "published_after": "2020-01-01"}},
            },
        },
        "oa_resolvers": {
            "unpaywall": {"enabled": True, "credentials": [{"contact_email_env": "OA", **limits}]}
        },
        "llm_providers": {
            "main": {
                "protocol": "openai",
                "api_endpoint": "responses",
                "credentials": [paid],
            }
        },
        "fetch_llm": {"providers": [{"provider": "main", "model": "default"}]},
    }
    config = resolve_config(
        raw,
        build_default_registry(),
        {"KEY": "test", "OA": "oa@example.test"},
        academic_registry=build_default_academic_registry(),
        oa_resolver_registry=build_default_oa_resolver_registry(),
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
        assert isinstance(runtime.oa_resolver, CachedOAResolver)
        monkeypatch.setattr(runtime.oa_resolver, "resolve", resolve)
        providers = (
            *runtime.web_search_providers,
            *runtime.academic_search_providers,
            *runtime.llm_clients.values(),
            runtime.oa_resolver._resolver,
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
    request = parse_search_request(
        {
            "keywords": ["terms"],
            "include_others": True,
            "providers": {"llm:main": [{}, {"extra_body": {"model": "PRIVATE"}}]},
        }
    )
    with pytest.raises(InputFailure) as caught:
        _prepare(idle_runtime, request)
    assert caught.value.code is ErrorCode.BAD_REQUEST
    assert caught.value.message == "Invalid provider options"
    assert caught.value.__context__ is caught.value.__cause__ is None


def _prepare(runtime: Runtime, request: SearchRequest) -> tuple[search_plan.SearchCall, ...]:
    return search_plan.prepare_calls(
        request,
        web_providers=runtime.web_search_providers,
        academic_providers=runtime.academic_search_providers,
        llm_invocations=(LLMInvocation("main", "default"),),
        llm_protocols={"main": ("openai", "responses")},
        agent_invocations=(AgentInvocation("local"),),
    )


@pytest.mark.parametrize(
    ("selector", "entry"),
    [
        pytest.param("web:epochal", {"extra_body": {"include_text": False}}, id="epochal-body"),
        pytest.param("epochal", {"extra_body": {"num_results": 21}}, id="epochal-limit"),
        pytest.param("alphaxiv", {"extra_body": {"difficulty": True}}, id="alpha-effort"),
        pytest.param("academic:alphaxiv", {"extra_body": {"_meta": {}}}, id="alpha-control"),
        pytest.param(
            "academic:alphaxiv",
            {"extra_body": {"published_before": "2019-01-01"}},
            id="alpha-merged",
        ),
        pytest.param("web:valyu", {"model": "PRIVATE"}, id="web-model"),
        pytest.param("web:valyu", {"extra_body": {"model": "PRIVATE"}}, id="native-model"),
        pytest.param("academic:arxiv", {"model": "PRIVATE"}, id="academic-model"),
        pytest.param("academic:arxiv", {"extra_body": {"query": "PRIVATE"}}, id="arxiv-skip"),
        pytest.param("academic:arxiv", {"extra_body": {"max_results": True}}, id="arxiv-count"),
        pytest.param("academic:arxiv", {"extra_body": {"sortBy": "PRIVATE"}}, id="arxiv-sort"),
        pytest.param("academic:arxiv", {"extra_body": {"sortOrder": "PRIVATE"}}, id="arxiv-order"),
        pytest.param("agent:local", {"extra_body": {}}, id="last-agent-body"),
        pytest.param("agent:local", {"model": "--PRIVATE"}, id="agent-flag"),
        pytest.param("llm:main", {"extra_body": {"input": "PRIVATE"}}, id="llm-input"),
        pytest.param("llm:main", {"extra_body": {"store": True}}, id="llm-control"),
        pytest.param("valyu", {"extra_body": {"format": "PRIVATE"}}, id="shared-alias"),
        pytest.param("youcom", {"extra_body": {"MCP-Session-Id": "PRIVATE"}}, id="fallback"),
        pytest.param("web:valyu", {"extra_body": {"api_url": "PRIVATE"}}, id="endpoint"),
        pytest.param("web:valyu", {"extra_body": {"x": {"proxy": "PRIVATE"}}}, id="proxy"),
        pytest.param("web:valyu", {"extra_body": {"api_key": "PRIVATE"}}, id="credential"),
        pytest.param("web:valyu", {"extra_body": {"rate_limits": []}}, id="limits"),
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
    with pytest.raises(InputFailure) as caught:
        search_plan.prepare_calls(
            SearchRequest(keywords=("K",)),
            web_providers=idle_runtime.web_search_providers,
            llm_invocations=(LLMInvocation("main", "default", {"input": "PRIVATE"}),),
            llm_protocols={"main": ("openai", "responses")},
        )
    assert caught.value.code is ErrorCode.BAD_REQUEST
    assert caught.value.message == "Invalid provider options"
    assert caught.value.__context__ is None


def test_selection_errors_precede_any_binding(idle_runtime: Runtime) -> None:
    request = parse_search_request(
        {
            "keywords": ["K"],
            "include_others": True,
            "providers": {"valyu": [{"model": "PRIVATE"}], "web:main": [{}]},
        }
    )
    with pytest.raises(InputFailure) as caught:
        _prepare(idle_runtime, request)
    assert caught.value.code is ErrorCode.BAD_REQUEST
    assert caught.value.message == "Search selector has no enabled match"


@pytest.mark.parametrize("selector", [None, "academic:arxiv", "llm:main", "agent:local"])
def test_valid_selection_with_no_usable_input_does_not_expand(
    idle_runtime: Runtime, selector: str | None
) -> None:
    request = SearchRequest(
        keywords=None if selector == "academic:arxiv" else ("K",),
        question="Q" if selector == "academic:arxiv" else None,
        providers={selector: (SearchEntry(),)} if selector else None,
    )
    with pytest.raises(ExecutionFailure) as caught:
        if selector is None:
            search_plan.prepare_calls(request)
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
                "agent:local": [{"model": "PRIVATE"}],
                "llm:main": [{"extra_body": {"meta": [1]}}, {"extra_body": {"meta": [1]}}],
                "academic:arxiv": [{}],
                "web:valyu": [{"extra_body": {"format": "json"}}],
            },
        }
    )
    calls = _prepare(idle_runtime, request)
    web, paper, first, second, agent = calls
    assert isinstance(web, search_plan.WebCall)
    assert web.provider is idle_runtime.web_search_providers[0]
    assert web.binding.query == "a b c"
    assert web.binding.options and web.binding.options.values["format"] == "json"
    assert isinstance(paper, search_plan.AcademicCall)
    assert paper.provider is idle_runtime.academic_search_providers[1]
    assert paper.binding.query == "a b c"
    assert isinstance(first, search_plan.LLMCall) and isinstance(second, search_plan.LLMCall)
    assert (first.ordinal, second.ordinal) == (0, 1)
    assert first.invocation.extra_body == second.invocation.extra_body == {"meta": [1]}
    assert first.invocation.extra_body["meta"] is not second.invocation.extra_body["meta"]
    assert isinstance(agent, search_plan.AgentCall)
    assert agent.invocation.model == "PRIVATE"
    assert first.question == second.question == agent.question == "PRIVATE"
    assert "PRIVATE" not in repr(calls)


@pytest.mark.parametrize("selector", ["alphaxiv", "academic:alphaxiv"])
def test_alphaxiv_selection_ignores_fetch_namespace(idle_runtime: Runtime, selector: str) -> None:
    entries = [{"extra_body": {"difficulty": 3}}, {}]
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
    papers = [
        c for c in calls if isinstance(c, search_plan.AcademicCall) and c.key.alias == "alphaxiv"
    ]
    assert [c.ordinal for c in papers] == [0, 1]
    assert [c.binding.options.values["difficulty"] for c in papers if c.binding.options] == [3, 5]
    assert [c.ordinal for c in calls if c.key.alias == "epochal"] == [0]
    with pytest.raises(ExecutionFailure) as skipped:
        _prepare(
            idle_runtime, parse_search_request({"question": "Q", "providers": {selector: entries}})
        )
    assert skipped.value.code is ErrorCode.NO_SEARCH_PROVIDERS
    invalid_maps: tuple[dict[str, object], ...] = (
        {"web:alphaxiv": [{}]},
        {"alphaxiv": [{}], "academic:alphaxiv": [{}]},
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
                "academic:arxiv": [{}],
                "linkup": [{"extra_body": {"depth": "fast"}}],
                "web:valyu": [{}, {}],
            },
            "include_others": True,
        }
    )
    calls = _prepare(idle_runtime, request)
    assert [(call.key.family, call.key.alias, call.ordinal) for call in calls] == [
        ("web", "valyu", 0),
        ("web", "valyu", 1),
        ("web", "epochal", 0),
        ("web", "youcom", 0),
        ("academic", "valyu", 0),
        ("llm", "main", 0),
        ("agent", "local", 0),
    ]


def test_preflight_checks_complete_compiled_query_and_static_pairs(idle_runtime: Runtime) -> None:
    prefix = (
        "https://paper.test/api?tenant=west&search_query=%28ti%3A%C3%A9+OR+abs%3A%C3%A9%29&pad="
    )
    padding = "x" * (65_536 - len(prefix))

    def request(pad: str) -> SearchRequest:
        return SearchRequest(
            keywords=("é",),
            providers={"academic:arxiv": (SearchEntry(extra_body={"pad": pad}),)},
            include_others=True,
        )

    calls = _prepare(idle_runtime, request(padding))
    assert [call.key for call in calls[-2:]] == [
        SearchKey("academic", "arxiv"),
        SearchKey("academic", "alphaxiv"),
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
            {"question": "Q", "providers": {"web:valyu": [{}, {"extra_body": fields}]}}
        )

    first, second = _prepare(idle_runtime, request(body))
    assert (first.ordinal, second.ordinal) == (0, 1)
    with pytest.raises(InputFailure) as caught:
        _prepare(idle_runtime, request({"another": body}))
    assert caught.value.code is ErrorCode.BAD_REQUEST
    assert caught.value.message == "Invalid search providers"
    assert caught.value.__context__ is None


def test_planner_uses_binding_even_for_an_unfamiliar_name() -> None:
    policy = OperationPolicy(protected=(("paint", "canvas"),))
    web = pooled_web(FakeKeywordSearchProvider("ochre"), policies={"search": policy})
    request = SearchRequest(
        question="Q", providers={"ochre": (SearchEntry(extra_body={"paint": None}),)}
    )
    with pytest.raises(InputFailure) as caught:
        search_plan.prepare_calls(request, web_providers=(web,))
    assert caught.value.code is ErrorCode.BAD_REQUEST

    def broken(fields: dict[str, object]) -> None:
        raise ValueError("policy defect")

    broken_provider = pooled_web(
        FakeKeywordSearchProvider("ochre"), policies={"search": OperationPolicy(validate=broken)}
    )
    with pytest.raises(ValueError, match="policy defect"):
        search_plan.prepare_calls(SearchRequest(question="Q"), web_providers=(broken_provider,))


@pytest.mark.parametrize(
    ("fields", "expected_terms", "expected_question", "expected_keywords"),
    [
        (
            {"keywords": [" RAG ", "open-domain QA", "RAG"], "question": " Which methods? "},
            "RAG open-domain QA RAG",
            "Which methods?",
            ("RAG", "open-domain QA", "RAG"),
        ),
        (
            {"keywords": ["RAG open-domain QA RAG"], "question": " Which methods? "},
            "RAG open-domain QA RAG",
            "Which methods?",
            ("RAG open-domain QA RAG",),
        ),
        (
            {"keywords": [' "東京  大学" ', "AND", "-arXiv"]},
            '"東京  大学" AND -arXiv',
            None,
            ('"東京  大学"', "AND", "-arXiv"),
        ),
        ({"question": " Which methods? "}, None, "Which methods?", None),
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

    provider = PooledWebProvider(CredentialPool("web", "ochre", []), bind_search=bind)
    catalog = search_plan.build_catalog(web_providers=(provider,))
    [call] = search_plan.prepare_plan(parse_search_request(fields), catalog).require_calls()

    assert isinstance(call, search_plan.WebCall)
    assert call.binding.query == (expected_terms or expected_question)
    [inputs] = recorded
    assert (inputs.terms, inputs.question) == (expected_terms, expected_question)
    assert inputs.keywords == expected_keywords


def test_plain_provider_only_accepts_a_plain_query() -> None:
    provider = FakeKeywordSearchProvider("plain")
    [call] = search_plan.prepare_calls(
        SearchRequest(keywords=("K",), question="Q"), web_providers=(provider,)
    )
    assert isinstance(call, search_plan.WebCall)
    assert call.provider is provider and call.binding == BoundSearch("Q", None)
    assert provider.calls == []
    with pytest.raises(InputFailure) as caught:
        search_plan.prepare_calls(
            SearchRequest(question="Q", providers={"plain": (SearchEntry(extra_body={}),)}),
            web_providers=(provider,),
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
    [linkup] = [call for call in calls if call.key == SearchKey("web", "linkup")]
    assert isinstance(linkup, search_plan.WebCall)
    assert linkup.ordinal == 1 and linkup.binding.query == "Q"
    assert linkup.binding.options and linkup.binding.options.values["depth"] == "deep"


async def test_budget_and_compiler_failures_remain_per_invocation(idle_runtime: Runtime) -> None:
    calls = _prepare(
        idle_runtime,
        SearchRequest(
            keywords=('""',),
            question="Q",
            providers={
                "web:valyu": (SearchEntry(),),
                "arxiv": (SearchEntry(extra_body={"max_results": 2}),),
                "llm:main": (SearchEntry(model="x" * 131_073),),
            },
        ),
    )
    sibling, arxiv, llm = calls
    assert isinstance(sibling, search_plan.WebCall)
    assert isinstance(arxiv, search_plan.AcademicCall)
    assert arxiv.binding.query == '""'
    assert isinstance(llm, search_plan.LLMCall)
    with pytest.raises(ExecutionFailure) as caught:
        await idle_runtime.llm_clients["main"].complete_text(
            llm.invocation, prompts.llm_search_messages(llm.question)
        )
    assert caught.value.reason == "input_budget_unfit"


def test_missing_protocol_is_internal_and_does_not_echo_alias() -> None:
    with pytest.raises(RuntimeError, match="^Missing LLM protocol pair$"):
        search_plan.prepare_calls(
            SearchRequest(question="Q"),
            llm_invocations=(LLMInvocation("PRIVATE", "default"),),
            llm_protocols={},
        )
