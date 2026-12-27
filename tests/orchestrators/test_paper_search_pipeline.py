import asyncio
import json
import logging
from collections.abc import Sequence
from pathlib import Path

import pytest

from agent_search_gateway.academic.aggregator import PaperAggregator
from agent_search_gateway.academic.cached_resolver import CachedOAResolver
from agent_search_gateway.contracts.execution import (
    AcademicSearchProvider,
    AgentInvocation,
    AgentTextRunner,
    ChatMessage,
    LLMInvocation,
    OAResolver,
)
from agent_search_gateway.contracts.options import PreparedOptions
from agent_search_gateway.contracts.requests import (
    SearchRequest,
    URLFetchRequest,
    parse_search_request,
)
from agent_search_gateway.contracts.results import KeywordSearchHit, OAResolution, PaperSearchHit
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.search.execution import SearchExecutor
from agent_search_gateway.storage.result_writer import ResultWriter
from agent_search_gateway.storage.url_store import URLStatus, URLStore
from agent_search_gateway.url_normalization import normalize_url
from tests.support.fakes import (
    FakeAcademicSearchProvider,
    FakeKeywordSearchProvider,
    FakeLLMClient,
    FakeOAResolver,
)
from tests.support.llm_stages import pooled_test_llm
from tests.support.logging import structured_test_logger
from tests.support.search_view import (
    agent_instance,
    llm_instance,
    paper_instance,
    search_view,
    web_instance,
)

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
    providers: Sequence[AcademicSearchProvider],
    *,
    resolver: OAResolver | None = None,
    store: URLStore | None = None,
    logger: logging.Logger | None = None,
) -> SearchExecutor:
    return SearchExecutor(
        search_view=search_view(*(paper_instance(p) for p in providers)),
        paper_aggregator=PaperAggregator(PRIORITY),
        paper_resolver=resolver,
        store=store or URLStore(),
        result_writer=ResultWriter(tmp_path),
        logger=logger or logging.getLogger("agent_search_gateway.search.execution"),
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
    from agent_search_gateway.providers.native.semantic_scholar.paper_search import (
        SemanticScholarProvider,
    )
    from agent_search_gateway.providers.native.valyu.search import ValyuProvider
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
    providers: list[AcademicSearchProvider] = [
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


_LANDING = "https://publisher.test/paper"
_DOI = "10.1000/shared"
_PDF = "https://publisher.test/paper.pdf"
_QUERY = SearchRequest(keywords=("topic",), question="topic")


@pytest.mark.parametrize("with_resolver", [False, True])
async def test_two_bound_instances_contribute_to_one_source(
    tmp_path: Path, with_resolver: bool
) -> None:
    import tomllib
    from contextlib import aclosing

    import httpx

    from agent_search_gateway.config.resolve import resolve_config
    from agent_search_gateway.contracts import requests
    from agent_search_gateway.providers.native.registry import builtin_definitions
    from agent_search_gateway.runtime import build_bindings
    from agent_search_gateway.search.execution import SearchExecutor
    from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML

    providers = """
        [providers.openalex]
        credentials = [{api_key_env = "SEARCH_KEY"}]
instances = [
            {endpoint = "works", interface = "academic", name = "first", extra_body = {page = 1}},
            {endpoint = "works", interface = "academic", name = "second", extra_body = {page = 2}},
        ]
        [providers.semantic_scholar]
        credentials = [{api_key_env = "SEARCH_KEY"}]
[[providers.semantic_scholar.instances]]
name = "paper_search"
interface = "academic"
endpoint = "paper_search"
enabled = true
        [providers.tavily]
        credentials = [{api_key_env = "SEARCH_KEY", api_url = "https://web.test"}]
[[providers.tavily.instances]]
name = "search"
interface = "web"
endpoint = "search"
enabled = true
    """
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML + providers)
    config = resolve_config(data, builtin_definitions(), {"POST_KEY": "p", "SEARCH_KEY": "s"})
    calls: list[str] = []
    page = "https://example.test/web"

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/works":
            number = request.url.params["page"]
            calls.append("works" + number)
            hit: dict[str, object] = {"id": "W1", "title": "Primary", "doi": _DOI}
            if number == "1":
                hit["primary_location"] = {"landing_page_url": _LANDING}
            else:
                hit["abstract_inverted_index"] = {"Supplement": [0]}
            return httpx.Response(200, json={"results": [hit]})
        if request.url.path.endswith("/paper/search"):
            calls.append("scholar")
            paper = {
                "paperId": "ABCDEF44",
                "title": "Secondary",
                "url": "https://other.test/work",
                "externalIds": {"DOI": _DOI.upper()},
                "citationCount": 11,
            }
            return httpx.Response(200, json={"data": [paper]})
        if request.url.path == "/search":
            calls.append("web")
            rows = [
                {"url": page, "content": "First"},
                {"url": _LANDING, "content": "Landing"},
                {"url": "https://EXAMPLE.test/web", "content": "Later", "raw_content": "Body"},
            ]
            return httpx.Response(200, json={"results": rows})
        pytest.fail(f"unexpected endpoint {request.url.path}")

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    store = URLStore()
    upstream = FakeOAResolver(OAResolution(None, None, True))
    async with aclosing(await build_bindings(config, http_client_factory=factory)) as bindings:
        executor = SearchExecutor(
            search_view=bindings.search_view,
            store=store,
            result_writer=ResultWriter(tmp_path),
            paper_resolver=CachedOAResolver(upstream) if with_resolver else None,
        )
        request = requests.parse_search_request({"keywords": ["K"]})
        first = await executor.search(request, request_id="ac002801")
        second = await executor.search(request, request_id="ac002802")

    assert sorted(calls) == sorted(["works1", "works2", "scholar", "web"] * 2)
    assert upstream.calls == ([_DOI] if with_resolver else [])
    assert Path(first).read_bytes() == Path(second).read_bytes()
    rows = [json.loads(line) for line in Path(first).read_bytes().splitlines()]
    assert [row["type"] for row in rows] == ["web", "paper"]
    web, paper = rows
    assert web == {"type": "web", "url": page, "abstract": "First"}
    assert paper["type"] == "paper" and paper["sources"] == ["openalex", "semantic_scholar"]
    assert paper["title"] == "Primary" and paper["abstract"] == "Supplement"
    assert paper["url"] == _LANDING and paper["citation_counts"] == {"semantic_scholar": 11}
    assert paper["is_open_access"] is (True if with_resolver else None)
    assert "instance" not in paper
    record = store.get(normalize_url(page))
    assert record is not None and record.raw_content == "Body"


def _generated(title: str = "Generated", doi: str = _DOI, url: str = _LANDING) -> str:
    return (
        f"## Paper\nTitle: {title}\nAuthors: Model\nAbstract: Summary\nDOI: {doi}\narXiv:\n"
        f"Published:\nUpdated:\nURL: {url}\nPDF: {_PDF}\nVenue:\nTopics:\n"
        "Citations:\nOpen Access: unknown\nOA Status:\nLicense:"
    )


def _generated_search(
    tmp_path: Path,
    store: URLStore,
    *,
    markdown: str = _generated(),
    runner: AgentTextRunner | None = None,
    native: Sequence[AcademicSearchProvider] = (),
    web: Sequence[FakeKeywordSearchProvider] = (),
    resolver: OAResolver | None = None,
) -> SearchExecutor:
    papers = LLMInvocation("custom", "papers")
    client = pooled_test_llm(FakeLLMClient("custom", text_result=markdown))
    agents = (
        [
            agent_instance(
                runner,
                AgentInvocation("antigravity", "papers"),
                instance="papers",
                interface="academic",
            )
        ]
        if runner
        else []
    )
    return SearchExecutor(
        search_view=search_view(
            llm_instance(
                client,
                papers,
                instance="papers",
                interface="academic",
                endpoint="chat_completions",
            ),
            *agents,
            *(web_instance(p) for p in web),
            *(paper_instance(p) for p in native),
        ),
        paper_resolver=resolver,
        store=store,
        result_writer=ResultWriter(tmp_path),
    )


async def test_generated_paper_cannot_displace_native_metadata_or_cached_web_body(
    tmp_path: Path,
) -> None:
    store = URLStore()
    native = ControlledProvider(
        "openalex",
        _hit("openalex", "W1", title="Native", abstract="Original", doi=_DOI, url=_LANDING),
    )

    async def run(model: str | None, messages: Sequence[ChatMessage]) -> str:
        await native.started.wait()
        native.release.set()
        return _generated()

    wrapper = "https://www.google.com/goto?url=https%3A%2F%2Fpublisher.test%2Fpaper"
    web = FakeKeywordSearchProvider(
        "web",
        [
            KeywordSearchHit(_LANDING, snippet="First"),
            KeywordSearchHit(wrapper, snippet="Later", content="Full text"),
            KeywordSearchHit("https://other.test/page", snippet="Independent"),
        ],
    )
    search = _generated_search(tmp_path, store, runner=run, native=[native], web=[web])
    async with asyncio.timeout(3):
        path = await search.search(_QUERY, request_id="ac001001")
    page, paper = [json.loads(line) for line in Path(path).read_text().splitlines()]
    assert page == {"type": "web", "url": "https://other.test/page", "abstract": "Independent"}
    assert paper["type"] == "paper" and paper["url"] == _LANDING
    assert paper["title"] == "Native" and paper["abstract"] == "Original"
    assert paper["authors"] == ["A. Author"] and paper["identifiers"]["doi"] == _DOI
    assert paper["sources"] == ["openalex", "agent:antigravity", "llm:custom"]
    assert paper["pdf_url"] == _PDF
    assert store.get(normalize_url(_PDF)) is None
    assert store.get(normalize_url(wrapper)) is None
    record = store.get(normalize_url(_LANDING))
    assert record is not None and record.status is URLStatus.NEED_JUDGE
    assert record.content == "Full text" and record.abstract == "First"


@pytest.mark.parametrize("failure", ["timeout", "process", "malformed"])
async def test_generated_failure_spares_successful_paper(tmp_path: Path, failure: str) -> None:
    from agent_search_gateway.providers.agent.antigravity_cli import run_antigravity
    from tests.support.agent_cli import write_fake_cli

    store = URLStore()
    attempted = asyncio.Event()
    marker = tmp_path / "started"

    async def run(model: str | None, messages: Sequence[ChatMessage]) -> str:
        attempted.set()
        if failure == "timeout":
            raise TimeoutError
        if failure == "malformed":
            return _generated("Discard", "10.1000/bad", "https://bad.test/page") + "\n## Paper"
        cli = write_fake_cli(tmp_path, f"Path({str(marker)!r}).touch()\nsys.exit(2)")
        return await run_antigravity(
            model,
            messages,
            provider_name="antigravity",
            command=str(cli),
            timeout_seconds=3,
            pass_env=(),
            quota=None,
        )

    search = _generated_search(tmp_path, store, runner=run)
    path = await search.search(_QUERY, request_id="ac001002")
    assert attempted.is_set()
    if failure == "process":
        assert marker.exists()
    assert json.loads(Path(path).read_text())["sources"] == ["llm:custom"]
    assert store.get(normalize_url("https://bad.test/page")) is None


async def test_generated_invalid_paper_needs_another_completed_batch(tmp_path: Path) -> None:
    invalid = _generated() + "\n## Paper"
    store = URLStore()
    failed = _generated_search(tmp_path, store, markdown=invalid)
    with pytest.raises(ExecutionFailure) as caught:
        await failed.search(_QUERY, request_id="ac001003")
    assert caught.value.code == ErrorCode.ALL_PROVIDERS_FAILED
    assert not list(tmp_path.iterdir())

    empty = FakeAcademicSearchProvider("openalex", [])
    mixed = _generated_search(tmp_path, store, markdown=invalid, native=[empty])
    path = await mixed.search(_QUERY, request_id="ac001004")
    assert Path(path).read_bytes() == b""
    assert store.get(normalize_url(_LANDING)) is None


async def test_generated_conflict_does_not_bridge_strong_ids_or_reorder_hits(
    tmp_path: Path,
) -> None:
    native = FakeAcademicSearchProvider("openalex", [_hit("openalex", "W1", doi=_DOI)])
    markdown = "\n".join(
        [
            _generated("Zulu", "10.1000/z", "https://z.test/p").replace(
                "arXiv:", "arXiv: 2401.00001"
            ),
            _generated("Bridge").replace("arXiv:", "arXiv: 2401.00001"),
            _generated("Alpha", "10.1000/a", "https://a.test/p"),
        ]
    )
    store = URLStore()
    search = _generated_search(tmp_path, store, markdown=markdown, native=[native])
    path = await search.search(_QUERY, request_id="ac001005")
    rows = [json.loads(line) for line in Path(path).read_text().splitlines()]
    assert [(row["title"], row["identifiers"]["doi"], row["sources"]) for row in rows] == [
        ("Paper", _DOI, ["openalex"]),
        ("Zulu", "10.1000/z", ["llm:custom"]),
        ("Alpha", "10.1000/a", ["llm:custom"]),
    ]
    assert store.get(normalize_url(_LANDING)) is None


async def test_generated_waiter_cancellation_spares_shared_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.academic.test_cached_oa_resolver import _GatedResolver, _watch_followers

    upstream = _GatedResolver()
    gate = upstream.gates[_DOI]
    cache = CachedOAResolver(upstream)
    joined = _watch_followers(cache, monkeypatch)
    search = _generated_search(tmp_path, URLStore(), resolver=cache)
    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        leader = group.create_task(search.search(_QUERY, request_id="ac001006"))
        await gate.entered.wait()
        waiter = group.create_task(search.search(_QUERY, request_id="ac001007"))
        await joined.wait()
        joined.clear()
        survivor = group.create_task(search.search(_QUERY, request_id="ac001008"))
        await joined.wait()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert gate.active == 1
        gate.release.set()

    assert gate.calls == 1
    assert not (tmp_path / "search-ac001007.jsonl").exists()
    for task in (leader, survivor):
        assert json.loads(Path(task.result()).read_text())["is_open_access"] is True


@pytest.mark.parametrize("failure", ["timeout", "rate_limit"])
async def test_generated_oa_outage_is_retryable_and_recovery_is_cached(
    tmp_path: Path, failure: str
) -> None:
    import httpx

    from tests.academic.test_cached_oa_resolver import _pooled_unpaywall

    calls = 0
    recovered = False

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if recovered:
            return httpx.Response(
                200, json={"is_oa": True, "oa_status": "green", "oa_locations": []}
            )
        if failure == "timeout":
            raise httpx.ReadTimeout("timeout", request=request)
        return httpx.Response(429)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        cache = CachedOAResolver(_pooled_unpaywall(client))
        search = _generated_search(tmp_path, URLStore(), resolver=cache)
        first = await search.search(_QUERY, request_id="ac001009")
        row = json.loads(Path(first).read_text())
        assert row["identifiers"]["doi"] == _DOI and row["is_open_access"] is None
        assert calls > 0
        failed_calls = calls
        recovered = True
        second = await search.search(_QUERY, request_id="ac001010")
        third = await search.search(_QUERY, request_id="ac001011")
        assert json.loads(Path(second).read_text())["oa_status"] == "green"
        assert Path(second).read_bytes() == Path(third).read_bytes()
        assert calls == failed_calls + 1


@pytest.mark.parametrize("failure", ["serialize", "write", "close", "collision"])
async def test_generated_publication_failure_keeps_committed_url_and_doi(
    tmp_path: Path, failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream = FakeOAResolver(None)
    cache = CachedOAResolver(upstream)
    store = URLStore()
    page = normalize_url("https://other.test/page")
    web = FakeKeywordSearchProvider("web", [KeywordSearchHit(page, snippet="Web", content="Body")])
    markdown = _generated("Bad\ud800") if failure == "serialize" else _generated()
    search = _generated_search(tmp_path, store, markdown=markdown, web=[web], resolver=cache)
    target = tmp_path / "search-ac001012.jsonl"
    if failure == "collision":
        target.write_text("winner")
    elif failure in {"write", "close"}:
        handle = target.open("xb")
        write, close = handle.write, handle.close

        def fail_paper(line: bytes) -> int:
            if b'"type":"paper"' in line:
                raise OSError("write")
            return write(line)

        def fail_close() -> None:
            close()
            raise OSError("close")

        monkeypatch.setattr(Path, "open", lambda *a, **kw: handle)
        if failure == "write":
            monkeypatch.setattr(handle, "write", fail_paper)
        else:
            monkeypatch.setattr(handle, "close", fail_close)

    errors = {"serialize": UnicodeEncodeError, "collision": FileExistsError}
    with pytest.raises(errors.get(failure, OSError)):
        await search.search(_QUERY, request_id="ac001012")
    if failure == "collision":
        assert target.read_text() == "winner"
    else:
        assert not list(tmp_path.iterdir())
    record = store.get(page)
    assert record is not None and record.content == "Body"
    assert store.get(normalize_url(_LANDING)) is not None
    assert upstream.calls == [_DOI]
    assert await cache.resolve(_DOI) is None
    assert upstream.calls == [_DOI]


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
    from agent_search_gateway.contracts.results import URLFetchCandidate
    from agent_search_gateway.storage.url_store import URLRecord, URLStatus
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
    assert await fetch.url_fetch(URLFetchRequest(landing)) == "landing body"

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
    assert await fetch.url_fetch(URLFetchRequest(pdf)) == client.clean_output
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

    from agent_search_gateway.credentials.rate_limit import RateGate, ResolvedRatePolicy
    from agent_search_gateway.credentials.retry import RetryPolicy
    from agent_search_gateway.observability import KeyValueFormatter, SecretRedactor, SecretValue
    from agent_search_gateway.providers.http import HttpExecutor
    from agent_search_gateway.providers.native.core.search_works import CoreProvider
    from agent_search_gateway.providers.native.crossref.works import CrossrefProvider
    from agent_search_gateway.providers.native.openalex.works import OpenAlexProvider
    from agent_search_gateway.providers.native.semantic_scholar.paper_search import (
        SemanticScholarProvider,
    )
    from agent_search_gateway.providers.native.unpaywall.doi import UnpaywallResolver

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

        providers: list[AcademicSearchProvider] = [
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

    from agent_search_gateway.credentials.retry import RetryPolicy
    from agent_search_gateway.observability import KeyValueFormatter, SecretRedactor, SecretValue
    from agent_search_gateway.providers.http import HttpExecutor
    from agent_search_gateway.providers.native.unpaywall.doi import UnpaywallResolver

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
