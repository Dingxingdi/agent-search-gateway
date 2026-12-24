from dataclasses import replace
from unittest.mock import patch

import httpx
import pytest

from agent_search_gateway.contracts.execution import KeywordSearchProvider, NativeAdapters
from agent_search_gateway.contracts.inputs import SearchInputs
from agent_search_gateway.contracts.options import OptionError
from agent_search_gateway.contracts.results import KeywordSearchHit, PaperSearchHit
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ExecutionFailure
from agent_search_gateway.models import SearchEntry
from agent_search_gateway.providers.academic.defaults import build_default_academic_registry
from agent_search_gateway.providers.defaults import build_default_registry
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.pooled import PooledAcademicProvider, PooledWebProvider
from tests.support.alphaxiv import AlphaXivRecorder
from tests.support.http import recording_response_transport
from tests.support.provider_option_cases import CASES, OperationCase
from tests.support.search_input_cases import (
    ACADEMIC_CASES,
    FIXTURES,
    TERMS,
    WEB_CASES,
    YOU_FREE,
    YOU_HITS,
    Expected,
    Fields,
    InputCase,
    K,
    Q,
    academic_adapter,
    assert_request,
    assert_youcom_rpc,
    web_adapter,
    youcom_reply,
)

_MODES = {
    "terms": SearchInputs(K, None, keywords=TERMS),
    "question": SearchInputs(None, Q),
    "both": SearchInputs(K, Q, keywords=TERMS),
}


async def _check_web(
    name: str,
    inputs: SearchInputs,
    expected: Expected,
    override: Fields | None = None,
    *,
    case: OperationCase | None = None,
) -> None:
    registration = build_default_registry().require(name)
    case = case or CASES["web", name, "search"]
    branches = (case,) if case.second_branch is None else (case, case.second_branch)
    responses = {branch.path: branch.response_bytes(FIXTURES / name) for branch in branches}
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=responses[request.url.path])

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name=name)
        adapter = web_adapter(registration, executor, case)
        assert isinstance(adapter, KeywordSearchProvider)
        pool = CredentialPool[NativeAdapters](
            "web", name, [CredentialMember(NativeAdapters(web=adapter))]
        )
        provider = PooledWebProvider(
            pool,
            policies=registration.operation_policies,
            extra_body={"search": case.required_defaults},
            bind_search=registration.bind_search,
        )
        with patch.object(pool, "try_reserve", wraps=pool.try_reserve) as reserve:
            bound = provider.prepare_search(inputs, SearchEntry(extra_body=override))
            reserve.assert_not_called()
            if expected is None:
                assert bound is None
                assert not requests
                return
            assert bound is not None
            hits = await provider.search(bound.query, effective_options=bound.options)
            reserve.assert_awaited_once()

    fields = expected if isinstance(expected, tuple) else (expected,)
    by_path = {request.url.path: request for request in requests}
    assert len(by_path) == len(requests) == len(branches)
    expected_hits: list[KeywordSearchHit] = []
    for branch, changes in zip(branches, fields, strict=True):
        assert_request(by_path[branch.path], branch, {**branch.baseline, **changes})
        assert isinstance(branch.result, list)
        for hit in branch.result:
            assert isinstance(hit, KeywordSearchHit)
            expected_hits.append(hit)
    assert hits == expected_hits


async def test_web_valyu_prefers_terms_with_both_inputs() -> None:
    await _check_web(
        "valyu",
        SearchInputs(K, Q),
        {"query": K, "search_type": "web", "max_num_results": 6},
        {"max_num_results": 6},
    )


@pytest.mark.parametrize("row", WEB_CASES, ids=lambda row: row.name)
@pytest.mark.parametrize("mode", _MODES)
async def test_web_search_inputs(row: InputCase, mode: str) -> None:
    await _check_web(row.name, _MODES[mode], row.expected(mode), row.override)


@pytest.mark.parametrize(
    ("depth", "expected"),
    [
        ("flash", {"terms": K, "question": None, "both": K}),
        ("fast", {"terms": K, "question": None, "both": K}),
        ("deep", {"terms": K, "question": Q, "both": Q}),
    ],
)
@pytest.mark.parametrize("mode", _MODES)
async def test_linkup_depth_override(
    mode: str, depth: str, expected: dict[str, str | None]
) -> None:
    text = expected[mode]
    fields: Fields | None = None
    if text is not None:
        fields = {"q": text, "depth": depth, "outputType": "searchResults"}
    await _check_web("linkup", _MODES[mode], fields, {"depth": depth})


@pytest.mark.parametrize(
    ("name", "override", "expected"),
    [
        ("exa", {"objective": "caller"}, {"query": Q, "objective": "caller"}),
        ("keenable", {"objective": "caller"}, {"query": Q, "objective": "caller"}),
        ("doubao", {"Count": 2}, {"Query": Q, "Count": 2}),
        (
            "open_websearch",
            {"engines": ["bing", "duckduckgo"]},
            {"query": Q, "engines": ["bing", "duckduckgo"]},
        ),
    ],
)
async def test_explicit_native_fields(name: str, override: Fields, expected: Fields) -> None:
    await _check_web(name, SearchInputs(K, Q), expected, override)


async def test_decodo_accepts_organic_array() -> None:
    case = CASES["web", "decodo", "search"]
    assert isinstance(case.fixture, bytes)
    organic = case.fixture.replace(b'"search_results"', b'"organic"')
    assert organic != case.fixture
    await _check_web(
        "decodo", SearchInputs(K, Q), {"query": Q}, case=replace(case, fixture=organic)
    )


async def test_deepseek_preserves_returned_content() -> None:
    case = replace(
        CASES["web", "deepseek", "search"],
        fixture=b'{"results":[{"url":"https://example.org/a","summary":"Intro","content":"Body"}]}',
        result=[KeywordSearchHit("https://example.org/a", snippet="Intro", raw_content="Body")],
    )
    await _check_web("deepseek", SearchInputs(K, Q), {"query": K, "ori_question": Q}, case=case)


@pytest.mark.parametrize("mode,query", [("terms", K), ("question", Q), ("both", Q)])
@pytest.mark.parametrize("wire", ["json", "sse", "wrong_id"])
async def test_youcom_preserves_input_on_keyless_fallback(mode: str, query: str, wire: str) -> None:
    registration = build_default_registry().require("youcom")
    case = CASES["web", "youcom", "search"]
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == case.path:
            return httpx.Response(200, json={"error": {"message": "paid member failed"}})
        reply = youcom_reply(request, "search", wire)
        if wire == "wrong_id":
            return httpx.Response(200, json={**reply.json(), "id": "wrong-id"})
        return reply

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="youcom")
        rest = web_adapter(registration, executor, case)
        free = registration.factory(name="youcom", api_url=YOU_FREE, http_executor=executor)
        assert isinstance(rest, KeywordSearchProvider) and isinstance(free, KeywordSearchProvider)
        pool = CredentialPool[NativeAdapters](
            "web",
            "youcom",
            [
                CredentialMember(NativeAdapters(web=rest)),
                CredentialMember(NativeAdapters(web=free)),
            ],
            strategy="fill_first",
        )
        provider = PooledWebProvider(
            pool,
            policies=registration.operation_policies,
            transport_kinds=("rest", "free_mcp"),
            bind_search=registration.bind_search,
        )
        with pytest.raises(OptionError):
            provider.prepare_search(_MODES[mode], SearchEntry(extra_body={"Mcp-Name": "other"}))
        assert not requests
        bound = provider.prepare_search(_MODES[mode], SearchEntry())
        assert bound is not None
        if wire == "wrong_id":
            with pytest.raises(ExecutionFailure):
                await provider.search(bound.query, effective_options=bound.options)
        else:
            assert await provider.search(bound.query, effective_options=bound.options) == YOU_HITS

    paid, keyless = requests
    expected: dict[str, object] = {"query": query}
    assert_request(paid, case, expected)
    assert_youcom_rpc(keyless, "you-search", expected)


async def _check_academic(
    name: str,
    inputs: SearchInputs,
    expected: Expected,
    override: Fields | None = None,
) -> None:
    registration = build_default_academic_registry().require(name)
    case = CASES["academic", name, "search"]
    recorder = AlphaXivRecorder()
    if name == "alphaxiv":
        transport = httpx.MockTransport(recorder)
        requests: list[httpx.Request] = []
    else:
        directory = FIXTURES if name == "valyu" else FIXTURES / "academic"
        transport, requests = recording_response_transport(
            200, case.response_bytes(directory / name)
        )
    async with httpx.AsyncClient(transport=transport) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name=name)
        if name == "valyu":
            academic_key = "ACADEMIC_AUTH"
            adapter = academic_adapter(registration, executor, case, api_key=academic_key)
            case = replace(case, headers={"X-API-Key": academic_key})
        else:
            adapter = academic_adapter(registration, executor, case)
        pool = CredentialPool(
            "academic", name, [CredentialMember(NativeAdapters(academic=adapter))]
        )
        provider = PooledAcademicProvider(
            pool,
            policies=registration.operation_policies,
            extra_body={"search": case.required_defaults},
            bind_search=registration.bind_search,
        )
        with patch.object(pool, "try_reserve", wraps=pool.try_reserve) as reserve:
            bound = provider.prepare_search(inputs, SearchEntry(extra_body=override))
            reserve.assert_not_called()
            if expected is None:
                assert bound is None
                assert not requests
                return
            assert bound is not None
            hits = await provider.search(bound.query, effective_options=bound.options)
            reserve.assert_awaited_once()

    if name == "alphaxiv":
        tools = {"lookup_paper": expected}
        if isinstance(expected, tuple):
            tools = {"lookup_paper": expected[0], "discover_papers": expected[1]}
        assert len(recorder.calls) == len(tools)
        assert {call.name: call.arguments for call in recorder.calls} == tools
        assert len({call.id for call in recorder.calls}) == len(tools)
        assert isinstance(case.result, list)
        assert hits == case.result[-len(tools) :]
        return
    (request,) = requests
    assert isinstance(expected, dict)
    assert_request(request, case, {**case.baseline, **expected})
    assert isinstance(case.result, list)
    assert all(isinstance(hit, PaperSearchHit) for hit in case.result)
    assert hits == case.result


async def test_openalex_uses_literal_terms_on_the_existing_search_parameter() -> None:
    await _check_academic("openalex", SearchInputs(K, Q), {"search": K})


@pytest.mark.parametrize("row", ACADEMIC_CASES, ids=lambda row: row.name)
@pytest.mark.parametrize("mode", _MODES)
async def test_academic_search_inputs(row: InputCase, mode: str) -> None:
    await _check_academic(row.name, _MODES[mode], row.expected(mode), row.override)


def test_search_inputs_cover_registered_operations_once() -> None:
    web = build_default_registry()
    registered_web = web.for_stage("search")
    registered_academic = build_default_academic_registry().list_in_registration_order()
    assert (len(registered_web), len(registered_academic)) == (30, 8)
    registered = [("web", item.name) for item in registered_web]
    registered.extend(("academic", item.name) for item in registered_academic)
    rows = [(row.family, row.name) for row in (*WEB_CASES, *ACADEMIC_CASES)]
    operations = [(family, name) for family, name, op in CASES if op == "search"]
    assert len(rows) == len(set(rows))
    assert len(registered) == len(set(registered))
    assert set(rows) == set(registered) == set(operations)
    assert len(rows) * len(_MODES) == 114
    fetch = {(family, name) for family, name, op in CASES if op == "fetch"}
    assert fetch == {("web", item.name) for item in web.for_stage("fetch")}
    assert len(fetch) == 26
