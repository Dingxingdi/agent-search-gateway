import asyncio
import json
from pathlib import Path

import pytest

from agent_search_gateway.academic.aggregator import PaperAggregator
from agent_search_gateway.academic.cached_resolver import CachedOAResolver
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.models import OAResolution, SearchRequest
from agent_search_gateway.orchestrators.search import SearchOrchestrator
from agent_search_gateway.provider_options import PreparedOptions
from agent_search_gateway.providers.contracts import PaperSearchHit
from agent_search_gateway.result_writer import ResultWriter
from agent_search_gateway.search_request import parse_search_request
from agent_search_gateway.url_normalization import normalize_url
from agent_search_gateway.url_store import URLStore
from tests.orchestrators.test_keyword_search_pipeline import _stages
from tests.support.fakes import FakeAcademicSearchProvider, FakeOAResolver
from tests.support.logging import structured_test_logger

PRIORITY = ("arxiv", "semantic_scholar", "openalex", "dblp", "crossref", "core")


def _hit(
    source: str,
    source_id: str,
    *,
    title: str = "Paper",
    abstract: str = "",
    doi: str = "",
    url: str | None = None,
    pdf_url: str = "",
) -> PaperSearchHit:
    return PaperSearchHit(
        source=source,
        source_id=source_id,
        title=title,
        authors=("A. Author",),
        abstract=abstract,
        doi=doi,
        url=url or f"https://example.test/{source}/{source_id}",
        pdf_url=pdf_url,
    )


def _orchestrator(
    tmp_path: Path,
    providers: list[object],
    *,
    resolver: object | None = None,
    store: URLStore | None = None,
    logger: object | None = None,
) -> SearchOrchestrator:
    return SearchOrchestrator(
        keyword_providers=(),
        llm_invocations=(),
        stages=_stages(),
        academic_providers=providers,  # type: ignore[arg-type]
        paper_aggregator=PaperAggregator(PRIORITY),
        paper_resolver=resolver,  # type: ignore[arg-type]
        store=store or URLStore(),
        result_writer=ResultWriter(tmp_path),
        logger=logger,  # type: ignore[arg-type]
    )


async def test_paper_search_rejects_empty_query_and_missing_providers(tmp_path: Path) -> None:
    orchestrator = _orchestrator(tmp_path, [])
    with pytest.raises(InputFailure) as empty:
        await orchestrator.search(
            parse_search_request({"keywords": ["   "]}), request_id="11111111"
        )
    assert empty.value.code is ErrorCode.BAD_REQUEST
    with pytest.raises(InputFailure) as missing_text:
        parse_search_request({})
    assert missing_text.value.code is ErrorCode.EMPTY_QUERY

    with pytest.raises(ExecutionFailure) as missing:
        await orchestrator.search(SearchRequest(keywords=("query",)), request_id="22222222")
    assert missing.value.code is ErrorCode.NO_SEARCH_PROVIDERS
    assert not list(tmp_path.glob("search-*.jsonl"))


async def test_partial_success_and_completed_empty_are_success_but_all_fail_is_error(
    tmp_path: Path,
) -> None:
    failure = ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "failed")
    good = FakeAcademicSearchProvider("openalex", [_hit("openalex", "W1", title="Good")])
    failed = FakeAcademicSearchProvider("core", failure=failure)
    target = await _orchestrator(tmp_path, [failed, good]).search(
        SearchRequest(keywords=("query",)), request_id="11111111"
    )
    assert Path(target).name == "search-11111111.jsonl"
    contents = Path(target).read_text(encoding="utf-8")
    assert contents.count("\n") == 1
    assert json.loads(contents)["type"] == "paper"

    empty_dir = tmp_path / "empty"
    empty = FakeAcademicSearchProvider("openalex", [])
    empty_target = await _orchestrator(empty_dir, [failed, empty]).search(
        SearchRequest(keywords=("query",)), request_id="22222222"
    )
    assert Path(empty_target).read_text(encoding="utf-8") == ""

    all_failed_dir = tmp_path / "failed"
    with pytest.raises(ExecutionFailure) as caught:
        await _orchestrator(all_failed_dir, [failed]).search(
            SearchRequest(keywords=("query",)), request_id="33333333"
        )
    assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    assert not list(all_failed_dir.glob("search-*.jsonl"))


async def test_valyu_and_semantic_scholar_merge_strong_ids_and_keep_sparse_results(
    tmp_path: Path,
) -> None:
    from agent_search_gateway.observability import SecretValue
    from agent_search_gateway.providers.academic.semantic_scholar import SemanticScholarProvider
    from agent_search_gateway.providers.academic.valyu import ValyuProvider
    from tests.support.http import RecordingJsonExecutor

    doi, arxiv = "10.1000/tides", "2401.00001"
    valyu_rows = [
        {
            "id": "opaque-1",
            "url": "https://first.test/work",
            "doi": doi,
            "abstract": "Valyu DOI abstract",
        },
        {
            "id": "opaque-2",
            "url": f"https://arxiv.org/abs/{arxiv}",
            "abstract": "Valyu arXiv abstract",
        },
        {
            "id": "opaque-3",
            "url": "https://sparse.test/valyu",
            "abstract": "Valyu sparse abstract",
        },
    ]
    valyu_http = RecordingJsonExecutor(
        [
            {
                "success": True,
                "results": [
                    {**row, "source_type": "paper", "title": "Tides"} for row in valyu_rows
                ],
            }
        ]
    )
    scholar_http = RecordingJsonExecutor(
        [
            {
                "data": [
                    {
                        "paperId": (str(i) * 40),
                        "title": "Tides",
                        "url": f"https://scholar.test/{i}",
                        "authors": [{"name": "Researcher"}],
                        "externalIds": identifiers,
                    }
                    for i, identifiers in enumerate(({"DOI": doi}, {"ArXiv": arxiv}, {}), start=1)
                ]
            }
        ]
    )
    providers = [
        SemanticScholarProvider(scholar_http),
        ValyuProvider(valyu_http, api_key=SecretValue("fixture")),
    ]
    orchestrator = _orchestrator(tmp_path, list(providers))
    target = Path(
        await orchestrator.search(SearchRequest(keywords=("topic",)), request_id="12345678")
    )
    rows = [json.loads(line) for line in target.read_text().splitlines()]
    assert len(scholar_http.requests) == len(valyu_http.requests) == 1
    assert len(rows) == 4
    assert all(row["type"] == "paper" for row in rows)
    merged = [row for row in rows if row["sources"] == ["semantic_scholar", "valyu"]]
    assert len(merged) == 2
    merged_by_scholar_id = {row["identifiers"]["semantic_scholar_id"]: row for row in merged}
    assert set(merged_by_scholar_id) == {"1" * 40, "2" * 40}
    doi_row = merged_by_scholar_id["1" * 40]
    assert doi_row["identifiers"] == {
        "doi": doi,
        "arxiv_id": "",
        "semantic_scholar_id": "1" * 40,
        "openalex_id": "",
        "dblp_key": "",
        "core_id": "",
    }
    assert doi_row["abstract"] == "Valyu DOI abstract"
    assert doi_row["url"] == "https://scholar.test/1"
    arxiv_row = merged_by_scholar_id["2" * 40]
    assert arxiv_row["identifiers"] == {
        "doi": "",
        "arxiv_id": arxiv,
        "semantic_scholar_id": "2" * 40,
        "openalex_id": "",
        "dblp_key": "",
        "core_id": "",
    }
    assert arxiv_row["abstract"] == "Valyu arXiv abstract"
    assert arxiv_row["url"] == "https://scholar.test/2"
    for row in merged:
        assert row["title"] == "Tides"
        assert row["authors"] == ["Researcher"]
    assert {row["url"] for row in rows if len(row["sources"]) == 1} == {
        "https://scholar.test/3",
        "https://sparse.test/valyu",
    }
    assert "opaque-" not in target.read_text()
    assert all("valyu_id" not in row["identifiers"] for row in rows)


class ControlledProvider:
    def __init__(self, name: str, hit: PaperSearchHit) -> None:
        self.name = name
        self.hit = hit
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[PaperSearchHit]:
        self.started.set()
        await self.release.wait()
        return [self.hit]


async def test_providers_run_concurrently_but_output_uses_configured_order(tmp_path: Path) -> None:
    first = ControlledProvider("openalex", _hit("openalex", "W2", title="First"))
    second = ControlledProvider("core", _hit("core", "core-2", title="Second"))
    orchestrator = _orchestrator(tmp_path, [first, second])

    task = asyncio.create_task(
        orchestrator.search(SearchRequest(keywords=("query",)), request_id="44444444")
    )
    await asyncio.wait_for(first.started.wait(), timeout=1)
    await asyncio.wait_for(second.started.wait(), timeout=1)
    second.release.set()
    await asyncio.sleep(0)
    first.release.set()
    target = Path(await task)

    titles = [json.loads(line)["title"] for line in target.read_text().splitlines()]
    assert titles == ["First", "Second"]


async def test_duplicate_hits_merge_then_resolve_doi_once_and_admit_only_landing(
    tmp_path: Path,
) -> None:
    direct_pdf = "https://publisher.example/direct.pdf"
    first = FakeAcademicSearchProvider(
        "openalex",
        [
            _hit(
                "openalex",
                "W3",
                title="Merged",
                abstract="Academic abstract",
                doi="10.1000/shared",
                url="https://publisher.example/landing",
                pdf_url=direct_pdf,
            )
        ],
    )
    second = FakeAcademicSearchProvider(
        "core",
        [_hit("core", "core-3", title="Merged", doi="10.1000/shared")],
    )
    resolver = FakeOAResolver(
        OAResolution(
            landing_url=normalize_url("https://repository.example/landing"),
            pdf_url=normalize_url("https://repository.example/resolved.pdf"),
            is_open_access=True,
            oa_status="green",
            license="cc-by",
        )
    )
    store = URLStore()
    target = Path(
        await _orchestrator(
            tmp_path,
            [first, second],
            resolver=resolver,
            store=store,
        ).search(SearchRequest(keywords=("query",)), request_id="55555555")
    )
    payloads = [json.loads(line) for line in target.read_text().splitlines()]
    assert len(payloads) == 1
    assert payloads[0]["type"] == "paper"
    assert resolver.calls == ["10.1000/shared"]
    assert payloads[0]["pdf_url"] == direct_pdf
    landing = normalize_url("https://publisher.example/landing")
    assert store.get(landing) is not None
    assert store.get(landing).abstract == "Academic abstract"  # type: ignore[union-attr]
    assert store.get(normalize_url(direct_pdf)) is None


@pytest.mark.parametrize("abstract", ["Academic abstract", ""], ids=["abstract", "title-fallback"])
async def test_paper_backfills_direct_landing_and_lists_pdf_before_explicit_fetch(
    tmp_path: Path, abstract: str
) -> None:
    from agent_search_gateway.models import URLRecord, URLStatus
    from agent_search_gateway.providers.contracts import URLFetchCandidate
    from tests.orchestrators.test_url_fetch_flow import _build as build_fetch
    from tests.orchestrators.test_url_fetch_flow import _FlowClient
    from tests.support.fakes import FakeURLFetchProvider

    landing = normalize_url("https://example.test/paper")
    pdf = normalize_url("https://example.test/paper.pdf")
    title = "Academic title"
    paper = FakeAcademicSearchProvider(
        "core", [_hit("core", "1", title=title, abstract=abstract, url=landing, pdf_url=pdf)]
    )
    store = URLStore()
    search = _orchestrator(tmp_path, [paper], store=store)
    web = FakeURLFetchProvider(
        "fetch", URLFetchCandidate(raw_content="landing raw", content="landing body")
    )
    client = _FlowClient()
    fetch = build_fetch(store, client, [web])
    assert await fetch.url_fetch(landing) == "landing body"

    path = Path(await search.search(SearchRequest(keywords=("query",)), request_id="ac001812"))
    row = json.loads(path.read_text())
    assert row["type"] == "paper"
    assert (row["url"], row["title"], row["abstract"], row["pdf_url"]) == (
        landing,
        title,
        abstract,
        pdf,
    )
    assert store.get(landing) == URLRecord(
        landing, "landing raw", "landing body", abstract or title, URLStatus.READY
    )
    assert store.get(pdf) is None and web.calls == [landing]

    web.result = URLFetchCandidate(raw_content="PDF extracted text")
    assert await fetch.url_fetch(pdf) == client.clean_output
    assert store.get(pdf) == URLRecord(
        pdf, "PDF extracted text", client.clean_output, "", URLStatus.READY
    )
    assert web.calls == [landing, pdf]
    assert [model for model, _ in client.calls[2:]] == [
        "judge-model",
        "clean-model",
        "safety-model",
    ]
    assert client.calls[-1][1].endswith(client.clean_output)


async def test_title_fallback_is_used_for_landing_admission_and_logs_are_payload_safe(
    tmp_path: Path,
) -> None:
    logger, stream = structured_test_logger("tests.paper.pipeline")
    title = "TITLE_PAYLOAD_SENTINEL"
    doi = "10.1000/doi-payload-sentinel"
    query = "QUERY_PAYLOAD_SENTINEL"
    provider = FakeAcademicSearchProvider(
        "openalex",
        [_hit("openalex", "W4", title=title, doi=doi, url="https://example.test/paper")],
    )
    store = URLStore()
    await _orchestrator(tmp_path, [provider], store=store, logger=logger).search(
        SearchRequest(keywords=(query,)), request_id="66666666"
    )
    admitted = store.get(normalize_url("https://example.test/paper"))
    assert admitted is not None and admitted.abstract == title
    logs = stream.getvalue()
    assert "event=provider_started" in logs
    assert "stage=paper_search" in logs
    assert "event=provider_completed" in logs
    assert query not in logs
    assert title not in logs
    assert doi not in logs


async def test_json_adapter_summaries_stay_local_before_paper_aggregation(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    import httpx

    from agent_search_gateway.config import ResolvedRatePolicy
    from agent_search_gateway.models import RetryPolicy
    from agent_search_gateway.observability import KeyValueFormatter, SecretRedactor, SecretValue
    from agent_search_gateway.providers.academic.core import CoreProvider
    from agent_search_gateway.providers.academic.crossref import CrossrefProvider
    from agent_search_gateway.providers.academic.openalex import OpenAlexProvider
    from agent_search_gateway.providers.academic.semantic_scholar import SemanticScholarProvider
    from agent_search_gateway.providers.academic.unpaywall import UnpaywallResolver
    from agent_search_gateway.providers.http import HttpExecutor
    from agent_search_gateway.rate_limit import RateGate

    caplog.set_level(logging.DEBUG)
    gate = RateGate(ResolvedRatePolicy(min_interval_seconds=60))
    await gate.permit(timeout_seconds=0)
    credential = SecretValue("offline-openalex")
    sent_hosts: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent_hosts.append(str(request.url.host))
        if request.url.host == "crossref.test":
            items = [
                {"DOI": "10.1000/shared", "title": ["PRIVATE_CROSSREF_TITLE"]},
                {},
            ]
            payload: object = {"message": {"items": items}}
        elif request.url.host == "openalex.test":
            assert request.headers.get("authorization") == f"Bearer {credential.reveal()}"
            assert credential.reveal() not in str(request.url)
            results = [
                {
                    "id": "W123",
                    "title": "PRIVATE_OPENALEX_TITLE",
                    "doi": "10.1000/shared",
                    "abstract_inverted_index": {"PRIVATE_ABSTRACT": [0]},
                }
            ]
            payload = {"results": results}
        elif request.url.host == "core.test":
            payload = {"results": [None, {}]}
        else:
            payload = {"error": "quota blocked"}
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:

        def executor(name: str) -> HttpExecutor:
            return HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name=name)

        providers: list[object] = [
            CrossrefProvider(executor("crossref"), api_url="https://crossref.test"),
            OpenAlexProvider(
                executor("openalex"),
                api_url="https://openalex.test",
                api_key=credential,
            ),
            CoreProvider(
                executor("core"),
                api_url="https://core.test",
                api_key=SecretValue("[REDACTED_SECRET]"),
            ),
            SemanticScholarProvider(executor("semantic_scholar"), api_url="https://semantic.test"),
        ]
        resolver = UnpaywallResolver(
            HttpExecutor(
                client, RetryPolicy(1, 0, 0, 0.02), provider_name="unpaywall", rate_gate=gate
            ),
            contact_email=SecretValue("offline@example.test"),
        )
        orchestrator = _orchestrator(tmp_path, providers, resolver=resolver)
        target = await orchestrator.search(
            SearchRequest(keywords=("mixed",)), request_id="77777777"
        )
        rows = [json.loads(line) for line in Path(target).read_text().splitlines()]
        assert len(rows) == 1
        assert sorted(sent_hosts) == [
            "core.test",
            "crossref.test",
            "openalex.test",
            "semantic.test",
        ]
        assert rows[0]["type"] == "paper"
        assert rows[0]["sources"] == ["openalex", "crossref"]
        assert rows[0]["abstract"] == "PRIVATE_ABSTRACT"
        assert rows[0]["url"] == "https://openalex.org/W123"
        assert any(
            getattr(r, "gateway_fields", {}).get("reason") == "rate_limit_wait_timeout"
            for r in caplog.records
        )
        assert rows[0]["title"] == "PRIVATE_OPENALEX_TITLE"
        assert rows[0]["identifiers"]["doi"] == "10.1000/shared"
        assert "diagnostics" not in rows[0]

    records = [record for record in caplog.records if getattr(record, "gateway_event", None)]
    summaries = [
        vars(record)["gateway_fields"]
        for record in records
        if getattr(record, "gateway_event", None) == "provider_candidates_summary"
    ]
    assert len(summaries) == 3
    partitions = [
        (fields["provider"], fields["received"], fields["accepted"], fields["rejected"])
        for fields in summaries
    ]
    assert sorted(partitions) == [("core", 2, 0, 2), ("crossref", 2, 1, 1), ("openalex", 1, 1, 0)]
    formatter = KeyValueFormatter(SecretRedactor([]))
    assert "PRIVATE_" not in "\n".join(formatter.format(record) for record in records)


async def test_oa_outage_keeps_paper_search_completion_and_all_papers(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    import httpx

    from agent_search_gateway.models import RetryPolicy
    from agent_search_gateway.observability import KeyValueFormatter, SecretRedactor, SecretValue
    from agent_search_gateway.providers.academic.unpaywall import UnpaywallResolver
    from agent_search_gateway.providers.http import HttpExecutor

    caplog.set_level(logging.DEBUG)
    provider = FakeAcademicSearchProvider(
        "openalex",
        [
            _hit("openalex", "W1501", title="First", doi="10.1000/first"),
            _hit("openalex", "W1502", title="Second", doi="10.1000/second"),
        ],
    )
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500, json={"error": "PRIVATE_OUTAGE"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        resolver = UnpaywallResolver(
            HttpExecutor(client, RetryPolicy(2, 0, 0, 5), provider_name="unpaywall"),
            contact_email=SecretValue("PRIVATE_EMAIL@example.test"),
        )
        search = _orchestrator(tmp_path, [provider], resolver=CachedOAResolver(resolver))
        first = await search.search(SearchRequest(keywords=("query",)), request_id="15151515")
        assert calls == 4
        target = await search.search(SearchRequest(keywords=("query",)), request_id="16161616")
        assert Path(target).read_bytes() == Path(first).read_bytes()
    rows = [json.loads(line) for line in Path(target).read_text().splitlines()]
    assert all(row["type"] == "paper" for row in rows)
    assert [row["title"] for row in rows] == ["First", "Second"]
    assert calls == 8
    records = [record for record in caplog.records if getattr(record, "gateway_event", "")]
    terminals = [
        (
            vars(record)["gateway_event"],
            vars(record)["gateway_fields"]["provider"],
            vars(record)["gateway_fields"]["stage"],
        )
        for record in records
        if vars(record)["gateway_event"] in {"provider_completed", "provider_failed"}
    ]
    per_search = [
        ("provider_completed", "openalex", "paper_search"),
        ("provider_failed", "unpaywall", "oa_resolve"),
        ("provider_failed", "unpaywall", "oa_resolve"),
    ]
    assert terminals == per_search * 2
    assert (
        sum(vars(record)["gateway_event"] == "paper_enrichment_failed" for record in records) == 4
    )
    assert not any("diagnostics" in row for row in rows)
    formatter = KeyValueFormatter(SecretRedactor([]))
    assert "PRIVATE_" not in "\n".join(formatter.format(record) for record in records)
