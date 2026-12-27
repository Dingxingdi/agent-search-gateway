import json
import tomllib
from collections.abc import Sequence
from contextlib import aclosing
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.config.resolve import resolve_config as resolve_instances
from agent_search_gateway.contracts import requests
from agent_search_gateway.contracts.execution import (
    KeywordSearchProvider,
    NativeAdapters,
)
from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest, parse_search_request
from agent_search_gateway.contracts.results import KeywordSearchHit
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.llm.stages import LLMStages
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.native.baiduqianfan.agentic_search import AgenticSearch
from agent_search_gateway.providers.native.baiduqianfan.web_search import WebSearch
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime import build_bindings
from agent_search_gateway.search import plan
from agent_search_gateway.search.execution import SearchExecutor
from agent_search_gateway.storage.result_writer import ResultWriter
from agent_search_gateway.storage.url_store import URLStatus, URLStore
from agent_search_gateway.url_normalization import normalize_url
from tests.support.alphaxiv import AlphaXivRecorder
from tests.support.fakes import FakeKeywordSearchProvider
from tests.support.http import RecordingJsonExecutor
from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML
from tests.support.native_search import native_view
from tests.support.search_view import search_view, web_instance

_INVALID_PROVIDERS = (
    "Invalid search providers. Entries accept only instance and extra_body. "
    "Use 'asg status' to choose an instance."
)


async def test_instance_overrides_apply_only_to_selected_eligible_calls() -> None:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    data["providers"]["alphaxiv"] = {
        "credentials": [{"api_url": "https://alpha.test/mcp", "api_key_env": "KEY"}],
        "instances": [
            {
                "name": "discover_papers",
                "interface": "academic",
                "endpoint": "discover_papers",
                "enabled": True,
                "extra_body": {"difficulty": 5},
            },
            {
                "name": "lookup_paper",
                "interface": "academic",
                "endpoint": "lookup_paper",
                "enabled": True,
            },
        ],
    }
    data["providers"]["linkup"] = {
        "credentials": [{"api_url": "https://linkup.test", "api_key_env": "KEY"}],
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
    config = resolve_instances(data, builtin_definitions(), {"POST_KEY": "post", "KEY": "offline"})
    alpha = AlphaXivRecorder()
    linkup: list[dict[str, object]] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host == "alpha.test":
            return await alpha(request)
        assert request.url.host == "linkup.test"
        linkup.append(json.loads(request.content))
        return httpx.Response(200, json={"results": []})

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    async with aclosing(await build_bindings(config, http_client_factory=factory)) as bindings:

        def papers(*entries: dict[str, object]) -> plan.SearchPlan:
            request = requests.parse_search_request(
                {"keywords": ["  a b ", "c  "], "providers": {"alphaxiv": list(entries)}}
            )
            return plan.prepare_plan(request, bindings.search_view)

        with pytest.raises(InputFailure) as invalid:
            papers({"extra_body": {"difficulty": 3}})
        assert invalid.value.code is ErrorCode.BAD_REQUEST
        discover: dict[str, object] = {
            "instance": "discover_papers",
            "extra_body": {"difficulty": 3},
        }
        with pytest.raises(ExecutionFailure) as skipped:
            papers(discover).require_calls()
        assert skipped.value.code is ErrorCode.NO_SEARCH_PROVIDERS
        mixed = papers(discover, {"instance": "lookup_paper"})
        [missing] = mixed.skipped
        assert missing.key.instance == "discover_papers"
        assert (missing.ordinal, missing.position) == (0, 0)
        [lookup] = mixed.require_calls()
        assert isinstance(lookup, plan.AcademicCall)
        assert (lookup.key.instance, lookup.ordinal, lookup.position) == ("lookup_paper", 1, 1)
        assert alpha.calls == []
        await lookup.provider.search(lookup.binding.query, effective_options=lookup.binding.options)
        assert alpha.tool_names == ["lookup_paper"]
        assert alpha.calls[0].arguments == {"query": "a b c"}

        baseline = requests.parse_search_request({"question": " Q ", "providers": {"linkup": [{}]}})
        override = requests.parse_search_request(
            {"question": " Q ", "providers": {"linkup": [{"extra_body": {"depth": "standard"}}]}}
        )
        for req, count in ((baseline, 1), (override, 2), (baseline, 1)):
            calls = plan.prepare_plan(req, bindings.search_view).require_calls()
            assert len(calls) == count
            for call in calls:
                assert isinstance(call, plan.WebCall)
                await call.provider.search(
                    call.binding.query, effective_options=call.binding.options
                )
        assert [body["depth"] for body in linkup] == ["deep", "standard", "standard", "deep"]
        assert [body["q"] for body in linkup] == [" Q "] * 4


def _build(
    tmp_path: Path,
    providers: Sequence[KeywordSearchProvider],
    *,
    qianfan: RecordingJsonExecutor | None = None,
) -> tuple[SearchExecutor, URLStore, dict[str, CapacityGate]]:
    store = URLStore()
    gates = {p.name: CapacityGate(1) for p in providers}
    view = search_view(*(web_instance(p, capacity=gates[p.name]) for p in providers))
    if qianfan is not None:
        name = "baiduqianfan"
        gates[name] = CapacityGate(1)
        adapters = NativeAdapters(
            {
                (cls.operation, "web"): cls(
                    name=name, secret=SecretValue("sample"), http_executor=qianfan
                )
                for cls in (WebSearch, AgenticSearch)
            }
        )
        pool = CredentialPool("native", name, [CredentialMember(adapters, gates[name])])
        view.update(native_view(pool, {"web_search": {}, "agentic_search": {}}, interface="web"))
    orchestrator = SearchExecutor(
        search_view=view,
        store=store,
        result_writer=ResultWriter(tmp_path / "results"),
    )
    return orchestrator, store, gates


def _providers() -> tuple[FakeKeywordSearchProvider, ...]:
    return tuple(
        FakeKeywordSearchProvider(
            name, [KeywordSearchHit(f"https://example.com/{name}", snippet=name)]
        )
        for name in ("tavily", "exa", "brave")
    )


async def test_keyword_filter_calls_only_selected_provider(tmp_path: Path) -> None:
    providers = _providers()
    orchestrator, store, gates = _build(tmp_path, providers)
    original = orchestrator._search_view
    path = Path(
        await orchestrator.search(
            SearchRequest(keywords=("query",), providers={"exa": (SearchEntry(),)}),
            request_id="11111111",
        )
    )
    assert [p.calls for p in providers] == [[], ["query"], []]
    assert [json.loads(line) for line in path.read_text().splitlines()] == [
        {"type": "web", "url": "https://example.com/exa", "abstract": "exa"}
    ]
    assert [
        store.get(normalize_url(f"https://example.com/{p.name}")) is not None for p in providers
    ] == [False, True, False]
    assert [gates[p.name].max_observed_in_use for p in providers] == [0, 1, 0]
    assert orchestrator._search_view is original


@pytest.mark.parametrize("selector", ["missing", "EXA", " exa ", "", " \t "])
async def test_keyword_bad_selector_has_no_side_effects(tmp_path: Path, selector: str) -> None:
    providers = _providers()
    orchestrator, store, gates = _build(tmp_path, providers)
    before = set((tmp_path / "results").glob("*"))
    with pytest.raises(InputFailure) as error:
        await orchestrator.search(
            parse_search_request({"keywords": ["query"], "providers": {selector: [{}]}}),
            request_id="11111111",
        )
    assert error.value.code is ErrorCode.BAD_REQUEST
    assert error.value.message == (
        "Search selector has no enabled match" if selector.strip() else _INVALID_PROVIDERS
    )
    assert all(not p.calls for p in providers)
    assert all(gates[p.name].max_observed_in_use == 0 for p in providers)
    assert all(store.get(normalize_url(f"https://example.com/{p.name}")) is None for p in providers)
    assert set((tmp_path / "results").glob("*")) == before


async def test_keyword_empty_runtime_without_selector(tmp_path: Path) -> None:
    orchestrator, _, _ = _build(tmp_path, ())
    with pytest.raises(ExecutionFailure) as error:
        await orchestrator.search(SearchRequest(keywords=("query",)), request_id="11111111")
    assert error.value.code is ErrorCode.NO_SEARCH_PROVIDERS
    assert error.value.message == (
        "No enabled search provider can use the supplied inputs and selection."
    )


@pytest.mark.parametrize("selector", ["missing", " "])
async def test_keyword_empty_runtime_rejects_explicit_selector(
    tmp_path: Path, selector: str
) -> None:
    orchestrator, _, _ = _build(tmp_path, ())
    with pytest.raises(InputFailure) as error:
        request = parse_search_request({"keywords": ["query"], "providers": {selector: [{}]}})
        await orchestrator.search(request, request_id="11111111")
    assert error.value.code is ErrorCode.BAD_REQUEST
    assert error.value.message == (
        "Search selector has no enabled match" if selector.strip() else _INVALID_PROVIDERS
    )
    with pytest.raises(InputFailure) as missing_text:
        parse_search_request({"providers": {selector: [{}]}})
    assert missing_text.value.code is (
        ErrorCode.EMPTY_QUERY if selector.strip() else ErrorCode.BAD_REQUEST
    )
    with pytest.raises(InputFailure) as blank:
        parse_search_request({"keywords": [" "], "providers": {selector: [{}]}})
    assert blank.value.code is ErrorCode.BAD_REQUEST
    assert blank.value.message == "Search text must be a nonblank UTF-8 string"
    assert not list((tmp_path / "results").glob("*"))


async def test_keyword_selected_failure_does_not_fall_back(tmp_path: Path) -> None:
    providers = _providers()
    providers[1].failure = ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "selected failed")
    orchestrator, _, _ = _build(tmp_path, providers)
    with pytest.raises(ExecutionFailure) as error:
        await orchestrator.search(
            SearchRequest(keywords=("query",), providers={"exa": (SearchEntry(),)}),
            request_id="11111111",
        )
    assert error.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    assert error.value.message == "All search providers failed"
    assert [p.calls for p in providers] == [[], ["query"], []]
    assert not list((tmp_path / "results").glob("*"))


async def test_keyword_selected_empty_success_writes_empty_file(tmp_path: Path) -> None:
    providers = _providers()
    providers[1].result = []
    orchestrator, _, _ = _build(tmp_path, providers)
    path = Path(
        await orchestrator.search(
            SearchRequest(keywords=("query",), providers={"exa": (SearchEntry(),)}),
            request_id="11111111",
        )
    )
    assert path.read_text() == ""
    assert [p.calls for p in providers] == [[], ["query"], []]


async def test_keyword_next_request_without_filter_runs_all_providers(tmp_path: Path) -> None:
    providers = _providers()
    orchestrator, _, _ = _build(tmp_path, providers)
    original = orchestrator._search_view
    await orchestrator.search(
        SearchRequest(keywords=("first",), providers={"exa": (SearchEntry(),)}),
        request_id="11111111",
    )
    path = Path(
        await orchestrator.search(SearchRequest(keywords=("second",)), request_id="22222222")
    )
    assert [p.calls for p in providers] == [["second"], ["first", "second"], ["second"]]
    assert [json.loads(line)["url"] for line in path.read_text().splitlines()] == [
        f"https://example.com/{p.name}" for p in providers
    ]
    assert orchestrator._search_view is original


async def test_keyword_filter_defers_selected_provider_body_to_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    judge = AsyncMock()
    monkeypatch.setattr(LLMStages, "judge", judge)
    providers = _providers()
    body = "Useful page content with substantive information. " * 100
    providers[1].result = [
        KeywordSearchHit("https://example.com/exa", snippet="exa", raw_content=body)
    ]
    orchestrator, store, _ = _build(tmp_path, providers)
    await orchestrator.search(
        SearchRequest(keywords=("query",), providers={"exa": (SearchEntry(),)}),
        request_id="11111111",
    )
    assert [p.calls for p in providers] == [[], ["query"], []]
    judge.assert_not_called()
    record = store.get(normalize_url("https://example.com/exa"))
    assert record is not None and record.status is URLStatus.NEED_JUDGE
    assert record.raw_content == body


async def test_baiduqianfan_selection_calls_both_instances_in_one_pool(tmp_path: Path) -> None:
    http = RecordingJsonExecutor(
        [
            {"references": [{"url": "https://example.com/web", "snippet": "Web result"}]},
            {
                "web_page_result": {
                    "web_pages": [
                        {"url": "https://example.com/agentic", "snippet": "Agentic result"}
                    ]
                }
            },
        ]
    )
    others = _providers()
    orchestrator, store, gates = _build(tmp_path, others, qianfan=http)

    path = Path(
        await orchestrator.search(
            SearchRequest(keywords=("query",), providers={"baiduqianfan": (SearchEntry(),)}),
            request_id="12121212",
        )
    )

    assert all(not provider.calls for provider in others)
    assert [request.stage for request in http.requests] == ["web_search", "agentic_search"]
    assert [json.loads(line) for line in path.read_text().splitlines()] == [
        {"type": "web", "url": "https://example.com/web", "abstract": "Web result"},
        {"type": "web", "url": "https://example.com/agentic", "abstract": "Agentic result"},
    ]
    assert store.get(normalize_url("https://example.com/web")) is not None
    assert store.get(normalize_url("https://example.com/agentic")) is not None
    assert gates["baiduqianfan"].max_observed_in_use == 1
    assert all(gates[p.name].max_observed_in_use == 0 for p in others)
