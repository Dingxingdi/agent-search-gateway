import asyncio
import io
import json
import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from agent_search_gateway.academic.aggregator import PaperAggregator
from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.config import ResolvedLLMInvocationPool
from agent_search_gateway.credential_pool import CredentialMember, CredentialPool
from agent_search_gateway.daemon import ForegroundDaemon
from agent_search_gateway.errors import ErrorCode, ExecutionFailure
from agent_search_gateway.llm.stages import LLMStages
from agent_search_gateway.models import (
    AgentInvocation,
    KeywordSearchRequest,
    LLMInvocation,
    RetryPolicy,
    SuccessResponse,
    URLStatus,
)
from agent_search_gateway.observability import (
    CredentialIdentity,
    SecretValue,
    configure_debug_logging,
    credential_context,
    log_event,
)
from agent_search_gateway.orchestrators.fetch import FetchOrchestrator
from agent_search_gateway.orchestrators.paper import PaperSearchOrchestrator
from agent_search_gateway.orchestrators.search import SearchOrchestrator
from agent_search_gateway.paths import RuntimePaths
from agent_search_gateway.protocol import send_request
from agent_search_gateway.provider_options import PreparedOptions
from agent_search_gateway.providers.contracts import ChatMessage, KeywordSearchHit, PaperSearchHit
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.llm.openai_chat import OpenAIChatCompletionsClient
from agent_search_gateway.providers.pooled import PooledAcademicProvider, PooledWebProvider
from agent_search_gateway.providers.web.tavily import TavilyAdapter
from agent_search_gateway.rate_limit import SelectionBudget
from agent_search_gateway.request_ids import bind_request_id
from agent_search_gateway.result_writer import ResultWriter
from agent_search_gateway.scheduler.fetch import FetchScheduler
from agent_search_gateway.scheduler.llm import FetchLLMScheduler
from agent_search_gateway.url_normalization import normalize_url
from agent_search_gateway.url_store import URLStore
from tests.support.acceptance import AcceptanceRuntime
from tests.support.agent_search import web_markdown
from tests.support.fakes import (
    FakeAcademicSearchProvider,
    FakeKeywordSearchProvider,
    FakeLLMClient,
    FakeOAResolver,
)
from tests.support.llm_stages import make_llm_stages, pooled_test_llm
from tests.support.logging import structured_test_logger, without_debug_body_previews


async def test_paper_workflow_logs_lifecycle_rejection_and_enrichment_without_payloads(
    tmp_path: Path,
) -> None:
    query = "QUERY_PAYLOAD_SENTINEL"
    title = "TITLE_PAYLOAD_SENTINEL"
    abstract = "ABSTRACT_PAYLOAD_SENTINEL"
    doi = "10.1000/doi-payload-sentinel"
    valid = PaperSearchHit(
        source="openalex",
        source_id="W123",
        title=title,
        authors=("A. Author",),
        abstract=abstract,
        doi=doi,
        url="https://example.test/paper",
    )
    invalid = PaperSearchHit(
        source="openalex",
        source_id="",
        title="INVALID_TITLE_SENTINEL",
        url="https://example.test/invalid",
    )
    good = FakeAcademicSearchProvider("openalex", [valid, invalid])
    failed = FakeAcademicSearchProvider(
        "core",
        failure=ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "provider detail sentinel"),
    )
    resolver = FakeOAResolver(
        failure=ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "resolver detail sentinel")
    )
    log_file = tmp_path / "debug.log"
    session = configure_debug_logging(log_file, stderr=io.StringIO())
    try:
        orchestrator = PaperSearchOrchestrator(
            providers=(good, failed),
            aggregator=PaperAggregator(("openalex", "core")),
            resolver=resolver,
            store=URLStore(),
            result_writer=ResultWriter(tmp_path / "results"),
        )
        await orchestrator.paper_search(query, request_id="11111111")
    finally:
        session.close()

    text = log_file.read_text(encoding="utf-8")
    assert "event=provider_started" in text
    assert "event=provider_completed" in text
    assert "event=provider_failed" in text
    assert "stage=paper_search" in text
    assert "event=paper_candidate_rejected" in text
    assert "reason=missing_source_id" in text
    assert "event=paper_enrichment_failed" in text
    assert "stage=oa_resolve" in text
    for sentinel in (
        query,
        title,
        abstract,
        doi,
        "INVALID_TITLE_SENTINEL",
        "provider detail sentinel",
        "resolver detail sentinel",
    ):
        assert sentinel not in text


def test_transitive_cluster_merge_log_contains_reason_but_no_identifiers(tmp_path: Path) -> None:
    doi = "10.1000/bridge-log-sentinel"
    arxiv_id = "2401.98765"
    log_file = tmp_path / "debug.log"
    session = configure_debug_logging(log_file, stderr=io.StringIO())
    try:
        PaperAggregator(("crossref", "arxiv", "semantic_scholar")).aggregate(
            [
                PaperSearchHit(
                    source="crossref",
                    source_id=doi,
                    title="DOI paper",
                    doi=doi,
                    url="https://doi.org/10.1000/bridge-log-sentinel",
                ),
                PaperSearchHit(
                    source="arxiv",
                    source_id=arxiv_id,
                    title="arXiv paper",
                    arxiv_id=arxiv_id,
                    url="https://arxiv.org/abs/2401.98765",
                ),
                PaperSearchHit(
                    source="semantic_scholar",
                    source_id="ABCDEF9876",
                    title="Bridge paper",
                    doi=doi,
                    arxiv_id=arxiv_id,
                    url="https://example.test/bridge",
                ),
            ]
        )
    finally:
        session.close()

    text = log_file.read_text(encoding="utf-8")
    assert "event=paper_clusters_merged" in text
    assert "reason=bridged_identity" in text
    assert "clusters=2" in text
    assert doi not in text
    assert arxiv_id not in text


async def test_provider_terminal_event_preserves_upstream_code_after_retries(
    tmp_path: Path,
) -> None:
    responses = {
        "a": [
            httpx.Response(429, json={"error": {"code": "rate_limit"}}),
            httpx.Response(502, json={"error": {"code": "temporarily_unavailable"}}),
            httpx.Response(
                200,
                json={"results": [{"url": "https://example.test/a", "content": "A abstract"}]},
            ),
        ],
        "b": [httpx.Response(429, json={"error": {"code": "quota_exhausted"}}) for _ in range(3)],
        "c": [
            httpx.Response(
                200,
                json={
                    "results": [
                        *[
                            {"url": f"https://example.test/c/{i}", "content": "C abstract"}
                            for i in range(5)
                        ],
                        *[{"title": "MISSING_URL_SENTINEL"} for _ in range(3)],
                        "INVALID_RECORD_SENTINEL",
                        42,
                    ]
                },
            )
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return responses[request.url.host.split(".")[0]].pop(0)

    async def sleep(delay: float) -> None:
        await asyncio.sleep(0)

    paths = RuntimePaths.from_home(tmp_path)
    stderr = io.StringIO()
    session = configure_debug_logging(paths.debug_log_file, stderr=stderr)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        providers = [
            TavilyAdapter(
                name=name,
                api_url=f"https://{name}.example.test",
                secret=SecretValue("CREDENTIAL_SENTINEL"),
                http_executor=HttpExecutor(
                    client, RetryPolicy(3, 0.01, 2, 1), provider_name=name, sleep=sleep
                ),
            )
            for name in ("a", "b", "c")
        ]
        invocation = LLMInvocation("judge", "model", {})
        runtime = AcceptanceRuntime(paths)
        runtime.search_orchestrator = SearchOrchestrator(
            keyword_providers=providers,
            llm_invocations=(),
            stages=make_llm_stages(
                {"judge": FakeLLMClient("judge")},
                judge=invocation,
                safety=invocation,
                content_clean=invocation,
                focus_summary=invocation,
            ),
            store=URLStore(),
            result_writer=ResultWriter(paths.results_dir),
        )
        daemon = ForegroundDaemon(
            paths,
            runtime_factory=lambda: runtime,
            request_id_factory=lambda: "abc12345",
            debug=True,
            logging_session=session,
        )
        task = asyncio.create_task(daemon.start())
        try:
            await asyncio.wait_for(daemon.ready.wait(), 1)
            response = await send_request(paths.socket_file, KeywordSearchRequest("QUERY_SENTINEL"))
        finally:
            await daemon.stop_for_test()
            await task
            session.close()

    assert isinstance(response, SuccessResponse)
    records = [json.loads(line) for line in Path(response.text).read_text().splitlines()]
    assert [record["url"] for record in records] == [
        "https://example.test/a",
        *[f"https://example.test/c/{i}" for i in range(5)],
    ]
    for logged in (paths.debug_log_file.read_text(), stderr.getvalue()):
        lines = logged.splitlines()

        def events(event: str, provider: str, lines: list[str] = lines) -> list[str]:
            return [
                line
                for line in lines
                if f"event={event} " in line and f"provider={provider} " in line
            ]

        assert len(events("http_retrying", "a")) == 2
        assert len(events("provider_response_diagnostic", "a")) == 3
        assert len(events("provider_completed", "a")) == 1
        assert not events("provider_failed", "a")
        assert len(events("http_failed", "b")) == 1
        assert "upstream_code=quota_exhausted" in events("http_failed", "b")[0]
        terminal = events("provider_failed", "b")
        assert len(terminal) == 1
        summaries = events("provider_candidates_summary", "c")
        assert len(summaries) == 2
        adapter = [line for line in summaries if "phase=adapter" in line]
        staging = [line for line in summaries if "phase=staging" in line]
        assert len(adapter) == len(staging) == 1
        assert all(
            field in adapter[0]
            for field in (
                "received=10",
                "accepted=5",
                "rejected=5",
                'rejection_counts={"invalid_record":2,"missing_url":3}',
            )
        )
        assert all(
            field in staging[0]
            for field in (
                "received=5",
                "accepted=5",
                "rejected=0",
                "processed=5",
                "unprocessed=0",
                "rewritten=0",
            )
        )
        assert len(events("provider_completed", "c")) == 1
        assert sum("event=workflow_completed " in line for line in lines) == 1
        assert "event=workflow_failed " not in logged
        assert "CREDENTIAL_SENTINEL" not in logged
        assert "SENTINEL" not in without_debug_body_previews(logged)
        assert "upstream_code=quota_exhausted" in terminal[0]


@pytest.mark.parametrize("reason", ["invalid_data_envelope", "REASON_SENTINEL"])
async def test_paper_terminal_preserves_safe_diagnostics_and_restricts_reason(
    tmp_path: Path,
    reason: str,
) -> None:
    provider = FakeAcademicSearchProvider(
        "academic",
        failure=ExecutionFailure(
            ErrorCode.PROTOCOL_ERROR,
            "MESSAGE_SENTINEL",
            reason=reason,
            diagnostics={
                "upstream_code": "schema_error",
                "upstream_type": "invalid_request",
                "http_status": 200,
                "category": "OWNER_SENTINEL",
                "model": "OWNER_SENTINEL",
            },
        ),
    )
    stderr = io.StringIO()
    session = configure_debug_logging(tmp_path / "paper.log", stderr=stderr)
    try:
        orchestrator = PaperSearchOrchestrator(
            providers=[provider],
            aggregator=PaperAggregator(("academic",)),
            resolver=None,
            store=URLStore(),
            result_writer=ResultWriter(tmp_path / "results"),
        )
        with pytest.raises(ExecutionFailure):
            await orchestrator.paper_search("QUERY_SENTINEL", request_id="12345678")
    finally:
        session.close()
    for logged in (stderr.getvalue(), (tmp_path / "paper.log").read_text()):
        assert logged.count("event=provider_started") == 1
        terminal = [line for line in logged.splitlines() if "event=provider_failed " in line]
        assert len(terminal) == 1
        assert "event=provider_completed " not in logged
        assert "upstream_code=schema_error" in terminal[0]
        assert "upstream_type=invalid_request" in terminal[0]
        assert "http_status=200" in terminal[0]
        expected_reason = "execution_failure" if reason == "REASON_SENTINEL" else reason
        assert f"reason={expected_reason}" in terminal[0]
        assert "SENTINEL" not in logged


@pytest.mark.parametrize("kind", ["llm", "agent"])
async def test_repeated_text_invocations_own_each_scope_terminal(
    tmp_path: Path,
    kind: str,
) -> None:
    class ScopedClient(FakeLLMClient):
        async def complete_text(
            self,
            invocation: LLMInvocation,
            messages: Sequence[ChatMessage],
        ) -> str:
            if "## Paper" in messages[0]["content"]:
                raise ExecutionFailure(
                    ErrorCode.ALL_PROVIDERS_FAILED,
                    "MESSAGE_SENTINEL",
                    reason="REASON_SENTINEL",
                    diagnostics={
                        "upstream_code": "quota_exhausted",
                        "upstream_type": "capacity",
                        "upstream_status": "ERROR",
                        "stage": "OWNER_SENTINEL",
                        "model": "OWNER_SENTINEL",
                    },
                )
            return web_markdown()

    client = ScopedClient("same")
    invocation = LLMInvocation("same", "model")

    async def runner(model: str | None, messages: Sequence[ChatMessage]) -> str:
        return await client.complete_text(invocation, messages)

    stages = make_llm_stages(
        {"same": client},
        judge=invocation,
        safety=invocation,
        content_clean=invocation,
        focus_summary=invocation,
        agent_runners={"same": runner},
    )
    search = SearchOrchestrator(
        keyword_providers=(),
        llm_invocations=(invocation, invocation),
        agent_invocations=(AgentInvocation("same", "model"), AgentInvocation("same", "model")),
        stages=stages,
        store=URLStore(),
        result_writer=ResultWriter(tmp_path / "results"),
    )
    stderr = io.StringIO()
    session = configure_debug_logging(tmp_path / "text.log", stderr=stderr)
    try:
        for request_id in ("12345678", "87654321"):
            operation = search.llm_search if kind == "llm" else search.agent_search
            result = Path(await operation("PROMPT_SENTINEL", request_id=request_id, scope="all"))
            records = [json.loads(line) for line in result.read_text().splitlines()]
            assert len(records) == 1 and records[0]["url"] == "https://example.test/web"
    finally:
        session.close()
    for logged in (stderr.getvalue(), (tmp_path / "text.log").read_text()):
        lines = logged.splitlines()
        assert sum("event=provider_started" in line for line in lines) == 8
        completed = [line for line in lines if "event=provider_completed " in line]
        failed = [line for line in lines if "event=provider_failed " in line]
        assert len(completed) == len(failed) == 4
        assert all(f"stage={kind}_search " in line for line in completed)
        assert all(f"stage={kind}_paper_search " in line for line in failed)
        for terminal in failed:
            assert "model=model" in terminal
            assert "upstream_code=quota_exhausted" in terminal
            assert "upstream_type=capacity" in terminal
            assert "upstream_status=ERROR" in terminal
            assert "reason=execution_failure" in terminal
        assert "SENTINEL" not in logged


@pytest.mark.parametrize(
    "phase",
    ["keyword", "fetch_judge", "paper", "llm_web", "llm_paper", "agent_web", "agent_paper"],
)
async def test_search_cancellation_closes_started_owner_once(tmp_path: Path, phase: str) -> None:
    entered = asyncio.Event()

    async def block() -> None:
        entered.set()
        await asyncio.Event().wait()

    class Keyword(FakeKeywordSearchProvider):
        async def search(
            self, query: str, *, effective_options: PreparedOptions | None = None
        ) -> list[KeywordSearchHit]:
            if phase == "keyword":
                await block()
            return [
                KeywordSearchHit("https://example.test", snippet="abstract", raw_content="body")
            ]

    class Academic(FakeAcademicSearchProvider):
        async def search(
            self, query: str, *, effective_options: PreparedOptions | None = None
        ) -> list[PaperSearchHit]:
            await block()
            return []

    class Client(FakeLLMClient):
        async def complete_text(
            self,
            invocation: LLMInvocation,
            messages: Sequence[ChatMessage],
        ) -> str:
            await block()
            return ""

        async def complete_json(
            self,
            invocation: LLMInvocation,
            messages: Sequence[ChatMessage],
        ) -> Mapping[str, object]:
            await block()
            return {"ok": True}

    async def runner(model: str | None, messages: Sequence[ChatMessage]) -> str:
        await block()
        return ""

    invocation = LLMInvocation("owner", "model")
    store = URLStore()
    web_gate, academic_gate = CapacityGate(1), CapacityGate(1)
    stages = make_llm_stages(
        {"owner": Client("owner")},
        judge=invocation,
        safety=invocation,
        content_clean=invocation,
        focus_summary=invocation,
        agent_runners={"owner": runner},
    )
    search = SearchOrchestrator(
        keyword_providers=[
            PooledWebProvider(
                CredentialPool("web", "owner", [CredentialMember(Keyword("owner"), web_gate)])
            )
        ],
        llm_invocations=[invocation],
        agent_invocations=[AgentInvocation("owner", "model")],
        stages=stages,
        store=store,
        result_writer=ResultWriter(tmp_path),
    )
    paper = PaperSearchOrchestrator(
        providers=[
            PooledAcademicProvider(
                CredentialPool(
                    "academic", "owner", [CredentialMember(Academic("owner"), academic_gate)]
                )
            )
        ],
        aggregator=PaperAggregator(("owner",)),
        resolver=None,
        store=URLStore(),
        result_writer=ResultWriter(tmp_path),
    )
    stderr = io.StringIO()
    url = normalize_url("https://example.test")
    if phase == "fetch_judge":
        async with asyncio.timeout(1):
            await search.keyword_search("prompt", request_id="12345678")
        cached = store.get(url)
        assert cached is not None and cached.status is URLStatus.NEED_JUDGE
        assert not entered.is_set()
    session = configure_debug_logging(tmp_path / "cancel.log", stderr=stderr)
    try:
        if phase == "fetch_judge":
            fetch = FetchOrchestrator(
                store=store, scheduler=FetchScheduler((), stages), stages=stages
            )
            operation = fetch.url_fetch(url)
        elif phase == "keyword":
            operation = search.keyword_search("prompt", request_id="12345678")
        elif phase == "paper":
            operation = paper.paper_search("prompt", request_id="12345678")
        elif phase.startswith("llm"):
            operation = search.llm_search(
                "prompt",
                request_id="12345678",
                scope="paper" if phase.endswith("paper") else "web",
            )
        else:
            operation = search.agent_search(
                "prompt",
                request_id="12345678",
                scope="paper" if phase.endswith("paper") else "web",
            )
        task = asyncio.create_task(operation)
        async with asyncio.timeout(1):
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    finally:
        session.close()
    assert web_gate.in_use == academic_gate.in_use == 0
    for logged in (stderr.getvalue(), (tmp_path / "cancel.log").read_text()):
        if phase == "fetch_judge":
            assert store.get(url) is cached
            assert logged.count("event=llm_stage_started ") == 1
            terminal = [
                line for line in logged.splitlines() if "event=llm_stage_cancelled " in line
            ]
            assert len(terminal) == 1
            assert "provider=owner stage=judge " in terminal[0]
            assert "model=model" in terminal[0]
            assert "event=llm_stage_failed " not in logged
            assert "event=llm_stage_completed " not in logged
            assert "event=url_state_committed " not in logged
        else:
            assert logged.count("event=provider_started") == 1
            terminal = [line for line in logged.splitlines() if "event=provider_failed " in line]
            assert len(terminal) == 1
            assert "reason=cancelled" in terminal[0]
            assert "event=provider_completed " not in logged
        assert "traceback=" not in logged
        assert "results_written" not in logged


def _event_fields(caplog: pytest.LogCaptureFixture, event: str) -> list[dict[str, Any]]:
    return [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == event
    ]


async def test_concurrent_credential_attempts_have_safe_independent_identity(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    sends: dict[tuple[str, str], int] = {}
    branches = asyncio.Barrier(4)

    async def respond(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        key = (request.url.host, model)
        attempt = sends[key] = sends.get(key, 0) + 1
        if attempt == 1:
            await branches.wait()
            return httpx.Response(503)
        if attempt == 2:
            return httpx.Response(200, json={})
        return httpx.Response(200, json={"choices": [{"message": {"content": model}}]})

    policy = RetryPolicy(2, 0, 0, 1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        clients = [
            OpenAIChatCompletionsClient(
                name="logical",
                api_url=f"https://{host}.example.test",
                secret=SecretValue("fixture"),
                executor=HttpExecutor(http, policy, provider_name="logical"),
                retry_policy=policy,
            )
            for host in ("a", "b")
        ]
        pool = CredentialPool("llm", "logical", [CredentialMember(c) for c in clients])

        async def operation(client: OpenAIChatCompletionsClient) -> list[str]:
            # A multi-branch adapter runs child tasks under one selected credential.
            return await asyncio.gather(
                *(client.complete_text(LLMInvocation("logical", model), ()) for model in ("x", "y"))
            )

        async with asyncio.timeout(3):
            results = await asyncio.gather(pool.invoke(operation), pool.invoke(operation))
        assert list(results) == [["x", "y"], ["x", "y"]]

    assert len(sends) == 4 and set(sends.values()) == {3}
    attempts = _event_fields(caplog, "http_attempt_started")
    assert len(attempts) == 12
    for fields in attempts:
        host = ("a", "b")[fields["credential_index"]]
        assert fields["endpoint"].startswith(f"https://{host}.example.test/")
        assert (fields["namespace"], fields["provider"], fields["stage"]) == (
            "llm",
            "logical",
            "llm",
        )
    for index in (0, 1):
        assert sorted(
            (f["protocol_attempt"], f["attempt"])
            for f in attempts
            if f["credential_index"] == index
        ) == [(1, 1), (1, 1), (1, 2), (1, 2), (2, 1), (2, 1)]
        retries = [
            f for f in _event_fields(caplog, "provider_retrying") if f["credential_index"] == index
        ]
        assert {(f["model"], f["retry_scope"], f["next_attempt"]) for f in retries} == {
            ("x", "protocol", 2),
            ("y", "protocol", 2),
        }


async def test_pool_fallback_and_exhaustion_are_sanitized(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    pool = CredentialPool("academic", "logical", [CredentialMember(i) for i in range(2)])
    logger = logging.getLogger("agent_search_gateway.test")
    failure = ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "untrusted failure detail")
    outer = CredentialPool("web", "parent", [CredentialMember(None)])

    async def fail(member: int) -> None:
        log_event(logger, logging.DEBUG, "member_probe", member=member)
        raise failure

    async def nested(_: None) -> None:
        with pytest.raises(ExecutionFailure) as caught:
            await pool.invoke(fail)
        assert caught.value is failure
        log_event(logger, logging.DEBUG, "parent_probe")

    await outer.invoke(nested)
    log_event(logger, logging.DEBUG, "outside_probe")
    assert _event_fields(caplog, "parent_probe") == [
        {"namespace": "web", "provider": "parent", "credential_index": 0}
    ]
    assert _event_fields(caplog, "outside_probe") == [{}]
    assert [f["credential_index"] for f in _event_fields(caplog, "member_probe")] == [0, 1]
    assert [f["credential_index"] for f in _event_fields(caplog, "credential_selected")] == [
        0,
        0,
        1,
    ]
    assert [f["credential_index"] for f in _event_fields(caplog, "credential_fallback")] == [0]
    assert [f["credential_index"] for f in _event_fields(caplog, "credential_exhausted")] == [1]
    for event in ("credential_fallback", "credential_exhausted"):
        for fields in _event_fields(caplog, event):
            assert fields["reason"] == "execution_failure"
            assert fields["namespace"] == "academic" and fields["provider"] == "logical"
            assert failure.message not in str(fields)


async def test_credential_sink_failure_preserves_result_error_and_cleanup(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    observed: list[str] = []

    def broken_sink(record: logging.LogRecord) -> None:
        observed.append(vars(record)["gateway_event"])
        raise OSError("sink unavailable")

    monkeypatch.setattr(caplog.handler, "emit", broken_sink)
    gate = CapacityGate(
        1,
        provider="logical",
        quota_kind="web",
        logger=logging.getLogger("agent_search_gateway.test"),
    )
    pool = CredentialPool("web", "logical", [CredentialMember(1, gate)])
    failure = ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "operation failed")

    async def fail(_: int) -> None:
        raise failure

    async def succeed(value: int) -> int:
        return value

    with pytest.raises(ExecutionFailure) as caught:
        await pool.invoke(fail)
    assert caught.value is failure
    assert await pool.invoke(succeed) == 1
    assert gate.in_use == 0
    assert {"credential_selected", "credential_exhausted", "quota_released"} <= set(observed)


def test_url_state_sink_failure_preserves_committed_record(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = URLStore()
    url = normalize_url("https://example.test/committed")
    observed = []
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway.url_store")

    def broken_sink(record: logging.LogRecord) -> None:
        observed.append((vars(record)["gateway_event"], store.get(url)))
        raise OSError("sink unavailable")

    monkeypatch.setattr(caplog.handler, "emit", broken_sink)
    committed = store.admit(url, "abstract")
    assert store.get(url) is committed
    assert observed == [("url_state_committed", committed)]


async def test_url_state_events_follow_atomic_commits(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    store = URLStore()
    url = normalize_url("https://example.test/item")
    body = "Page body must stay out of state events"
    await store.admit_candidate(url, "abstract", raw_content=body)
    async with store.serialization(url):
        blocked = asyncio.create_task(store.admit_candidate(url, "duplicate", content=body))
        await asyncio.sleep(0)
        blocked.cancel()
        with pytest.raises(asyncio.CancelledError):
            await blocked
        store.accept_candidate(url, raw_content=body)
        with pytest.raises(ValueError):
            store.set_clean_content(url, " ")
        store.set_clean_content(url, body)
        store.mark_ready(url)
    assert store.admit(url, "duplicate").status.value == "ready"
    transitions = _event_fields(caplog, "url_state_committed")
    assert [(f["previous_status"], f["status"]) for f in transitions] == [
        (None, "need_fetch"),
        ("need_fetch", "need_judge"),
        ("need_judge", "need_clean"),
        ("need_clean", "need_safety"),
        ("need_safety", "ready"),
    ]
    assert all(body not in str(f) and str(url) not in str(f) for f in transitions)


async def test_concurrent_url_judges_attribute_failed_and_completed_invocations() -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    class SlowJudge(FakeLLMClient):
        async def complete_json(
            self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
        ) -> Mapping[str, object]:
            entered.set()
            await release.wait()
            raise ExecutionFailure(ErrorCode.LLM_STAGE_FAILED, "UPSTREAM_ERROR_SENTINEL")

    primary = LLMInvocation(
        "primary",
        "first",
        {
            "private": "EXTRA_BODY_SENTINEL",
            "headers": {"Authorization": "KEY_SENTINEL"},
            "url": str(httpx.URL("https://example.test", params={"token": "AUTH_URL_SENTINEL"})),
        },
    )
    backup = LLMInvocation("backup", "second")
    clients = {
        primary.provider: pooled_test_llm(SlowJudge("primary"), CapacityGate(1)),
        backup.provider: pooled_test_llm(FakeLLMClient("backup", json_result={"ok": True})),
    }
    logger, stream = structured_test_logger("tests.fetch.concurrent-judge")
    scheduler = FetchLLMScheduler(
        clients,
        public_pool=ResolvedLLMInvocationPool((backup,)),
        stage_pools={"judge": ResolvedLLMInvocationPool((primary,))},
        request_timeout_seconds=1,
        logger=logger,
    )
    stages = LLMStages(clients, fetch_scheduler=scheduler)
    store = URLStore()
    fetch = FetchOrchestrator(store=store, scheduler=FetchScheduler((), stages), stages=stages)
    first, second = (normalize_url(f"https://example.test/{n}") for n in (1, 2))
    await store.admit_candidate(first, "abstract", content="BODY_SENTINEL")
    await store.admit_candidate(second, "abstract", content="PROMPT_SENTINEL")
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        with bind_request_id("11111111"):
            pending = group.create_task(fetch.url_fetch(first))
        try:
            await entered.wait()
            with bind_request_id("22222222"):
                assert await fetch.url_fetch(second) == "PROMPT_SENTINEL"
        finally:
            release.set()
    assert pending.result() == "BODY_SENTINEL"

    lines = [line for line in stream.getvalue().splitlines() if "stage=judge " in line]
    expected = [
        ("11111111", "started", primary, "stage"),
        ("22222222", "started", backup, "public"),
        ("22222222", "completed", backup, "public"),
        ("11111111", "invocation_failed", primary, "stage"),
        ("11111111", "started", backup, "public"),
        ("11111111", "completed", backup, "public"),
    ]
    assert len(lines) == len(expected)
    for line, (request_id, event, invocation, tier) in zip(lines, expected, strict=True):
        name = "llm_invocation_failed" if event == "invocation_failed" else f"llm_stage_{event}"
        for field in (
            f"request={request_id}",
            f"event={name}",
            f"provider={invocation.provider}",
            f"model={invocation.model}",
            f"pool_tier={tier}",
        ):
            assert field in line
        assert "SENTINEL" not in line
    assert "failure_phase=execution" in lines[3]


@pytest.mark.parametrize("cancel", [False, True], ids=["timeout", "cancel"])
async def test_wait_only_stage_logs_have_no_invocation_or_credential(
    cancel: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = pooled_test_llm(FakeLLMClient("busy"), CapacityGate(1))
    held = await client.try_reserve()
    assert held is not None
    entered = asyncio.Event()
    original = client.wait_available

    async def observe(budget: SelectionBudget) -> None:
        entered.set()
        await original(budget)

    monkeypatch.setattr(client, "wait_available", observe)
    logger, stream = structured_test_logger("tests.fetch.wait-only")
    clients = {"busy": client}
    scheduler = FetchLLMScheduler(
        clients,
        public_pool=ResolvedLLMInvocationPool((LLMInvocation("busy", "model"),)),
        stage_pools={},
        request_timeout_seconds=2 if cancel else 0.01,
        logger=logger,
    )
    stages = LLMStages(clients, fetch_scheduler=scheduler)
    try:
        with bind_request_id("feed1234"), credential_context(CredentialIdentity("web", "owner", 1)):
            pending = asyncio.create_task(stages.judge("BODY_SENTINEL"))
        async with asyncio.timeout(1):
            if cancel:
                await entered.wait()
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
            else:
                with pytest.raises(ExecutionFailure) as caught:
                    await pending
                assert caught.value.reason == "rate_limit_wait_timeout"
    finally:
        await held.release()
    lines = stream.getvalue().splitlines()
    waiting, line = lines[0], lines[-1]
    assert "event=llm_stage_waiting" in waiting and "remaining_count=1" in waiting
    for entry in lines:
        assert "request=feed1234" in entry and "stage=judge" in entry
        assert "credential_index=" not in entry and "SENTINEL" not in entry
    if cancel:
        assert len(lines) == 2
        assert "event=llm_stage_cancelled" in line
    else:
        assert len(lines) == 3
        for field in (
            "event=llm_candidate_wait_timed_out",
            "provider=busy",
            "model=model",
            "pool_tier=public",
            "reason=rate_limit_wait_timeout",
        ):
            assert field in lines[1]
        for field in (
            "event=llm_stage_failed",
            "attempted_count=0",
            "wait_timeout_count=1",
            "reason=rate_limit_wait_timeout",
            "failure_phase=availability",
        ):
            assert field in line
    for entry in (waiting, line):
        for field in ("provider=", "model=", "pool_tier="):
            assert field not in entry
