import asyncio
import json
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from agent_search_gateway.academic.aggregator import PaperAggregator
from agent_search_gateway.contracts.execution import (
    AgentInvocation,
    ChatMessage,
    LLMInvocation,
    NativeAdapters,
)
from agent_search_gateway.contracts.inputs import BoundSearch, require_terms
from agent_search_gateway.contracts.options import OperationPolicy, PreparedOptions
from agent_search_gateway.contracts.results import KeywordSearchHit, OAResolution, PaperSearchHit
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.llm.stages import LLMStages
from agent_search_gateway.models import SearchEntry, SearchRequest
from agent_search_gateway.observability import SecretValue, log_event
from agent_search_gateway.orchestrators import search
from agent_search_gateway.orchestrators.search_plan import (
    AcademicCall,
    AgentCall,
    LLMCall,
    SearchKey,
    WebCall,
    build_catalog,
    prepare_calls,
    prepare_plan,
)
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.llm.openai_chat import OpenAIChatCompletionsClient
from agent_search_gateway.providers.native.pooled import PooledAcademicProvider, PooledWebProvider
from agent_search_gateway.storage.result_writer import ResultWriter
from agent_search_gateway.storage.url_store import URLRecord, URLStatus, URLStore
from agent_search_gateway.url_normalization import normalize_url
from tests.support.controlled import ControlledProvider
from tests.support.fakes import FakeAcademicSearchProvider, FakeKeywordSearchProvider
from tests.support.llm_stages import make_llm_stages, pooled_test_llm

_PAPER = (
    "## Paper\nTitle: Generated paper\nAuthors: A\nAbstract: Research\nDOI:\narXiv:\n"
    "Published:\nUpdated:\nURL: https://a.test/paper\nPDF:\nVenue:\nTopics:\n"
    "Citations:\nOpen Access: unknown\nOA Status:\nLicense:"
)
_WEB = "## Result\nURL: https://a.test/web\nAbstract: Page"


@pytest.mark.parametrize("valid_paper", [True, False], ids=["paper", "wrong-format"])
async def test_generated_academic_uses_its_own_model_and_never_falls_back_to_web(
    tmp_path: Path, valid_paper: bool, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG", logger=search.__name__)
    web = LLMInvocation("custom", "pages", {"temperature": 0.5})
    academic = LLMInvocation("custom", "papers", {"temperature": 0})
    sent: list[dict[str, object]] = []
    finished: list[str] = []
    paper_returned = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append(body)
        if body["model"] == "pages":
            await paper_returned.wait()
            content = _WEB
        else:
            paper_returned.set()
            content = _PAPER if valid_paper else _WEB.replace("/web", "/wrong")
        finished.append(body["model"])
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    retry = RetryPolicy(2, 0.01, 0.02, 1.0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = OpenAIChatCompletionsClient(
            name="custom",
            api_url="https://llm.test",
            secret=SecretValue("test"),
            executor=HttpExecutor(http, retry, provider_name="custom"),
            retry_policy=retry,
        )
        stages = make_llm_stages(
            {"custom": pooled_test_llm(client)},
            judge=web,
            safety=web,
            content_clean=web,
            focus_summary=web,
        )
        coordinator = search.SearchOrchestrator(
            keyword_providers=(),
            llm_invocations=(web,),
            academic_llm_invocations=(academic,),
            llm_protocols={"custom": ("openai", "chat_completions")},
            stages=stages,
            store=URLStore(),
            result_writer=ResultWriter(tmp_path),
        )
        async with asyncio.timeout(3):
            path = await coordinator.search(SearchRequest(question="topic"), request_id="bb000001")

    assert finished == ["papers", "pages"]
    outcomes = {event["interface"]: event for event in _terminal_events(caplog)}
    assert outcomes["web"]["outcome"] == "success"
    if valid_paper:
        assert outcomes["academic"]["outcome"] == "success"
    else:
        assert outcomes["academic"]["outcome"] == "failure"
        assert outcomes["academic"]["reason"] == "invalid_markdown"
    assert [(body["model"], body["temperature"]) for body in sent] == [
        ("pages", 0.5),
        ("papers", 0),
    ]
    for body, heading in zip(sent, ("## Result", "## Paper"), strict=True):
        system, user = cast(list[dict[str, str]], body["messages"])
        assert heading in system["content"]
        assert user == {"role": "user", "content": "topic"}
    rows = [json.loads(line) for line in Path(path).read_text().splitlines()]
    assert rows[0] == {"type": "web", "url": "https://a.test/web", "abstract": "Page"}
    if valid_paper:
        assert len(rows) == 2 and rows[1]["type"] == "paper"
        assert rows[1]["sources"] == ["llm:custom"]
    else:
        assert len(rows) == 1


def test_missing_inputs_precede_selection_and_options() -> None:
    with pytest.raises(InputFailure) as exc:
        prepare_calls(SearchRequest(providers={"unknown": (SearchEntry(),)}))
    assert exc.value.code == ErrorCode.EMPTY_QUERY


def test_generated_defaults_and_overrides_are_isolated_in_declaration_order() -> None:
    web = LLMInvocation("custom", "web-model", {"nested": {"keep": "page", "replace": [1, 2]}})
    academic = LLMInvocation("custom", "paper-model", {"nested": {"keep": "paper", "replace": [3]}})
    catalog = build_catalog(
        provider_order=("agent", "native", "custom"),
        web_providers=(FakeKeywordSearchProvider("native", []),),
        llm_invocations=(web,),
        academic_llm_invocations=(academic,),
        llm_protocols={"custom": ("openai", "responses")},
        agent_invocations=(AgentInvocation("agent", "agent-web"),),
        academic_agent_invocations=(AgentInvocation("agent", "agent-paper"),),
    )
    override: dict[str, object] = {"nested": {"replace": [False, 0, None]}}
    request = SearchRequest(
        question="Q",
        keywords=("K",),
        providers={
            "custom": (SearchEntry(model="local", extra_body=override), SearchEntry()),
            "agent": (SearchEntry(model="one", interface="academic"), SearchEntry()),
        },
        include_others=True,
    )
    calls = prepare_plan(request, catalog).require_calls()
    assert [(call.key.provider, call.key.interface, call.ordinal) for call in calls] == [
        ("agent", "academic", 0),
        ("agent", "web", 1),
        ("agent", "academic", 1),
        ("native", "web", 0),
        ("custom", "web", 0),
        ("custom", "academic", 0),
        ("custom", "web", 1),
        ("custom", "academic", 1),
    ]
    agents = [call.invocation.model for call in calls if isinstance(call, AgentCall)]
    assert agents == ["one", "agent-web", "agent-paper"]
    llms = [call.invocation for call in calls if isinstance(call, LLMCall)]
    assert [item.model for item in llms] == ["local", "local", "web-model", "paper-model"]
    for item, label in zip(llms[:2], ("page", "paper"), strict=True):
        assert item.extra_body == {"nested": {"keep": label, "replace": [False, 0, None]}}
    cast(dict[str, object], llms[0].extra_body["nested"]).clear()
    assert llms[1].extra_body == {"nested": {"keep": "paper", "replace": [False, 0, None]}}
    assert override == {"nested": {"replace": [False, 0, None]}}
    assert [item.extra_body for item in llms[2:]] == [web.extra_body, academic.extra_body]
    assert web.extra_body == {"nested": {"keep": "page", "replace": [1, 2]}}
    fresh = prepare_plan(SearchRequest(question="next"), catalog).require_calls()
    assert [call.invocation.extra_body for call in fresh if isinstance(call, LLMCall)] == [
        web.extra_body,
        academic.extra_body,
    ]


async def test_agent_dispatch_and_preflight_share_question_only_inputs(tmp_path: Path) -> None:
    calls: list[tuple[str | None, Sequence[ChatMessage]]] = []

    async def run(model: str | None, messages: Sequence[ChatMessage]) -> str:
        calls.append((model, messages))
        return _PAPER if model == "papers" else _WEB

    fallback = LLMInvocation("custom", "fetch")
    stages = make_llm_stages(
        {},
        judge=fallback,
        safety=fallback,
        content_clean=fallback,
        focus_summary=fallback,
        agent_runners={"antigravity": run},
    )
    coordinator = search.SearchOrchestrator(
        keyword_providers=(),
        agent_invocations=(AgentInvocation("antigravity", "pages"),),
        academic_agent_invocations=(AgentInvocation("antigravity", "papers"),),
        llm_invocations=(LLMInvocation("custom", "pages"),),
        academic_llm_invocations=(LLMInvocation("custom", "papers"),),
        llm_protocols={"custom": ("openai", "responses")},
        stages=stages,
        store=URLStore(),
        result_writer=ResultWriter(tmp_path),
    )
    with pytest.raises(ExecutionFailure) as skipped:
        await coordinator.search(SearchRequest(keywords=("terms",)), request_id="aa000001")
    assert skipped.value.code == ErrorCode.NO_SEARCH_PROVIDERS
    for name, invalid in (
        ("antigravity", SearchEntry(model="--flag")),
        ("antigravity", SearchEntry(interface="academic", extra_body={})),
        ("custom", SearchEntry(interface="academic", extra_body={"input": "protected"})),
    ):
        request = SearchRequest(keywords=("terms",), providers={name: (SearchEntry(), invalid)})
        with pytest.raises(InputFailure) as exc:
            await coordinator.search(request, request_id="aa000002")
        assert exc.value.code == ErrorCode.BAD_REQUEST
    assert not calls and not list(tmp_path.iterdir())

    request = SearchRequest(question="topic", providers={"antigravity": (SearchEntry(),)})
    path = await coordinator.search(request, request_id="aa000003")
    assert [model for model, _ in calls] == ["pages", "papers"]
    assert "## Result" in calls[0][1][0]["content"]
    assert "## Paper" in calls[1][1][0]["content"]
    web, paper = [json.loads(line) for line in Path(path).read_text().splitlines()]
    assert web["type"] == "web"
    assert paper["type"] == "paper" and paper["sources"] == ["agent:antigravity"]


async def test_ineligible_academic_override_blocks_every_dispatch(tmp_path: Path) -> None:
    # Only the Web sibling can accept this field. Academic also requires missing terms.
    web = FakeKeywordSearchProvider("dual", [])
    academic = FakeAcademicSearchProvider("dual", [])
    adapters = NativeAdapters(web=web, academic=academic)
    pool = CredentialPool("native", "dual", [CredentialMember(adapters, None) for _ in range(2)])
    pages = PooledWebProvider(pool, policies={"search": OperationPolicy()})
    papers = PooledAcademicProvider(
        pool,
        policies={"search": OperationPolicy(protected=(("web_only",),))},
        bind_search=require_terms,
    )
    stages = Mock(spec=LLMStages)
    coordinator = search.SearchOrchestrator(
        provider_order=("agent", "custom", "dual"),
        keyword_providers=(pages,),
        academic_providers=(papers,),
        agent_invocations=(AgentInvocation("agent"),),
        llm_invocations=(LLMInvocation("custom", "model"),),
        llm_protocols={"custom": ("openai", "responses")},
        stages=stages,
        store=URLStore(),
        result_writer=ResultWriter(tmp_path),
    )
    request = SearchRequest(
        question="topic",
        providers={"dual": (SearchEntry(), SearchEntry(extra_body={"web_only": False}))},
        include_others=True,
    )
    with pytest.raises(InputFailure) as exc:
        await coordinator.search(request, request_id="aa000004")
    assert exc.value.code == ErrorCode.BAD_REQUEST
    assert pool._cursor == 0 and not web.calls and not academic.calls
    assert not stages.mock_calls and not list(tmp_path.iterdir())


@pytest.fixture
def store() -> URLStore:
    return URLStore()


@pytest.fixture
def stages() -> Mock:
    return Mock(spec=LLMStages)


@pytest.fixture
def orchestrator(store: URLStore, stages: Mock) -> search.SearchOrchestrator:
    return search.SearchOrchestrator(
        keyword_providers=(),
        llm_invocations=(),
        stages=stages,
        store=store,
        result_writer=Mock(spec=ResultWriter),
    )


async def test_invalid_web_batch_cannot_admit_an_earlier_valid_body(
    orchestrator: search.SearchOrchestrator, store: URLStore, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG", logger=search.__name__)
    first = KeywordSearchHit("https://a.test/first", snippet="First", raw_content="private body")
    second = KeywordSearchHit("https://b.test/second", snippet="Second")
    broken = FakeKeywordSearchProvider("a", [first, cast(KeywordSearchHit, object()), second])
    healthy = FakeKeywordSearchProvider("b", [second])
    binding = BoundSearch("query", None)
    bad = WebCall(SearchKey("a", "web"), 3, broken, binding)
    good = WebCall(SearchKey("b", "web"), 0, healthy, binding)

    assert callable(getattr(orchestrator, "_run_call", None))
    failed = await orchestrator._run_call(bad)
    completed = await orchestrator._run_call(good)

    assert failed == search.CallFailure(bad.key, 3, "execution_failure")
    assert isinstance(completed, search.WebBatch)
    assert (completed.key, completed.ordinal) == (good.key, 0)
    assert [(hit.url, hit.abstract) for hit in completed.hits] == [(second.url, "Second")]
    assert broken.calls == healthy.calls == ["query"]
    assert store.get(normalize_url(first.url)) is None
    assert store.get(normalize_url(second.url)) is None
    summaries = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_candidates_summary"
    ]
    assert summaries[0]["accepted"] == summaries[0]["unprocessed"] == 1
    assert summaries[0]["rejection_counts"] == {"invalid_record": 1}
    assert "private body" not in repr([vars(record) for record in caplog.records])


async def test_academic_batch_preserves_paper_fields_and_prepared_binding(
    orchestrator: search.SearchOrchestrator, store: URLStore
) -> None:
    paper = PaperSearchHit("db", "id", "private title", doi="10.1234/id", url="https://a.test/")
    provider = FakeAcademicSearchProvider("db", [paper])
    options = PreparedOptions({"size": 3}, private=True)
    call = AcademicCall(SearchKey("db", "academic"), 2, provider, BoundSearch("terms", options))
    batch = await orchestrator._run_call(call)
    assert batch == search.PaperBatch(call.key, 2, (paper,))
    assert "private title" not in repr(batch)
    assert provider.calls == ["terms"]
    assert provider.options_calls == [options]
    assert store.get(normalize_url(paper.url)) is None


@pytest.mark.parametrize(
    "result",
    [
        pytest.param((), id="tuple"),
        pytest.param([object()], id="wrong-type"),
        pytest.param([KeywordSearchHit("bad", title="title")], id="invalid-url"),
        pytest.param([KeywordSearchHit("https://a.test/", snippet=cast(str, 1))], id="bad-field"),
    ],
)
async def test_web_rejects_invalid_results(
    orchestrator: search.SearchOrchestrator, result: object
) -> None:
    provider = Mock(search=AsyncMock(return_value=result))
    provider.name = "web"
    call = WebCall(SearchKey("web", "web"), 0, provider, BoundSearch("q", None))
    failed = await orchestrator._run_call(call)
    assert failed == search.CallFailure(call.key, 0, "execution_failure")


@pytest.mark.parametrize(
    "result",
    [
        pytest.param((), id="tuple"),
        pytest.param([PaperSearchHit("db", "1", "one"), object()], id="wrong-type"),
    ],
)
async def test_academic_rejects_invalid_results(
    orchestrator: search.SearchOrchestrator, result: object
) -> None:
    provider = Mock(search=AsyncMock(return_value=result))
    provider.name = "db"
    call = AcademicCall(SearchKey("db", "academic"), 0, provider, BoundSearch("q", None))
    failed = await orchestrator._run_call(call)
    assert failed == search.CallFailure(call.key, 0, "execution_failure")


async def test_native_staging_keeps_usable_metadata_and_same_hit_bodies(
    orchestrator: search.SearchOrchestrator,
) -> None:
    opaque = "https://google.com/goto?url=CAESaa_ab"
    provider = FakeKeywordSearchProvider(
        "web",
        [
            KeywordSearchHit("https://google.com/goto?url=bad", snippet="reject"),
            KeywordSearchHit("no URL"),
            KeywordSearchHit(opaque, " title ", " ", " ", "\ud800"),
            KeywordSearchHit(
                "https://google.com/goto?url=https%3A%2F%2Fa.test%2F", "t", " s ", "raw", "clean"
            ),
        ],
    )
    options = PreparedOptions({"size": 2}, private=True)
    call = WebCall(SearchKey("web", "web"), 1, provider, BoundSearch("terms", options))
    batch = await orchestrator._run_call(call)
    assert isinstance(batch, search.WebBatch)
    assert [(hit.url, hit.abstract, hit.raw_content, hit.content) for hit in batch.hits] == [
        (opaque, "title", "", ""),
        ("https://a.test/", "s", "raw", "clean"),
    ]
    assert provider.options_calls == [options]
    assert "clean" not in repr((batch, batch.hits))


async def test_provider_failure_is_local_but_staging_defects_and_cancellation_propagate(
    orchestrator: search.SearchOrchestrator, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = Mock(search=AsyncMock(side_effect=RuntimeError("private message")))
    provider.name = "web"
    call = WebCall(SearchKey("web", "web"), 0, provider, BoundSearch("q", None))
    failed = await orchestrator._run_call(call)
    assert failed == search.CallFailure(call.key, 0, "execution_failure")
    provider.search.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await orchestrator._run_call(call)

    provider.search.side_effect = None
    provider.search.return_value = [KeywordSearchHit("https://a.test/", snippet="ok")]
    monkeypatch.setattr(orchestrator, "_stage_keyword_hit", Mock(side_effect=RuntimeError("bug")))
    with pytest.raises(RuntimeError, match="bug"):
        await orchestrator._run_call(call)


_MODELS: list[LLMCall | AgentCall] = [
    LLMCall(SearchKey("llm", "web"), 4, LLMInvocation("llm", "secret", model_supplied=True), "q"),
    AgentCall(
        SearchKey("agent", "web"),
        4,
        AgentInvocation("agent", "secret", model_supplied=True),
        "q",
    ),
]


@pytest.mark.parametrize("call", _MODELS, ids=["llm", "agent"])
async def test_model_results_are_bodyless_web_hits_without_api_redirect_rewriting(
    orchestrator: search.SearchOrchestrator,
    stages: Mock,
    call: LLMCall | AgentCall,
    caplog: pytest.LogCaptureFixture,
    store: URLStore,
) -> None:
    caplog.set_level("DEBUG", logger=search.__name__)
    doi = "https://doi.org/10.1234/id"
    wrapper = "https://google.com/goto?url=https%3A%2F%2Fa.test%2F"
    generate = (
        stages.llm_search_markdown if isinstance(call, LLMCall) else stages.agent_search_markdown
    )
    generate.return_value = (
        f"## Result\nURL: {doi}\nAbstract: A\n## Result\nURL: {wrapper}\nAbstract: B"
    )
    batch = await orchestrator._run_call(call)
    assert isinstance(batch, search.WebBatch)
    assert (batch.key, batch.ordinal) == (call.key, 4)
    assert [(hit.url, hit.abstract, hit.raw_content, hit.content) for hit in batch.hits] == [
        (doi, "A", "", ""),
        (wrapper, "B", "", ""),
    ]
    assert store.get(normalize_url(doi)) is store.get(normalize_url(wrapper)) is None
    generate.assert_awaited_once_with(call.invocation, "q", "web")
    assert len(stages.mock_calls) == 1
    assert "secret" not in repr([vars(record) for record in caplog.records])


@pytest.mark.parametrize("call", _MODELS, ids=["llm", "agent"])
async def test_model_empty_success_and_malformed_batches_are_distinct(
    orchestrator: search.SearchOrchestrator, stages: Mock, call: LLMCall | AgentCall
) -> None:
    generate = (
        stages.llm_search_markdown if isinstance(call, LLMCall) else stages.agent_search_markdown
    )
    generate.return_value = "## Result\nURL: https://a.test/\nAbstract: "
    assert await orchestrator._run_call(call) == search.WebBatch(call.key, 4, ())
    invalid = search.CallFailure(call.key, 4, "invalid_markdown")
    generate.return_value = "no heading"
    assert await orchestrator._run_call(call) == invalid
    generate.return_value = "## Result\nURL: https://a.test/\nAbstract: A\n## Result\nURL: missing"
    assert await orchestrator._run_call(call) == invalid


@pytest.mark.parametrize("call", _MODELS, ids=["llm", "agent"])
async def test_model_failure_only_retains_safe_reason_and_diagnostics(
    orchestrator: search.SearchOrchestrator,
    stages: Mock,
    call: LLMCall | AgentCall,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("DEBUG", logger=search.__name__)
    generate = (
        stages.llm_search_markdown if isinstance(call, LLMCall) else stages.agent_search_markdown
    )
    generate.side_effect = ExecutionFailure(
        ErrorCode.LLM_STAGE_FAILED,
        "secret",
        reason="timeout",
        diagnostics={"status": 408, "upstream_message": "secret"},
    )
    failed = await orchestrator._run_call(call)
    assert failed == search.CallFailure(call.key, 4, "timeout")
    fields = [vars(record)["gateway_fields"] for record in caplog.records]
    assert fields[-1]["status"] == 408
    assert fields[-1]["model"] == "-"
    assert "secret" not in repr((failed, [vars(record) for record in caplog.records]))
    generate.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await orchestrator._run_call(call)


def _terminal_events(caplog: pytest.LogCaptureFixture) -> list[dict[str, object]]:
    return [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "search_call_finished"
    ]


async def test_late_unique_source_blocks_publication_until_settled(
    stages: Mock, store: URLStore, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG", logger=search.__name__)
    writer = Mock(spec=ResultWriter)
    resolver = Mock()
    orchestrator = search.SearchOrchestrator(
        keyword_providers=(),
        llm_invocations=(),
        stages=stages,
        store=store,
        result_writer=writer,
        paper_resolver=resolver,
    )
    assert callable(getattr(orchestrator, "_collect_calls", None))
    slow, empty, failed, fast = (ControlledProvider() for _ in range(4))
    late = KeywordSearchHit("https://late.test/", snippet="unique")

    async def web(query: str) -> list[KeywordSearchHit]:
        return await slow.run([late])

    async def academic(query: str) -> list[PaperSearchHit]:
        return await empty.run([])

    async def llm(invocation: LLMInvocation, question: str, interface: str) -> str:
        await failed.run(None)
        raise ExecutionFailure(ErrorCode.LLM_STAGE_FAILED, "private", reason="timeout")

    async def agent(invocation: AgentInvocation, question: str, interface: str) -> str:
        return await fast.run("## Result\nURL: https://fast.test/\nAbstract: fast")

    stages.llm_search_markdown.side_effect = llm
    stages.agent_search_markdown.side_effect = agent
    native, papers = Mock(search=web), Mock(search=academic)
    native.name = papers.name = "shared"
    binding = BoundSearch("q", None)
    calls = (
        WebCall(SearchKey("shared", "web"), 0, native, binding),
        AcademicCall(SearchKey("shared", "academic"), 1, papers, binding),
        *_MODELS,
    )
    async with asyncio.timeout(3):
        pending = asyncio.create_task(orchestrator._collect_calls(calls))
        await asyncio.gather(*(gate.entered.wait() for gate in (slow, empty, failed, fast)))
        for gate in (fast, empty, failed):
            gate.release.set()
            await asyncio.sleep(0)
            assert gate.active == 0
        assert not pending.done()
        assert not writer.mock_calls and not resolver.mock_calls
        assert store.get(normalize_url("https://fast.test/")) is None
        slow.release.set()
        batches = await pending

    assert [(batch.key.provider, batch.key.interface, batch.ordinal) for batch in batches] == [
        ("shared", "web", 0),
        ("shared", "academic", 1),
        ("agent", "web", 4),
    ]
    assert [[hit.url for hit in batch.hits] for batch in batches] == [
        [late.url],
        [],
        ["https://fast.test/"],
    ]
    assert [
        (
            event["provider"],
            event["interface"],
            event["ordinal"],
            event["outcome"],
            event.get("reason"),
        )
        for event in _terminal_events(caplog)
    ] == [
        ("agent", "web", 4, "success", None),
        ("shared", "academic", 1, "empty", None),
        ("llm", "web", 4, "failure", "timeout"),
        ("shared", "web", 0, "success", None),
    ]
    assert "secret" not in repr([vars(record) for record in caplog.records])


async def test_only_eligible_batches_count_as_completed(
    orchestrator: search.SearchOrchestrator, stages: Mock
) -> None:
    malformed = FakeKeywordSearchProvider("bad", [cast(KeywordSearchHit, object())])
    failed = Mock(search=AsyncMock(side_effect=RuntimeError("private failure")))
    failed.name = "failed"
    calls = prepare_calls(
        SearchRequest(keywords=("q",)),
        web_providers=(malformed, failed),
        agent_invocations=(AgentInvocation("agent", "model"),),
    )
    assert len(calls) == 2
    with pytest.raises(ExecutionFailure) as exc:
        await orchestrator._collect_calls(calls)
    assert exc.value.code == ErrorCode.ALL_PROVIDERS_FAILED
    assert not stages.mock_calls

    empty = FakeKeywordSearchProvider("empty", [])
    key = SearchKey("empty", "web")
    batches = await orchestrator._collect_calls(
        (WebCall(key, 0, empty, BoundSearch("q", None)), *calls)
    )
    assert batches == (search.WebBatch(key, 0, ()),)
    assert malformed.calls == ["q", "q"]
    assert failed.search.await_count == 2


@pytest.mark.parametrize("defect", [False, True], ids=["cancel", "coordinator"])
async def test_collector_drains_once_and_preserves_original_exit(
    orchestrator: search.SearchOrchestrator,
    stages: Mock,
    monkeypatch: pytest.MonkeyPatch,
    defect: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("DEBUG", logger=search.__name__)
    running = asyncio.Event()
    cleanup = ControlledProvider()
    cleaned = asyncio.Event()

    async def agent(invocation: AgentInvocation, question: str, interface: str) -> str:
        running.set()
        try:
            await asyncio.Event().wait()
            raise AssertionError
        finally:
            await cleanup.run(None)
            cleaned.set()

    stages.agent_search_markdown.side_effect = agent
    stages.llm_search_markdown.return_value = "## Result\nURL: https://fast.test/\nAbstract: fast"
    calls = list(_MODELS)
    if defect:
        # Fail in staging, outside the provider exception boundary.
        monkeypatch.setattr(
            "agent_search_gateway.search.execution.parse_search_markdown",
            Mock(side_effect=RuntimeError("bug")),
        )
    owner = asyncio.create_task(orchestrator._collect_calls(calls))
    async with asyncio.timeout(3):
        await running.wait()
        if not defect:
            owner.cancel("first")
        await cleanup.entered.wait()
        owner.cancel("second")
        await asyncio.sleep(0)
        assert not owner.done()
        cleanup.release.set()
        if defect:
            with pytest.raises(RuntimeError, match="bug"):
                await owner
        else:
            with pytest.raises(asyncio.CancelledError, match="first"):
                await owner
    assert cleaned.is_set()
    assert cleanup.calls == 1
    assert [(event["provider"], event["outcome"]) for event in _terminal_events(caplog)] == [
        ("llm", "failure" if defect else "success"),
        ("agent", "cancelled"),
    ]


async def test_collector_waits_for_last_malformed_batch_after_two_successes(
    orchestrator: search.SearchOrchestrator, store: URLStore
) -> None:
    malformed, first, last = ControlledProvider(), ControlledProvider(), ControlledProvider()
    hit = KeywordSearchHit("https://bad.test/", snippet="ignored", content="ignored")

    async def web(query: str) -> list[KeywordSearchHit]:
        if query == "bad":
            return await malformed.run([hit, cast(KeywordSearchHit, object())])
        source = first if query == "first" else last
        return await source.run([KeywordSearchHit(f"https://{query}.test/", snippet=query)])

    provider = Mock(search=web)
    provider.name = "web"
    key = SearchKey("web", "web")
    calls = tuple(
        WebCall(key, ordinal, provider, BoundSearch(query, None))
        for ordinal, query in enumerate(("bad", "first", "last"))
    )
    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        owner = group.create_task(orchestrator._collect_calls(calls))
        await asyncio.gather(*(hold.entered.wait() for hold in (first, last, malformed)))
        for hold in (last, first):
            hold.release.set()
            await asyncio.sleep(0)
            assert not owner.done()
        malformed.release.set()
    assert [(batch.ordinal, batch.hits[0].url) for batch in owner.result()] == [
        (1, "https://first.test/"),
        (2, "https://last.test/"),
    ]
    assert store.get(normalize_url(hit.url)) is None


async def test_partial_scheduling_failure_drains_even_unstarted_calls(
    orchestrator: search.SearchOrchestrator,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    stages: Mock,
) -> None:
    caplog.set_level("DEBUG", logger=search.__name__)
    first = orchestrator._run_call(_MODELS[0])
    monkeypatch.setattr(
        orchestrator, "_run_call", Mock(side_effect=[first, RuntimeError("schedule")])
    )
    with pytest.raises(RuntimeError, match="schedule"):
        await orchestrator._collect_calls(_MODELS)
    assert not stages.mock_calls
    (event,) = _terminal_events(caplog)
    assert (event["provider"], event["ordinal"], event["outcome"]) == ("llm", 4, "cancelled")


async def test_invocation_identity_overrides_nested_fields_and_resets(
    orchestrator: search.SearchOrchestrator, stages: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    logger = logging.getLogger(search.__name__)
    caplog.set_level("DEBUG", logger=logger.name)

    async def nested() -> None:
        log_event(
            logger,
            logging.DEBUG,
            "attempt",
            interface="spoof",
            provider="secret",
            ordinal=999,
            branch="web",
            attempt=2,
        )

    async def model(
        invocation: LLMInvocation | AgentInvocation, question: str, interface: str
    ) -> str:
        await asyncio.create_task(nested())
        return "## Result\nURL: https://ok.test/\nAbstract: ok"

    stages.llm_search_markdown.side_effect = model
    stages.agent_search_markdown.side_effect = model
    await orchestrator._collect_calls(_MODELS)
    log_event(logger, logging.DEBUG, "followup")
    fields = [vars(record)["gateway_fields"] for record in caplog.records]
    assert fields.pop() == {}
    assert {entry["provider"] for entry in fields} == {"llm", "agent"}
    assert all((entry["interface"], entry["ordinal"]) == ("web", 4) for entry in fields)
    attempts = [entry for entry in fields if "attempt" in entry]
    assert [(entry["branch"], entry["attempt"]) for entry in attempts] == [
        ("web", 2),
        ("web", 2),
    ]
    assert "secret" not in repr([vars(record) for record in caplog.records])


async def test_suppressed_web_landing_keeps_late_body_and_paper_metadata(
    tmp_path: Path, store: URLStore, stages: Mock
) -> None:
    landing = normalize_url("https://example.org/paper")
    pdf = normalize_url("https://example.org/direct.pdf")
    alternate = normalize_url("https://example.org/alternate")
    first = KeywordSearchHit("https://EXAMPLE.org/paper", snippet="first")
    later = KeywordSearchHit(landing, snippet="later", raw_content="raw", content="clean")
    primary = PaperSearchHit(
        "openalex",
        "W44",
        "Primary",
        abstract="Academic",
        doi="https://doi.org/10.1000/PAPER",
        url=landing,
        pdf_url=pdf,
    )
    secondary = PaperSearchHit(
        "core", "core-44", "Secondary", doi="10.1000/paper", url=alternate, venue="Journal"
    )
    resolver = Mock(
        resolve=AsyncMock(return_value=OAResolution(alternate, alternate, True, "gold"))
    )
    assert callable(getattr(search.SearchOrchestrator, "search", None))
    coordinator = search.SearchOrchestrator(
        keyword_providers=(
            FakeKeywordSearchProvider("first", [first]),
            FakeKeywordSearchProvider("later", [later]),
        ),
        academic_providers=(
            FakeAcademicSearchProvider("openalex", [primary]),
            FakeAcademicSearchProvider("core", [secondary]),
        ),
        llm_invocations=(),
        stages=stages,
        store=store,
        result_writer=ResultWriter(tmp_path),
        paper_resolver=resolver,
    )

    path = await coordinator.search(SearchRequest(keywords=("q",)), request_id="123456ab")

    assert path == str(tmp_path / "search-123456ab.jsonl")
    assert list(tmp_path.iterdir()) == [Path(path)]
    assert json.loads(Path(path).read_text()) == {
        "type": "paper",
        "title": "Primary",
        "authors": [],
        "abstract": "Academic",
        "identifiers": {
            "doi": "10.1000/paper",
            "arxiv_id": "",
            "semantic_scholar_id": "",
            "openalex_id": "W44",
            "dblp_key": "",
            "core_id": "core-44",
        },
        "published_date": None,
        "updated_date": None,
        "url": landing,
        "pdf_url": pdf,
        "venue": "Journal",
        "topics": [],
        "citation_counts": {},
        "is_open_access": True,
        "oa_status": "gold",
        "license": "",
        "sources": ["openalex", "core"],
    }
    resolver.resolve.assert_awaited_once_with("10.1000/paper")
    assert store.get(landing) == URLRecord(landing, "raw", "clean", "first", URLStatus.NEED_JUDGE)
    assert store.get(pdf) is None
    assert store.get(alternate) is None


@pytest.mark.parametrize("all_skipped", [True, False], ids=["all", "some"])
async def test_input_incompatible_calls_have_private_safe_diagnostics(
    store: URLStore, stages: Mock, caplog: pytest.LogCaptureFixture, all_skipped: bool
) -> None:
    caplog.set_level("DEBUG", logger=search.__name__)
    writer = Mock(spec=ResultWriter)
    web = FakeKeywordSearchProvider("eligible", [])
    coordinator = search.SearchOrchestrator(
        keyword_providers=(web,),
        llm_invocations=(LLMInvocation("llm", "default"),),
        llm_protocols={"llm": ("openai", "responses")},
        agent_invocations=(AgentInvocation("agent", "default"),),
        stages=stages,
        store=store,
        result_writer=writer,
    )
    request = SearchRequest(
        keywords=("private-term",),
        providers={
            name: (
                SearchEntry(interface="web"),
                SearchEntry(model="private-model", interface="web"),
            )
            for name in ("llm", "agent")
        },
        include_others=not all_skipped,
    )

    if all_skipped:
        with pytest.raises(ExecutionFailure) as exc:
            await coordinator.search(request, request_id="123456ab")
        assert exc.value.code == ErrorCode.NO_SEARCH_PROVIDERS
        assert not writer.mock_calls and not web.calls and not _terminal_events(caplog)
    else:
        await coordinator.search(request, request_id="123456ab")
        writer.write_mixed_results.assert_called_once_with([], [], request_id="123456ab")
        assert web.calls == ["private-term"]
        assert [event["outcome"] for event in _terminal_events(caplog)] == ["empty"]

    skipped = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "search_call_skipped"
    ]
    assert skipped == [
        {"provider": provider, "interface": "web", "ordinal": index, "reason": "input_incompatible"}
        for provider in ("llm", "agent")
        for index in (0, 1)
    ]
    assert not stages.mock_calls
    assert "private-" not in repr([vars(record) for record in caplog.records])


async def test_only_published_landings_suppress_web_rows_and_papers_stay_distinct(
    tmp_path: Path, store: URLStore, stages: Mock
) -> None:
    landing, pdf, alternate, rejected, other = (
        normalize_url(f"https://example.org/{name}")
        for name in ("paper", "pdf", "alternate", "invalid", "other")
    )
    store.admit(pdf, "committed")
    native = FakeKeywordSearchProvider(
        "web", [KeywordSearchHit(url, title="Same") for url in (landing, pdf, rejected)]
    )
    papers = FakeAcademicSearchProvider(
        "openalex",
        [
            PaperSearchHit("openalex", "W1", "Same", doi="10.1000/a", url=landing, pdf_url=pdf),
            PaperSearchHit("openalex", "W2", "Same", doi="10.1000/b", url=landing),
            PaperSearchHit("openalex", "W3", " ", url=rejected),
            PaperSearchHit("openalex", "W4", "Title only", url=other),
        ],
    )
    secondary = FakeAcademicSearchProvider(
        "core", [PaperSearchHit("core", "c", "Same", doi="10.1000/a", url=alternate)]
    )
    stages.llm_search_markdown.return_value = (
        f"## Result\nURL: {landing}\nAbstract: hidden\n## Result\nURL: {alternate}\nAbstract: Same"
    )
    stages.agent_search_markdown.return_value = (
        f"## Result\nURL: {alternate}\nAbstract: duplicate\n"
        "## Result\nURL: https://example.org/agent\nAbstract: Same"
    )
    coordinator = search.SearchOrchestrator(
        keyword_providers=(native,),
        academic_providers=(papers, secondary),
        llm_invocations=(LLMInvocation("model", "default"),),
        llm_protocols={"model": ("openai", "responses")},
        agent_invocations=(AgentInvocation("agent"),),
        stages=stages,
        store=store,
        result_writer=ResultWriter(tmp_path),
    )

    path = await coordinator.search(SearchRequest(question="q"), request_id="123456ab")

    rows = [json.loads(line) for line in Path(path).read_text().splitlines()]
    assert rows[:4] == [
        {"type": "web", "url": pdf, "abstract": "committed"},
        {"type": "web", "url": rejected, "abstract": "Same"},
        {"type": "web", "url": alternate, "abstract": "Same"},
        {"type": "web", "url": "https://example.org/agent", "abstract": "Same"},
    ]
    assert [(row["type"], row["url"], row["identifiers"]["doi"]) for row in rows[4:]] == [
        ("paper", landing, "10.1000/a"),
        ("paper", landing, "10.1000/b"),
        ("paper", other, ""),
    ]
    assert store.get(other) == URLRecord(other, abstract="Title only")


@pytest.mark.parametrize("failure", ["aggregate", "serialize", "collision"])
async def test_late_failure_preserves_admissions_and_never_publishes_partial_rows(
    tmp_path: Path, store: URLStore, stages: Mock, failure: str
) -> None:
    web = normalize_url("https://example.org/web")
    landing = normalize_url("https://example.org/paper")
    hit = KeywordSearchHit(web, snippet="first", content="body")
    paper = PaperSearchHit("core", "1", "Title", doi="10.1000/a", url=landing)
    resolver = Mock(resolve=AsyncMock(return_value=None))
    aggregator = PaperAggregator(("core",))
    result = tmp_path / "search-123456ab.jsonl"
    if failure == "aggregate":
        aggregator = Mock(aggregate=Mock(side_effect=RuntimeError("broken")))
    elif failure == "serialize":
        hit = KeywordSearchHit(web, snippet="first\ud800", content="body")
    elif failure == "collision":
        result.write_text("existing")
    coordinator = search.SearchOrchestrator(
        keyword_providers=(FakeKeywordSearchProvider("web", [hit]),),
        academic_providers=(FakeAcademicSearchProvider("core", [paper]),),
        llm_invocations=(),
        stages=stages,
        store=store,
        result_writer=ResultWriter(tmp_path),
        paper_resolver=resolver,
        paper_aggregator=aggregator,
    )
    errors = {
        "aggregate": RuntimeError,
        "serialize": UnicodeEncodeError,
        "collision": FileExistsError,
    }
    with pytest.raises(errors[failure]):
        await coordinator.search(SearchRequest(keywords=("q",)), request_id="123456ab")

    assert store.get(web) == URLRecord(
        web, content="body", abstract=hit.snippet, status=URLStatus.NEED_JUDGE
    )
    if failure == "aggregate":
        assert store.get(landing) is None
    else:
        assert store.get(landing) == URLRecord(landing, abstract="Title")
    if failure == "collision":
        assert result.read_text() == "existing"
    else:
        assert not list(tmp_path.iterdir())


async def test_search_owner_cancellation_during_enrichment_keeps_only_web_state(
    tmp_path: Path, store: URLStore, stages: Mock
) -> None:
    gate = ControlledProvider()

    async def resolve(doi: str) -> None:
        await gate.run(None)

    web = normalize_url("https://example.org/web")
    landing = normalize_url("https://example.org/paper")
    hit = KeywordSearchHit(web, snippet="first", content="body")
    paper = PaperSearchHit("core", "1", "Title", doi="10.1000/a", url=landing)
    coordinator = search.SearchOrchestrator(
        keyword_providers=(FakeKeywordSearchProvider("web", [hit]),),
        academic_providers=(FakeAcademicSearchProvider("core", [paper]),),
        llm_invocations=(),
        stages=stages,
        store=store,
        result_writer=ResultWriter(tmp_path),
        paper_resolver=Mock(resolve=resolve),
    )
    request = SearchRequest(keywords=("q",))
    async with asyncio.timeout(3):
        owner = asyncio.create_task(coordinator.search(request, request_id="123456ab"))
        await gate.entered.wait()
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner

    assert gate.active == 0
    assert store.get(web) == URLRecord(
        web, content="body", abstract="first", status=URLStatus.NEED_JUDGE
    )
    assert store.get(landing) is None
    assert not list(tmp_path.iterdir())

    gate.release.set()
    await coordinator.search(request, request_id="123456ab")
    assert gate.calls == 2
    assert store.get(landing) == URLRecord(landing, abstract="Title")
    assert list(tmp_path.iterdir()) == [tmp_path / "search-123456ab.jsonl"]
