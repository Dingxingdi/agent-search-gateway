import json
from dataclasses import replace

import httpx
import pytest

from agent_search_gateway.contracts.execution import (
    AcademicSearchProvider,
    KeywordSearchProvider,
    NativeAdapters,
)
from agent_search_gateway.contracts.inputs import SearchInputs
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.options import (
    EncodedQueryTooLarge,
    OptionError,
    prepare_options,
)
from agent_search_gateway.contracts.results import KeywordSearchHit, PaperSearchHit
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ExecutionFailure
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.pooled import PooledWebProvider
from agent_search_gateway.providers.native.registry import builtin_definitions
from tests.support.alphaxiv import AlphaXivRecorder
from tests.support.endpoint_cases import BINDING_KEYS, CaseKey
from tests.support.http import recording_response_transport
from tests.support.provider_option_cases import CASES, OperationCase
from tests.support.search_input_cases import (
    ACADEMIC_CASES,
    FIXTURES,
    TERMS,
    WEB_CASES,
    YOU_FREE,
    YOU_HITS,
    Fields,
    InputCase,
    K,
    Q,
    assert_request,
    assert_youcom_rpc,
    native_adapter,
    unique_fields,
    youcom_reply,
)

_MODES = {
    "terms": SearchInputs(K, None, keywords=TERMS),
    "question": SearchInputs(None, Q),
    "both": SearchInputs(K, Q, keywords=TERMS),
}


_ROWS = (*WEB_CASES, *ACADEMIC_CASES)


def test_three_inputs_cover_each_native_search_binding_once() -> None:
    expected = {key for key in BINDING_KEYS if key[2] in {"web", "academic"}}
    rows = [row.key for row in _ROWS]
    assert len(rows) == len(set(rows))
    assert set(rows) == expected == {key for key in CASES if key[2] in {"web", "academic"}}
    assert set(_MODES) == {"terms", "question", "both"}
    assert len(rows) * len(_MODES) == 123
    assert {
        (row.key, mode) for row in _ROWS for mode in _MODES if row.expectation(mode) == (None, None)
    } == {
        (("parallel", "search", "web"), "question"),
        (("arxiv", "query", "academic"), "question"),
        (("alphaxiv", "lookup_paper", "academic"), "question"),
        (("alphaxiv", "discover_papers", "academic"), "terms"),
        (("alphaxiv", "discover_papers", "academic"), "question"),
    }


@pytest.mark.parametrize("key", BINDING_KEYS, ids=lambda key: "-".join(key))
def test_explicit_native_defaults_reject_protected_inputs(key: CaseKey) -> None:
    from agent_search_gateway.errors import ConfigFailure
    from tests.support.instance_config import native

    name, endpoint, interface = key
    case = CASES[key]
    with pytest.raises(ConfigFailure, match=rf"providers\.{name}\.instances\[0\]\.extra_body"):
        native(
            name,
            endpoint,
            name="invalid",
            interface=interface,
            extra_body=case.required_defaults | case.protected,
        )


@pytest.mark.parametrize(
    ("provider", "endpoint", "interface"),
    [
        ("valyu", "search", "fetch"),
        ("brightdata", "request", "academic"),
        ("zenrows", "scrape", "academic"),
    ],
)
def test_shared_native_endpoint_rejects_unsupported_interface(
    provider: str, endpoint: str, interface: str
) -> None:
    from agent_search_gateway.errors import ConfigFailure
    from tests.support.instance_config import native

    with pytest.raises(ConfigFailure, match=rf"providers\.{provider}\.instances\[0\]\.interface"):
        native(provider, endpoint, name="invalid", interface=interface)


async def _check_search(
    key: CaseKey,
    inputs: SearchInputs,
    query: str | None,
    expected: Fields | None,
    override: Fields | None = None,
    *,
    case: OperationCase | None = None,
) -> None:
    name, endpoint, interface = key
    binding = builtin_definitions()[name].endpoints[endpoint].bindings[interface]
    assert binding.bind_search is not None and binding.policy is not None
    hit_type = KeywordSearchHit if interface == "web" else PaperSearchHit
    assert binding.result_type is hit_type
    case = case or CASES[key]
    directory = (
        FIXTURES / "academic"
        if interface == "academic" and name not in {"valyu", "alphaxiv"}
        else FIXTURES
    )
    fixture = case.response_bytes(directory / name)
    rpc = (
        AlphaXivRecorder({endpoint: json.loads(fixture)["success"]}) if name == "alphaxiv" else None
    )
    requests: list[httpx.Request] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if rpc is not None:
            return await rpc(request)
        return httpx.Response(200, content=fixture)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name=name)
        if key == ("valyu", "search", "academic"):
            case = replace(case, headers={"X-API-Key": "ACADEMIC_AUTH"})
            adapter = native_adapter(key, binding, executor, case, api_key="ACADEMIC_AUTH")
        else:
            adapter = native_adapter(key, binding, executor, case)
        assert isinstance(adapter, KeywordSearchProvider | AcademicSearchProvider)
        options = prepare_options(binding.policy, case.required_defaults, override or {})
        bound = binding.bind_search(inputs, options, binding.policy)
        assert not requests
        if expected is None:
            assert query is None and bound is None
            return
        assert bound is not None and bound.query == query
        hits = await adapter.search(bound.query, effective_options=bound.options)

    [request] = requests
    fields = case.baseline | expected
    if rpc is None:
        assert_request(request, case, fields)
    else:
        [call] = rpc.calls
        assert request.method == case.method and str(request.url) == case.api_url
        for header, value in case.headers.items():
            assert request.headers.get_list(header) == [value]
        assert call.id and call.name == endpoint
        body = json.loads(request.content, object_pairs_hook=unique_fields)
        assert body["jsonrpc"] == "2.0" and body["method"] == "tools/call"
        assert json.dumps(call.arguments, sort_keys=True) == json.dumps(fields, sort_keys=True)
    assert hits and all(isinstance(hit, hit_type) for hit in hits)
    assert hits == case.result


@pytest.mark.parametrize("row", _ROWS, ids=lambda row: "-".join(row.key))
@pytest.mark.parametrize("mode", _MODES)
async def test_native_search_inputs(row: InputCase, mode: str) -> None:
    query, fields = row.expectation(mode)
    await _check_search(row.key, _MODES[mode], query, fields, row.override)


async def test_web_valyu_prefers_terms_with_both_inputs() -> None:
    await _check_search(
        ("valyu", "search", "web"),
        SearchInputs(K, Q),
        K,
        {"query": K, "search_type": "web", "max_num_results": 6},
        {"max_num_results": 6},
    )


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
    await _check_search(("linkup", "search", "web"), _MODES[mode], text, fields, {"depth": depth})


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
    await _check_search(
        (name, "web_search" if name == "doubao" else "search", "web"),
        SearchInputs(K, Q),
        Q,
        expected,
        override,
    )


async def test_decodo_accepts_organic_array() -> None:
    case = CASES["decodo", "search", "web"]
    assert isinstance(case.fixture, bytes)
    organic = case.fixture.replace(b'"search_results"', b'"organic"')
    assert organic != case.fixture
    await _check_search(
        ("decodo", "search", "web"),
        SearchInputs(K, Q),
        Q,
        {"query": Q},
        case=replace(case, fixture=organic),
    )


async def test_deepseek_preserves_returned_content() -> None:
    case = replace(
        CASES["deepseek", "search", "web"],
        fixture=b'{"results":[{"url":"https://example.org/a","summary":"Intro","content":"Body"}]}',
        result=[KeywordSearchHit("https://example.org/a", snippet="Intro", raw_content="Body")],
    )
    await _check_search(
        ("deepseek", "search", "web"),
        SearchInputs(K, Q),
        K,
        {"query": K, "ori_question": Q},
        case=case,
    )


@pytest.mark.parametrize("mode,query", [("terms", K), ("question", Q), ("both", Q)])
@pytest.mark.parametrize("wire", ["json", "sse", "wrong_id"])
async def test_youcom_preserves_input_on_keyless_fallback(mode: str, query: str, wire: str) -> None:
    key: CaseKey = ("youcom", "search", "web")
    binding = builtin_definitions()["youcom"].endpoints["search"].bindings["web"]
    assert binding.policy is not None
    case = CASES["youcom", "search", "web"]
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
        rest = native_adapter(key, binding, executor, case)
        free = binding.factory(name="youcom", api_url=YOU_FREE, http_executor=executor)
        assert isinstance(rest, KeywordSearchProvider) and isinstance(free, KeywordSearchProvider)
        pool = CredentialPool[NativeAdapters](
            "web",
            "youcom",
            [
                CredentialMember(NativeAdapters({("search", "web"): rest})),
                CredentialMember(NativeAdapters({("search", "web"): free})),
            ],
            strategy="fill_first",
        )
        provider = PooledWebProvider(
            pool,
            key=InstanceKey("youcom", "search"),
            adapter_key=("search", "web"),
            policies={"search": binding.policy},
            transport_kinds=("rest", "free_mcp"),
            bind_search=binding.bind_search,
        )
        with pytest.raises(OptionError):
            provider.prepare_search_options({"Mcp-Name": "other"})
        assert not requests
        bound = provider.bind_prepared_search(_MODES[mode], provider.prepare_search_options(None))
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


async def test_openalex_uses_literal_terms_on_the_existing_search_parameter() -> None:
    await _check_search(("openalex", "works", "academic"), SearchInputs(K, Q), K, {"search": K})


@pytest.mark.parametrize(
    ("name", "fields"),
    [("parallel", {"search_queries": [K]}), ("tinyfish", {"query": K}), ("deepseek", {"query": K})],
)
async def test_same_text_omits_redundant_context(name: str, fields: Fields) -> None:
    await _check_search((name, "search", "web"), SearchInputs(K, K, keywords=TERMS), K, fields)


@pytest.mark.parametrize("endpoint", ["zhihu_search", "global_search"])
async def test_zhihu_encoded_limit_includes_address_and_query(endpoint: str) -> None:
    key: CaseKey = ("zhihu", endpoint, "web")
    binding = builtin_definitions()["zhihu"].endpoints[endpoint].bindings["web"]
    assert binding.policy is not None and binding.bind_search is not None
    case = CASES[key]
    transport, requests = recording_response_transport(200, case.response_bytes(FIXTURES / "zhihu"))
    prefix = "https://api.example.test" + case.path + "?Query=%E9%9B%AA"
    exact = "雪" + "x" * (65_536 - len(prefix))
    async with httpx.AsyncClient(transport=transport) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="zhihu")
        adapter = native_adapter(key, binding, executor, case)
        assert isinstance(adapter, KeywordSearchProvider) and hasattr(adapter, "validate_query")
        options = prepare_options(binding.policy, {}, {})
        with pytest.raises(EncodedQueryTooLarge):
            adapter.validate_query("search", exact + "x", options)
        assert not requests
        bound = binding.bind_search(SearchInputs(exact, None), options, binding.policy)
        assert bound is not None and bound.query == exact
        adapter.validate_query("search", bound.query, bound.options)
        assert await adapter.search(bound.query, effective_options=bound.options) == case.result
    [request] = requests
    assert len(str(request.url)) == 65_536
    assert_request(request, case, {"Query": exact})
