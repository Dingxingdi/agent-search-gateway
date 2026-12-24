import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from agent_search_gateway.academic.aggregator import PaperAggregator
from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.contracts.execution import NativeAdapters
from agent_search_gateway.contracts.results import OAResolution, PaperSearchHit
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.models import SearchEntry, SearchRequest
from agent_search_gateway.orchestrators.search import SearchOrchestrator
from agent_search_gateway.providers.native.pooled import PooledAcademicProvider
from agent_search_gateway.search_request import parse_search_request
from agent_search_gateway.storage.result_writer import ResultWriter
from agent_search_gateway.storage.url_store import URLStore
from agent_search_gateway.url_normalization import normalize_url
from tests.orchestrators.test_keyword_search_pipeline import _stages
from tests.support.fakes import FakeAcademicSearchProvider, FakeOAResolver


def _providers() -> tuple[FakeAcademicSearchProvider, ...]:
    return tuple(
        FakeAcademicSearchProvider(
            name,
            [
                PaperSearchHit(
                    source=name,
                    source_id={
                        "arxiv": "2401.00001",
                        "openalex": "W1",
                        "crossref": "10.1000/crossref",
                    }[name],
                    title=name,
                    authors=("Author",),
                    abstract=f"About {name}",
                    doi=f"10.1000/{name}",
                    url=f"https://example.com/{name}",
                )
            ],
        )
        for name in ("arxiv", "openalex", "crossref")
    )


def _build(
    tmp_path: Path, providers: Sequence[FakeAcademicSearchProvider]
) -> tuple[SearchOrchestrator, FakeOAResolver, dict[str, CapacityGate]]:
    resolver = FakeOAResolver()
    gates = {p.name: CapacityGate(1) for p in providers}
    pooled = [
        PooledAcademicProvider(
            CredentialPool(
                "academic", p.name, [CredentialMember(NativeAdapters(academic=p), gates[p.name])]
            )
        )
        for p in providers
    ]
    orchestrator = SearchOrchestrator(
        keyword_providers=(),
        llm_invocations=(),
        stages=_stages(),
        academic_providers=pooled,
        paper_aggregator=PaperAggregator(tuple(p.name for p in providers)),
        paper_resolver=resolver,
        store=URLStore(),
        result_writer=ResultWriter(tmp_path / "results"),
    )
    return orchestrator, resolver, gates


async def test_paper_filter_calls_only_selected_discovery_provider(tmp_path: Path) -> None:
    providers = _providers()
    orchestrator, resolver, gates = _build(tmp_path, providers)
    original = orchestrator._catalog.academic
    path = Path(
        await orchestrator.search(
            SearchRequest(
                keywords=("query",), providers={"openalex": (SearchEntry(interface="academic"),)}
            ),
            request_id="11111111",
        )
    )
    assert [p.calls for p in providers] == [[], ["query"], []]
    [record] = [json.loads(line) for line in path.read_text().splitlines()]
    assert record["title"] == "openalex"
    assert record["type"] == "paper"
    assert record["sources"] == ["openalex"]
    assert resolver.calls == ["10.1000/openalex"]
    assert [
        orchestrator._store.get(normalize_url(f"https://example.com/{p.name}")) is not None
        for p in providers
    ] == [False, True, False]
    assert [gates[p.name].max_observed_in_use for p in providers] == [
        0,
        1,
        0,
    ]
    assert orchestrator._catalog.academic is original


@pytest.mark.parametrize("selector", ["missing", "OPENALEX", " openalex ", "", " \t ", "unpaywall"])
async def test_paper_invalid_selection_does_not_resolve_or_admit(
    tmp_path: Path, selector: str
) -> None:
    providers = _providers()
    orchestrator, resolver, gates = _build(tmp_path, providers)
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
    assert resolver.calls == []
    assert all(gates[p.name].max_observed_in_use == 0 for p in providers)
    assert all(
        orchestrator._store.get(normalize_url(f"https://example.com/{p.name}")) is None
        for p in providers
    )
    assert set((tmp_path / "results").glob("*")) == before


async def test_paper_empty_runtime_without_selector(tmp_path: Path) -> None:
    orchestrator, _, _ = _build(tmp_path, ())
    with pytest.raises(ExecutionFailure) as error:
        await orchestrator.search(SearchRequest(keywords=("query",)), request_id="11111111")
    assert error.value.code is ErrorCode.NO_SEARCH_PROVIDERS
    assert error.value.message == (
        "No enabled search provider can use the supplied inputs and selection."
    )


@pytest.mark.parametrize("selector", ["missing", " "])
async def test_paper_empty_runtime_rejects_explicit_selector(tmp_path: Path, selector: str) -> None:
    orchestrator, _, _ = _build(tmp_path, ())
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


@pytest.mark.parametrize("selected", ["openalex", "valyu"])
async def test_paper_selected_failure_does_not_fall_back(tmp_path: Path, selected: str) -> None:
    providers = (*_providers(), FakeAcademicSearchProvider("valyu"))
    target = next(p for p in providers if p.name == selected)
    target.failure = ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "selected failed")
    orchestrator, resolver, _ = _build(tmp_path, providers)
    with pytest.raises(ExecutionFailure) as error:
        await orchestrator.search(
            SearchRequest(
                keywords=("query",), providers={selected: (SearchEntry(interface="academic"),)}
            ),
            request_id="11111111",
        )
    assert error.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    assert error.value.message == "All search providers failed"
    assert all(p.calls == (["query"] if p.name == selected else []) for p in providers)
    assert not resolver.calls
    assert not list((tmp_path / "results").glob("*"))


@pytest.mark.parametrize("selected", ["openalex", "valyu"])
async def test_paper_empty_selected_success(tmp_path: Path, selected: str) -> None:
    providers = (*_providers(), FakeAcademicSearchProvider("valyu"))
    target = next(p for p in providers if p.name == selected)
    target.result = []
    orchestrator, resolver, _ = _build(tmp_path, providers)
    path = Path(
        await orchestrator.search(
            SearchRequest(
                keywords=("query",), providers={selected: (SearchEntry(interface="academic"),)}
            ),
            request_id="11111111",
        )
    )
    assert path.read_text() == ""
    assert all(p.calls == (["query"] if p.name == selected else []) for p in providers)
    assert resolver.calls == []


async def test_paper_filter_is_request_local(tmp_path: Path) -> None:
    providers = _providers()
    orchestrator, _, _ = _build(tmp_path, providers)
    original = orchestrator._catalog.academic
    await orchestrator.search(
        SearchRequest(
            keywords=("first",), providers={"openalex": (SearchEntry(interface="academic"),)}
        ),
        request_id="11111111",
    )
    path = Path(
        await orchestrator.search(SearchRequest(keywords=("second",)), request_id="22222222")
    )
    assert [p.calls for p in providers] == [["second"], ["first", "second"], ["second"]]
    assert [json.loads(line)["title"] for line in path.read_text().splitlines()] == [
        p.name for p in providers
    ]
    assert orchestrator._catalog.academic is original


async def test_paper_valid_selection_keeps_oa_enrichment(tmp_path: Path) -> None:
    providers = _providers()
    orchestrator, resolver, _ = _build(tmp_path, providers)
    resolver.result = OAResolution(
        landing_url=None,
        pdf_url=normalize_url("https://example.com/open.pdf"),
        is_open_access=True,
        oa_status="green",
    )
    path = Path(
        await orchestrator.search(
            SearchRequest(
                keywords=("query",), providers={"openalex": (SearchEntry(interface="academic"),)}
            ),
            request_id="11111111",
        )
    )
    [record] = [json.loads(line) for line in path.read_text().splitlines()]
    assert resolver.calls == ["10.1000/openalex"]
    assert record["is_open_access"] is True
    assert record["pdf_url"] == "https://example.com/open.pdf"
    assert record["type"] == "paper"
    assert record["sources"] == ["openalex"]
    assert orchestrator._store.get(normalize_url(record["url"])) is not None
    assert orchestrator._store.get(normalize_url(record["pdf_url"])) is None
