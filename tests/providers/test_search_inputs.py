import json
import logging
from copy import deepcopy
from unittest.mock import Mock, patch
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest

from agent_search_gateway.contracts.execution import KeywordSearchProvider, NativeAdapters
from agent_search_gateway.contracts.inputs import BoundSearch, SearchInputs
from agent_search_gateway.contracts.instances import ProviderCapabilities
from agent_search_gateway.contracts.options import (
    OperationPolicy,
    OptionError,
    PreparedOptions,
    validate_encoded_query,
)
from agent_search_gateway.contracts.results import KeywordSearchHit
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ErrorCode, ExecutionFailure
from agent_search_gateway.models import SearchEntry
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.defaults import build_default_registry
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.parallel.search import ParallelSearch
from agent_search_gateway.providers.native.pooled import PooledWebProvider
from agent_search_gateway.providers.native.web_common import JsonRequester
from agent_search_gateway.providers.registry import WebProviderRegistration
from tests.support.academic_diagnostics import event_fields
from tests.support.http import RecordingJsonExecutor, provider_response


async def test_registration_binds_effective_settings_once_without_reserving() -> None:
    def choose(
        inputs: SearchInputs, options: PreparedOptions | None, policy: OperationPolicy | None
    ) -> BoundSearch:
        assert options is not None
        mode = options.values["settings"]
        assert isinstance(mode, dict)
        query = inputs.question if mode["question"] else inputs.terms
        assert query is not None
        return BoundSearch(query, options)

    calls: list[tuple[str, int, PreparedOptions]] = []
    snapshots: list[PreparedOptions] = []

    class Member:
        name = "custom"

        def __init__(self, index: int) -> None:
            self.index = index

        async def search(
            self, query: str, *, effective_options: PreparedOptions | None = None
        ) -> list[KeywordSearchHit]:
            assert effective_options is not None
            calls.append((query, self.index, deepcopy(effective_options)))
            snapshots.append(effective_options)
            settings = effective_options.values["settings"]
            assert isinstance(settings, dict)
            settings.clear()
            if self.index == 0:
                raise ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "failed")
            return []

    binder = Mock(wraps=choose)
    policy = OperationPolicy()
    registration = WebProviderRegistration(
        "custom",
        ProviderCapabilities(True, False),
        Member,
        frozenset(),
        operation_policies={"search": policy},
        bind_search=binder,
    )
    pool = CredentialPool[NativeAdapters](
        "web",
        registration.name,
        [CredentialMember(NativeAdapters(web=Member(i))) for i in range(2)],
    )
    provider = PooledWebProvider(
        pool,
        policies=registration.operation_policies,
        extra_body={"search": {"settings": {"limit": 3, "question": False, "size": 7}}},
        bind_search=registration.bind_search,
    )
    inputs = SearchInputs("terms", "question?")
    entry = SearchEntry(extra_body={"settings": {"question": True}})
    expected = PreparedOptions({"settings": {"limit": 3, "question": True, "size": 7}}, True)
    with patch.object(pool, "try_reserve") as reserve:
        binding = provider.prepare_search(inputs, entry)
        reserve.assert_not_called()
    assert calls == []
    assert binding == BoundSearch("question?", expected)
    assert await provider.search(binding.query, effective_options=binding.options) == []
    binder.assert_called_once_with(inputs, expected, policy)
    assert calls == [("question?", 0, expected), ("question?", 1, expected)]
    assert snapshots[0] is not snapshots[1]
    assert binding.options == expected


def _linkup_provider(defaults: dict[str, object]) -> PooledWebProvider:
    registration = build_default_registry().require("linkup")
    return PooledWebProvider(
        CredentialPool[NativeAdapters]("web", "linkup", []),
        policies=registration.operation_policies,
        extra_body={"search": defaults},
        bind_search=registration.bind_search,
    )


def test_linkup_override_cannot_repair_missing_default() -> None:
    with pytest.raises(OptionError):
        _linkup_provider({}).prepare_search(
            SearchInputs("terms", None), SearchEntry(extra_body={"depth": "deep"})
        )


@pytest.mark.parametrize("invalid", ["FAST", "", None, True, [], {}])
def test_linkup_validates_depth_before_skipping_question_only(invalid: object) -> None:
    provider = _linkup_provider({"depth": "fast"})
    with pytest.raises(OptionError):
        provider.prepare_search(
            SearchInputs(None, "question?"), SearchEntry(extra_body={"depth": invalid})
        )


def test_linkup_binds_question_only_per_entry() -> None:
    provider = _linkup_provider({"depth": "standard"})
    inputs = SearchInputs(None, "question?")
    fast = provider.prepare_search(inputs, SearchEntry(extra_body={"depth": "fast"}))
    deep = provider.prepare_search(inputs, SearchEntry(extra_body={"depth": "deep"}))
    assert fast is None
    assert deep == BoundSearch("question?", PreparedOptions({"depth": "deep"}, True))


def test_linkup_flash_and_standard_use_effective_depth() -> None:
    provider = _linkup_provider({"depth": "flash"})
    both = SearchInputs("terms", "question?")
    assert provider.prepare_search(both, SearchEntry()) == BoundSearch(
        "terms", PreparedOptions({"depth": "flash"}, True)
    )
    assert provider.prepare_search(SearchInputs(None, "question?"), SearchEntry()) is None
    override = SearchEntry(extra_body={"depth": "standard"})
    expected = PreparedOptions({"depth": "standard"}, True)
    assert provider.prepare_search(both, override) == BoundSearch("question?", expected)
    assert provider.prepare_search(SearchInputs("terms", None), override) == BoundSearch(
        "terms", expected
    )
    with pytest.raises(OptionError, match="Protected"):
        provider.prepare_search(
            SearchInputs(None, "question?"), SearchEntry(extra_body={"outputType": "searchResults"})
        )


def test_preflight_validates_final_binding_on_all_members() -> None:
    seen: list[tuple[int, str, str, PreparedOptions]] = []

    class Member:
        name = "custom"

        def __init__(self, index: int) -> None:
            self.index = index

        async def search(
            self, query: str, *, effective_options: PreparedOptions | None = None
        ) -> list[KeywordSearchHit]:
            raise AssertionError("preflight must not dispatch")

        def validate_query(self, operation: str, target: str, options: PreparedOptions) -> None:
            seen.append((self.index, operation, target, deepcopy(options)))
            if self.index == 1:
                raise OptionError("invalid target")

    pool = CredentialPool[NativeAdapters](
        "web", "custom", [CredentialMember(NativeAdapters(web=Member(i))) for i in range(2)]
    )
    provider = PooledWebProvider(pool, policies={"search": OperationPolicy(query_paths=((),))})
    with pytest.raises(OptionError, match="invalid target"):
        provider.prepare_search(SearchInputs("terms", "question?"), SearchEntry())
    assert seen == [
        (0, "search", "question?", PreparedOptions({}, False)),
        (1, "search", "question?", PreparedOptions({}, False)),
    ]


def test_native_entries_validate_before_skipping_incompatible_inputs() -> None:
    pool = CredentialPool[NativeAdapters]("web", "custom", [])
    policy = OperationPolicy(protected=(("q",),))
    provider = PooledWebProvider(pool, policies={"search": policy}, bind_search=lambda *_: None)
    question = SearchInputs(None, "question?")
    with pytest.raises(OptionError):
        provider.prepare_search(question, SearchEntry(model="model"))
    with pytest.raises(OptionError):
        provider.prepare_search(question, SearchEntry(extra_body={"q": "other"}))
    assert provider.prepare_search(question, SearchEntry()) is None


def test_bound_context_is_private_and_separate_from_native_values() -> None:
    options = PreparedOptions(
        {"field": "private"},
        False,
        goal="goal?",
        branch_queries=(("branch", "query!"),),
        keywords=("keyword!",),
    )
    assert options.values == {"field": "private"}
    assert repr(options) == "PreparedOptions(private=False)"
    assert repr(BoundSearch("query!", options)) == "BoundSearch()"
    assert repr(SearchInputs("query!", "goal?", keywords=("keyword!",))) == "SearchInputs()"
    assert SearchInputs(None, None).keywords is PreparedOptions({}, False).keywords is None


async def test_parallel_uses_one_expression_and_distinct_objective() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"results": []})

    registration = build_default_registry().require("parallel")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = registration.factory(
            name="parallel",
            api_url="https://parallel.example.test",
            secret=SecretValue("x"),
            http_executor=HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="parallel"),
        )
        assert isinstance(adapter, ParallelSearch)
        provider = PooledWebProvider(
            CredentialPool[NativeAdapters](
                "web", "parallel", [CredentialMember(NativeAdapters(web=adapter))]
            ),
            policies=registration.operation_policies,
            bind_search=registration.bind_search,
        )
        inputs = SearchInputs(" ".join(["graph", "sampling"]), "How do we sample graphs?")
        binding = provider.prepare_search(inputs, SearchEntry())
        assert binding is not None
        assert await provider.search(binding.query, effective_options=binding.options) == []
        assert binding.options is not None and binding.options.private

    [request] = requests
    assert request.method == "POST"
    assert request.url == "https://parallel.example.test/v1/search"
    assert json.loads(request.content) == {
        "search_queries": ["graph sampling"],
        "objective": "How do we sample graphs?",
    }


@pytest.mark.parametrize("provider", ["tinyfish", "deepseek"])
async def test_derived_question_keeps_previews_and_errors_private(
    provider: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    registration = build_default_registry().require(provider)
    policy = registration.operation_policies["search"]
    marker = "private-option-value"
    options = PreparedOptions({}, False)
    bound = registration.bind_search(SearchInputs("term", marker), options, policy)
    assert bound is not None and bound.options is not None
    assert bound.options.goal == marker
    assert bound.options.private and not bound.options.values
    response = httpx.Response(200, json={"results": marker, "error": {"code": marker}})
    settings = (
        {"search_api_url": "https://search.test", "fetch_api_url": "https://fetch.test"}
        if provider == "tinyfish"
        else {"api_url": "https://deepseek.test"}
    )
    async with provider_response(provider, response) as executor:
        adapter = registration.factory(
            name=provider, secret=SecretValue("x"), http_executor=executor, **settings
        )
        assert isinstance(adapter, KeywordSearchProvider)
        with pytest.raises(ExecutionFailure) as caught:
            await adapter.search(bound.query, effective_options=bound.options)
    if provider == "tinyfish":
        assert response.request.url.query == b"query=term&purpose=private-option-value"
    else:
        assert json.loads(response.request.content) == {"query": "term", "ori_question": marker}
    [preview] = event_fields(caplog.records, "upstream_body_preview")
    assert preview["request_body_preview"] is preview["response_body_preview"] is None
    error = caught.value
    assert marker not in repr((error.args, vars(error), error.__cause__, error.__context__))
    assert marker not in repr([vars(record) for record in caplog.records])


def test_derived_overflow_cannot_hide_another_members_option_error() -> None:
    registration = build_default_registry().require("tinyfish")
    seen: list[tuple[int, str | None]] = []

    class Member:
        name = "test"

        def __init__(self, index: int) -> None:
            self.index = index

        def validate_query(self, operation: str, target: str, options: PreparedOptions) -> None:
            seen.append((self.index, options.goal))
            if options.goal is not None:
                if self.index == 0:
                    validate_encoded_query("x" * 65_537)
                raise OptionError("other error")

        async def search(
            self, query: str, *, effective_options: PreparedOptions | None = None
        ) -> list[KeywordSearchHit]:
            raise AssertionError("preflight must not dispatch")

    provider = PooledWebProvider(
        CredentialPool[NativeAdapters](
            "web", "test", [CredentialMember(NativeAdapters(web=Member(i))) for i in range(2)]
        ),
        policies=registration.operation_policies,
        bind_search=registration.bind_search,
    )
    with pytest.raises(OptionError, match="other error"):
        provider.prepare_search(SearchInputs("terms", "goal"), SearchEntry())
    assert seen == [(0, None), (1, None), (0, "goal"), (1, "goal")]


async def test_tinyfish_omits_only_the_derived_purpose_that_overflows_one_member() -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(503 if request.url.host == "a.test" else 200, json={"results": []})

    prefix = "https://b.test/search?tenant="
    primary = "&query=graph&region=west"
    purpose = "&purpose=%E9%9B%AA+%2B%25%26"
    second = prefix + "x" * (65_537 - len(prefix + primary + purpose))
    endpoints = ["https://a.test/search?tenant=a", second]
    registration = build_default_registry().require("tinyfish")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        members: list[CredentialMember[NativeAdapters]] = []
        for url in endpoints:
            adapter = registration.factory(
                name="tinyfish",
                search_api_url=url,
                fetch_api_url="https://fetch.test",
                secret=SecretValue("x"),
                http_executor=HttpExecutor(
                    client, RetryPolicy(2, 0, 0, 5), provider_name="tinyfish"
                ),
            )
            assert isinstance(adapter, KeywordSearchProvider)
            members.append(CredentialMember(NativeAdapters(web=adapter)))
        provider = PooledWebProvider(
            CredentialPool("web", "tinyfish", members),
            policies=registration.operation_policies,
            bind_search=registration.bind_search,
        )
        inputs = SearchInputs("graph", "雪 +%&")
        # The augmented URL fits exactly if the primary is one byte shorter.
        exact = provider.prepare_search(inputs, SearchEntry(extra_body={"region": "wes"}))
        assert exact == BoundSearch("graph", PreparedOptions({"region": "wes"}, True, "雪 +%&"))
        base = "west" + "x" * (len(purpose) - 1)
        full = provider.prepare_search(inputs, SearchEntry(extra_body={"region": base}))
        assert full == BoundSearch("graph", PreparedOptions({"region": base}, True))
        with pytest.raises(OptionError, match="Encoded query"):
            provider.prepare_search(inputs, SearchEntry(extra_body={"region": base + "x"}))
        entry = SearchEntry(extra_body={"region": "west"})
        binding = provider.prepare_search(inputs, entry)
        assert binding == BoundSearch("graph", PreparedOptions({"region": "west"}, True))
        assert requests == []
        for prepared, suffix in (
            (binding, primary),
            (exact, f"&query=graph{purpose}&region=wes"),
            (full, f"&query=graph&region={base}"),
        ):
            requests.clear()
            assert await provider.search(prepared.query, effective_options=prepared.options) == []
            assert [str(req.url) for req in requests] == [
                endpoints[0] + suffix,
                endpoints[0] + suffix,
                second + suffix,
            ]
        with pytest.raises(OptionError, match="Encoded query"):
            provider.prepare_search(
                inputs, SearchEntry(extra_body={"region": "west", "purpose": "雪 +%&"})
            )


def _branch_provider(
    name: str, http: JsonRequester
) -> tuple[PooledWebProvider, CredentialPool[NativeAdapters]]:
    registration = build_default_registry().require(name)
    adapter = registration.factory(
        name=name, secret=SecretValue("x"), http_executor=http, api_url="https://search.test"
    )
    assert isinstance(adapter, KeywordSearchProvider)
    pool = CredentialPool[NativeAdapters](
        "web", name, [CredentialMember(NativeAdapters(web=adapter))]
    )
    provider = PooledWebProvider(
        pool, policies=registration.operation_policies, bind_search=registration.bind_search
    )
    return provider, pool


async def test_zhihu_preflights_the_two_queries_it_actually_sends() -> None:
    attempts: dict[str, list[httpx.Request]] = {"zhihu_search": [], "global_search": []}

    def respond(request: httpx.Request) -> httpx.Response:
        branch = request.url.path.rsplit("/", 1)[-1]
        attempts[branch].append(request)
        if branch == "zhihu_search" and len(attempts[branch]) == 1:
            return httpx.Response(503)
        item = {"Url": f"https://example.test/{branch}", "Title": branch}
        return httpx.Response(200, json={"Code": 0, "Data": {"Items": [item]}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        http = HttpExecutor(client, RetryPolicy(2, 0, 0, 5), provider_name="zhihu")
        provider, _ = _branch_provider("zhihu", http)
        inputs = SearchInputs("图 + models", "How & why?")
        entry = SearchEntry(
            extra_body={"zhihu_search": {"limit": 3}, "global_search": {"region": "east"}}
        )
        module = "agent_search_gateway.providers.native.zhihu.common"
        with patch(f"{module}.validate_encoded_query", wraps=validate_encoded_query) as check:
            binding = provider.prepare_search(inputs, entry)
        assert binding is not None
        assert not any(attempts.values())
        with patch(f"{module}.time") as clock:
            clock.time.side_effect = [101, 102, 103]
            hits = await provider.search(binding.query, effective_options=binding.options)

    first, retry = attempts["zhihu_search"]
    [other] = attempts["global_search"]
    assert [call.args[0] for call in check.call_args_list] == [str(first.url), str(other.url)]
    for request in (first, retry):
        assert request.url.params.multi_items() == [("Query", "图 + models"), ("limit", "3")]
    assert other.url.params.multi_items() == [("Query", "How & why?"), ("region", "east")]
    timestamps = {r.headers["X-Request-Timestamp"] for r in (first, retry, other)}
    assert timestamps == {"101", "102", "103"}
    assert [hit.title for hit in hits] == ["zhihu_search", "global_search"]


@pytest.mark.parametrize(
    ("branch", "inputs"),
    [
        ("zhihu_search", SearchInputs("雪", "q")),
        ("global_search", SearchInputs("k", "雪")),
    ],
    ids=["site", "global"],
)
def test_zhihu_preflights_each_encoded_branch(branch: str, inputs: SearchInputs) -> None:
    http = RecordingJsonExecutor([])
    provider, pool = _branch_provider("zhihu", http)
    prefix = f"https://search.test/api/v1/content/{branch}?Query=%E9%9B%AA&pad="
    padding = "x" * (65_536 - len(prefix))
    with patch.object(pool, "try_reserve") as reserve:
        exact = SearchEntry(extra_body={branch: {"pad": padding}})
        assert provider.prepare_search(inputs, exact) is not None
        oversized = SearchEntry(extra_body={branch: {"pad": padding + "x"}})
        with pytest.raises(OptionError, match="Encoded query"):
            provider.prepare_search(inputs, oversized)
        reserve.assert_not_called()
    assert http.requests == []


@pytest.mark.parametrize(
    ("inputs", "site", "other"),
    [
        (SearchInputs("graph", None), "graph", "graph"),
        (SearchInputs(None, "Why graphs?"), "Why graphs?", "Why graphs?"),
        (SearchInputs("graph", "Why graphs?"), "graph", "Why graphs?"),
    ],
    ids=["terms", "question", "both"],
)
async def test_zhihu_branch_inputs_stay_out_of_native_options(
    inputs: SearchInputs, site: str, other: str
) -> None:
    http = RecordingJsonExecutor([{"Code": 0, "Data": {"Items": []}}] * 2)
    provider, _ = _branch_provider("zhihu", http)
    bound = provider.prepare_search(inputs, SearchEntry())
    assert bound is not None and bound.options is not None
    assert bound.options.values == {"zhihu_search": {}, "global_search": {}}
    assert bound.options.branch_queries == (("zhihu_search", site), ("global_search", other))
    assert await provider.search(bound.query, effective_options=bound.options) == []
    assert len(http.requests) == 2
    by_path = {urlsplit(request.url).path: request for request in http.requests}
    local = by_path["/api/v1/content/zhihu_search"]
    wide = by_path["/api/v1/content/global_search"]
    assert parse_qsl(urlsplit(local.url).query) == [("Query", site)]
    assert parse_qsl(urlsplit(wide.url).query) == [("Query", other)]
    if site != other:
        assert local.private_options and wide.private_options


@pytest.mark.parametrize(
    ("inputs", "expected"),
    [
        (SearchInputs("graph", None), "graph"),
        (SearchInputs(None, "Why graphs?"), "Why graphs?"),
        (SearchInputs("graph", "Why graphs?"), "Why graphs?"),
    ],
    ids=["terms", "question", "both"],
)
async def test_baidu_binds_one_query_for_web_and_agentic(
    inputs: SearchInputs, expected: str
) -> None:
    http = RecordingJsonExecutor([{"references": []}, {"web_page_result": {"web_pages": []}}])
    provider, _ = _branch_provider("baiduqianfan", http)
    entry = SearchEntry(
        extra_body={"web_search": {"edition": "lite"}, "agentic_search": {"count": 2}}
    )
    bound = provider.prepare_search(inputs, entry)
    assert bound is not None
    assert await provider.search(bound.query, effective_options=bound.options) == []
    assert len(http.requests) == 2
    by_path = {urlsplit(request.url).path: request for request in http.requests}
    web = by_path["/v2/ai_search/web_search"]
    agentic = by_path["/v2/ai_search/agentic_search"]
    assert isinstance(web.json_body, dict)
    assert web.json_body["messages"] == [{"role": "user", "content": expected}]
    assert web.json_body["edition"] == "lite"
    assert "count" not in web.json_body and "query" not in web.json_body
    assert agentic.json_body == {"query": expected, "count": 2}
