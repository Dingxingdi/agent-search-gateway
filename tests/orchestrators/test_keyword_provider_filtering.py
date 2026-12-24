import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.contracts.execution import (
    KeywordSearchProvider,
    LLMInvocation,
    NativeAdapters,
)
from agent_search_gateway.contracts.results import KeywordSearchHit
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.models import SearchEntry, SearchRequest
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.orchestrators.search import SearchOrchestrator
from agent_search_gateway.providers.native.pooled import PooledWebProvider
from agent_search_gateway.providers.web.baiduqianfan import BaiduQianfanAdapter
from agent_search_gateway.search_request import parse_search_request
from agent_search_gateway.storage.result_writer import ResultWriter
from agent_search_gateway.storage.url_store import URLStatus, URLStore
from agent_search_gateway.url_normalization import normalize_url
from tests.support.fakes import FakeKeywordSearchProvider, FakeLLMClient
from tests.support.http import RecordingJsonExecutor
from tests.support.llm_stages import make_llm_stages


def _build(
    tmp_path: Path, providers: Sequence[KeywordSearchProvider]
) -> tuple[SearchOrchestrator, URLStore, FakeLLMClient, dict[str, CapacityGate]]:
    store = URLStore()
    judge = LLMInvocation("judge_only", "review-model")
    client = FakeLLMClient("judge_only", json_result={"ok": True})
    stages = make_llm_stages(
        {client.name: client}, judge=judge, safety=judge, content_clean=judge, focus_summary=judge
    )
    gates = {p.name: CapacityGate(1) for p in providers}
    pooled = [
        PooledWebProvider(
            CredentialPool("web", p.name, [CredentialMember(NativeAdapters(web=p), gates[p.name])])
        )
        for p in providers
    ]
    orchestrator = SearchOrchestrator(
        keyword_providers=pooled,
        llm_invocations=(),
        stages=stages,
        store=store,
        result_writer=ResultWriter(tmp_path / "results"),
    )
    return orchestrator, store, client, gates


def _providers() -> tuple[FakeKeywordSearchProvider, ...]:
    return tuple(
        FakeKeywordSearchProvider(
            name, [KeywordSearchHit(f"https://example.com/{name}", snippet=name)]
        )
        for name in ("tavily", "exa", "brave")
    )


async def test_keyword_filter_calls_only_selected_provider(tmp_path: Path) -> None:
    providers = _providers()
    orchestrator, store, _, gates = _build(tmp_path, providers)
    original = orchestrator._catalog.web
    path = Path(
        await orchestrator.search(
            SearchRequest(keywords=("query",), providers={"exa": (SearchEntry(interface="web"),)}),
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
    assert orchestrator._catalog.web is original


@pytest.mark.parametrize("selector", ["missing", "EXA", " exa ", "", " \t "])
async def test_keyword_bad_selector_has_no_side_effects(tmp_path: Path, selector: str) -> None:
    providers = _providers()
    orchestrator, store, client, gates = _build(tmp_path, providers)
    before = set((tmp_path / "results").glob("*"))
    with pytest.raises(InputFailure) as error:
        await orchestrator.search(
            parse_search_request({"keywords": ["query"], "providers": {selector: [{}]}}),
            request_id="11111111",
        )
    assert error.value.code is ErrorCode.BAD_REQUEST
    assert error.value.message == (
        "Search selector has no enabled match" if selector.strip() else "Invalid search providers"
    )
    assert all(not p.calls for p in providers)
    assert all(gates[p.name].max_observed_in_use == 0 for p in providers)
    assert all(store.get(normalize_url(f"https://example.com/{p.name}")) is None for p in providers)
    assert not client.json_calls
    assert set((tmp_path / "results").glob("*")) == before


async def test_keyword_empty_runtime_without_selector(tmp_path: Path) -> None:
    orchestrator, _, _, _ = _build(tmp_path, ())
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
    orchestrator, _, _, _ = _build(tmp_path, ())
    with pytest.raises(InputFailure) as error:
        request = parse_search_request({"keywords": ["query"], "providers": {selector: [{}]}})
        await orchestrator.search(request, request_id="11111111")
    assert error.value.code is ErrorCode.BAD_REQUEST
    assert error.value.message == (
        "Search selector has no enabled match" if selector.strip() else "Invalid search providers"
    )
    with pytest.raises(InputFailure) as missing_text:
        parse_search_request({"providers": {selector: [{}]}})
    assert missing_text.value.code is ErrorCode.EMPTY_QUERY
    with pytest.raises(InputFailure) as blank:
        parse_search_request({"keywords": [" "], "providers": {selector: [{}]}})
    assert blank.value.code is ErrorCode.BAD_REQUEST
    assert blank.value.message == "Search text must be a nonblank UTF-8 string"
    assert not list((tmp_path / "results").glob("*"))


async def test_keyword_selected_failure_does_not_fall_back(tmp_path: Path) -> None:
    providers = _providers()
    providers[1].failure = ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "selected failed")
    orchestrator, _, _, _ = _build(tmp_path, providers)
    with pytest.raises(ExecutionFailure) as error:
        await orchestrator.search(
            SearchRequest(keywords=("query",), providers={"exa": (SearchEntry(interface="web"),)}),
            request_id="11111111",
        )
    assert error.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    assert error.value.message == "All search providers failed"
    assert [p.calls for p in providers] == [[], ["query"], []]
    assert not list((tmp_path / "results").glob("*"))


async def test_keyword_selected_empty_success_writes_empty_file(tmp_path: Path) -> None:
    providers = _providers()
    providers[1].result = []
    orchestrator, _, _, _ = _build(tmp_path, providers)
    path = Path(
        await orchestrator.search(
            SearchRequest(keywords=("query",), providers={"exa": (SearchEntry(interface="web"),)}),
            request_id="11111111",
        )
    )
    assert path.read_text() == ""
    assert [p.calls for p in providers] == [[], ["query"], []]


async def test_keyword_next_request_without_filter_runs_all_providers(tmp_path: Path) -> None:
    providers = _providers()
    orchestrator, _, _, _ = _build(tmp_path, providers)
    original = orchestrator._catalog.web
    await orchestrator.search(
        SearchRequest(keywords=("first",), providers={"exa": (SearchEntry(interface="web"),)}),
        request_id="11111111",
    )
    path = Path(
        await orchestrator.search(SearchRequest(keywords=("second",)), request_id="22222222")
    )
    assert [p.calls for p in providers] == [["second"], ["first", "second"], ["second"]]
    assert [json.loads(line)["url"] for line in path.read_text().splitlines()] == [
        f"https://example.com/{p.name}" for p in providers
    ]
    assert orchestrator._catalog.web is original


async def test_keyword_filter_defers_selected_provider_body_to_fetch(tmp_path: Path) -> None:
    providers = _providers()
    body = "Useful page content with substantive information. " * 100
    providers[1].result = [
        KeywordSearchHit("https://example.com/exa", snippet="exa", raw_content=body)
    ]
    orchestrator, store, client, _ = _build(tmp_path, providers)
    await orchestrator.search(
        SearchRequest(keywords=("query",), providers={"exa": (SearchEntry(interface="web"),)}),
        request_id="11111111",
    )
    assert [p.calls for p in providers] == [[], ["query"], []]
    assert client.json_calls == client.text_calls == []
    record = store.get(normalize_url("https://example.com/exa"))
    assert record is not None and record.status is URLStatus.NEED_JUDGE
    assert record.raw_content == body


async def test_baiduqianfan_selection_calls_only_one_logical_provider(tmp_path: Path) -> None:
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
    baidu = BaiduQianfanAdapter(
        name="baiduqianfan", secret=SecretValue("sample"), http_executor=http
    )
    others = _providers()
    orchestrator, store, _, gates = _build(tmp_path, [*others, baidu])

    path = Path(
        await orchestrator.search(
            SearchRequest(
                keywords=("query",), providers={"baiduqianfan": (SearchEntry(interface="web"),)}
            ),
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
