import asyncio
import json
import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import cast

import httpx
import pytest

from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.contracts.execution import (
    ChatMessage,
    FetchLLMStage,
    LLMClient,
    LLMInvocation,
    NativeAdapters,
)
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.requests import FetchOverrides, SearchRequest, URLFetchRequest
from agent_search_gateway.contracts.results import URLFetchCandidate
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import (
    UNAVAILABLE_MESSAGE,
    ErrorCode,
    ExecutionFailure,
    InputFailure,
)
from agent_search_gateway.fetch import workflow as fetch_module
from agent_search_gateway.fetch.processing import ProcessingScheduler
from agent_search_gateway.fetch.workflow import FetchWorkflow
from agent_search_gateway.input_limits import PreparedInput
from agent_search_gateway.llm.stages import LLMStages
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.agent.runner import AntigravityRunner
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.alphaxiv.get_paper_content import AlphaXivFetchAdapter
from agent_search_gateway.providers.native.baiduqianfan.agentic_search import AgenticSearch
from agent_search_gateway.providers.native.baiduqianfan.web_search import WebSearch
from agent_search_gateway.providers.native.epochal.fetch import EpochalFetch
from agent_search_gateway.providers.native.epochal.search import EpochalSearch
from agent_search_gateway.providers.native.pooled import PooledWebProvider
from agent_search_gateway.runtime.bindings import BoundInstance
from agent_search_gateway.search.execution import SearchExecutor
from agent_search_gateway.storage.result_writer import ResultWriter
from agent_search_gateway.storage.url_store import URLStatus, URLStore
from agent_search_gateway.url_normalization import NormalizedURL, normalize_url
from tests.support.alphaxiv import read_call, tool_response
from tests.support.fakes import FakeLLMClient, FakeURLFetchProvider, pooled_web
from tests.support.fetch_view import fetch_workflow
from tests.support.http import RecordingJsonExecutor
from tests.support.instance_config import declare
from tests.support.llm_stages import pooled_test_llm, processing_pool
from tests.support.native_search import native_view


class _FlowClient:
    name = "llm"

    def __init__(self) -> None:
        self.safety_ok = True
        self.fail_model = ""
        self.invalid_judge_reply = False
        self.clean_output = "cleaned body"
        self.focus_calls = 0
        self.calls: list[tuple[str, str]] = []
        self.judge_inputs: list[tuple[ChatMessage, ...]] = []
        self._pauses: dict[str, tuple[asyncio.Event, asyncio.Event]] = {}

    def pause(self, model: str) -> tuple[asyncio.Event, asyncio.Event]:
        """Return events for observing and releasing a call to this model."""
        events = asyncio.Event(), asyncio.Event()
        self._pauses[model] = events
        return events

    async def _record_call(self, model: str, text: str) -> None:
        self.calls.append((model, text))
        if model in self._pauses:
            entered, release = self._pauses[model]
            entered.set()
            await release.wait()

    async def complete_json(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> Mapping[str, object]:
        text = messages[-1]["content"]
        if invocation.model == "judge-model":
            self.judge_inputs.append(tuple(dict(message) for message in messages))
        await self._record_call(invocation.model, text)
        if invocation.model == self.fail_model:
            raise ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "decision transport")
        if invocation.model == "judge-model":
            if self.invalid_judge_reply:
                return {"ok": "invalid"}
            if "semantic-reject" in text:
                return {"ok": False, "reason": "semantic"}
            return {"ok": True}
        return {"ok": self.safety_ok, "reason": "unsafe" if not self.safety_ok else ""}

    async def complete_text(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> str:
        await self._record_call(invocation.model, messages[-1]["content"])
        if invocation.model == self.fail_model:
            raise ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "text transport")
        if invocation.model == "clean-model":
            return self.clean_output
        if invocation.model == "focus-model":
            self.focus_calls += 1
            return f"summary-{self.focus_calls}"
        return "unused"

    async def aclose(self) -> None:
        return None


def _flow_stages(client: _FlowClient, *backups: FakeLLMClient) -> LLMStages:
    clients: dict[str, LLMClient] = {client.name: client}
    clients.update({backup.name: backup for backup in backups})
    models: dict[FetchLLMStage, str] = {
        "judge": "judge-model",
        "content_clean": "clean-model",
        "safety": "safety-model",
        "focus_summary": "focus-model",
    }
    pooled = {name: pooled_test_llm(c) for name, c in clients.items()}
    scheduler = ProcessingScheduler(
        public_pool=processing_pool(
            pooled, *(("backup", LLMInvocation(c.name, "public-model")) for c in backups)
        ),
        stage_pools={
            stage: processing_pool(pooled, (stage, LLMInvocation(client.name, model)))
            for stage, model in models.items()
        },
        request_timeout_seconds=1,
    )
    return LLMStages(fetch_scheduler=scheduler)


def _build(
    store: URLStore,
    client: _FlowClient,
    providers: list[FakeURLFetchProvider],
    *backups: FakeLLMClient,
) -> FetchWorkflow:
    return fetch_workflow(
        store,
        _flow_stages(client, *backups),
        *(pooled_web(p, CapacityGate(1), adapter_key=("fetch", "fetch")) for p in providers),
    )


@pytest.mark.parametrize(
    "content", ["", "Provider extracted a readable article."], ids=["raw", "content"]
)
async def test_first_direct_fetch_returns_validated_body(content: str) -> None:
    store = URLStore()
    url = normalize_url("https://example.com/direct")
    raw = "Raw article body from the fetch provider."
    provider = FakeURLFetchProvider("web", URLFetchCandidate(raw_content=raw, content=content))
    client = _FlowClient()
    fetch = _build(store, client, [provider])
    final = content or client.clean_output

    assert await fetch.url_fetch(URLFetchRequest("  HTTPS://EXAMPLE.COM/direct  ")) == final
    assert provider.calls == [url]
    expected = [("judge-model", content or raw)]
    if not content:
        expected.append(("clean-model", raw))
    expected.append(("safety-model", final))
    assert [model for model, _ in client.calls] == [model for model, _ in expected]
    for (_, prompt), (_, body) in zip(client.calls, expected, strict=True):
        assert prompt.endswith(body)
    record = store.get(url)
    assert record is not None
    assert (record.status, record.abstract, record.raw_content, record.content) == (
        URLStatus.READY,
        "",
        raw,
        final,
    )

    calls = client.calls.copy()
    assert await fetch.url_fetch(URLFetchRequest(str(url))) == final
    assert provider.calls == [url] and client.calls == calls


async def test_first_direct_fetch_focus_summarizes_only_after_safety() -> None:
    store = URLStore()
    url = normalize_url("https://example.com/direct-focus")
    body = "A readable article about tidal energy."
    provider = FakeURLFetchProvider("web", URLFetchCandidate(raw_content=body, content=body))
    client = _FlowClient()
    fetch = _build(store, client, [provider])

    assert await fetch.url_fetch(URLFetchRequest(str(url), "  tides  ")) == "summary-1"
    assert [model for model, _ in client.calls] == ["judge-model", "safety-model", "focus-model"]
    focus_prompt = client.calls[-1][1]
    assert "Focus: tides" in focus_prompt and focus_prompt.endswith(body)
    record = store.get(url)
    assert record is not None and record.status is URLStatus.READY and record.content == body
    assert await fetch.url_fetch(URLFetchRequest(str(url))) == body
    assert provider.calls == [url] and len(client.calls) == 3


@pytest.fixture(params=["direct", "search-first"])
def fetch_entry(request: pytest.FixtureRequest) -> tuple[URLStore, NormalizedURL]:
    store = URLStore()
    url = normalize_url("https://example.com/article")
    if request.param == "search-first":
        store.admit(url, "known")
    return store, url


@pytest.mark.parametrize("providers_enabled", [False, True], ids=["no-provider", "all-failed"])
async def test_provider_execution_exhaustion_allows_independent_retry(
    fetch_entry: tuple[URLStore, NormalizedURL], providers_enabled: bool
) -> None:
    store, url = fetch_entry
    missing = FakeURLFetchProvider(
        "missing",
        failure=ExecutionFailure(
            ErrorCode.PROTOCOL_ERROR, "missing", diagnostics={"http_status": 404}
        ),
    )
    offline = FakeURLFetchProvider(
        "offline", failure=ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "connection failed")
    )
    client = _FlowClient()
    fetch = _build(store, client, [missing, offline] if providers_enabled else [])

    with pytest.raises(ExecutionFailure) as error:
        await fetch.url_fetch(URLFetchRequest(str(url)))
    assert error.value.code is (
        ErrorCode.ALL_PROVIDERS_FAILED if providers_enabled else ErrorCode.NO_URL_FETCH_PROVIDERS
    )
    pending = store.get(url)
    assert pending is not None
    assert (pending.status, pending.raw_content, pending.content) == (URLStatus.NEED_FETCH, "", "")
    assert missing.calls == offline.calls == ([url] if providers_enabled else [])
    assert client.calls == []

    if not providers_enabled:
        fetch = _build(store, client, [offline])
    offline.failure = None
    offline.result = URLFetchCandidate(raw_content="recovered raw", content="recovered body")
    assert await fetch.url_fetch(URLFetchRequest(str(url))) == "recovered body"
    assert missing.calls == ([url, url] if providers_enabled else [])
    assert offline.calls == ([url, url] if providers_enabled else [url])
    assert [model for model, _ in client.calls] == ["judge-model", "safety-model"]
    final = store.get(url)
    assert final is not None and final.status is URLStatus.READY


async def test_fresh_judge_fails_over_on_same_body_without_refetch() -> None:
    store = URLStore()
    url = normalize_url("https://example.com/fresh-judge")
    assert store.admit(url, "known").status is URLStatus.NEED_FETCH
    raw = "body from the first fetch provider"
    first = FakeURLFetchProvider("web-a", URLFetchCandidate(raw_content=raw))
    later = FakeURLFetchProvider("web-b")
    primary = _FlowClient()
    primary.fail_model = "judge-model"
    backup = FakeLLMClient("public")
    fetch = _build(store, primary, [first, later], backup)

    assert await fetch.url_fetch(URLFetchRequest(str(url))) == "cleaned body"

    assert first.calls == [url] and later.calls == []
    assert [model for model, _ in primary.calls] == ["judge-model", "clean-model", "safety-model"]
    [(invocation, messages)] = backup.json_calls
    assert invocation.provider == "public"
    assert primary.judge_inputs == [messages]
    assert messages[-1]["content"] == primary.calls[0][1]
    assert primary.calls[0][1].endswith(raw) and primary.calls[1][1].endswith(raw)
    assert primary.calls[2][1].endswith("cleaned body")
    assert backup.text_calls == []
    record = store.get(url)
    assert record is not None
    assert (record.status, record.raw_content, record.content) == (
        URLStatus.READY,
        raw,
        "cleaned body",
    )


@pytest.mark.parametrize("entry", ["direct", "search-first", "cached"])
async def test_exhausted_judge_preserves_snapshot_and_retries_at_original_boundary(
    entry: str,
) -> None:
    store = URLStore()
    url = normalize_url("https://example.com/judge-exhaustion")
    cached = entry == "cached"
    raw = "cached raw" if cached else "first fetch raw"
    if cached:
        await store.admit_candidate(url, "known", raw_content=raw)
    elif entry == "search-first":
        store.admit(url, "known")
    original_snapshot = store.get(url)
    web = FakeURLFetchProvider("web-a", URLFetchCandidate(raw_content=raw))
    later = FakeURLFetchProvider("web-b")
    primary = _FlowClient()
    primary.fail_model = "judge-model"
    original = ExecutionFailure(
        ErrorCode.PROTOCOL_ERROR,
        "invalid reply",
        reason="upstream_protocol_error",
        diagnostics={"http_status": 502},
    )
    backup = FakeLLMClient("public", failure=original)
    fetch = _build(store, primary, [web, later], backup)

    with pytest.raises(ExecutionFailure) as caught:
        await fetch.url_fetch(URLFetchRequest(str(url)))
    assert caught.value.__cause__ is original
    if cached:
        assert (caught.value.code, caught.value.message) == (
            ErrorCode.LLM_STAGE_FAILED,
            "Judge LLM stage failed",
        )
    else:
        assert (caught.value.code, caught.value.message, caught.value.reason) == (
            ErrorCode.PROTOCOL_ERROR,
            original.message,
            original.reason,
        )
        assert caught.value.diagnostics == {"http_status": 502}
    snapshot = store.get(url)
    assert snapshot is not None
    if original_snapshot is not None:
        assert snapshot is original_snapshot
    assert (snapshot.status, snapshot.raw_content, snapshot.content) == (
        (URLStatus.NEED_JUDGE, raw, "") if cached else (URLStatus.NEED_FETCH, "", "")
    )
    assert [m for m, _ in primary.calls] == ["judge-model"]
    [(_, messages)] = backup.json_calls
    assert messages[-1]["content"] == primary.calls[0][1]
    assert primary.calls[0][1].endswith(raw)
    assert web.calls == ([] if cached else [url])
    assert later.calls == []

    primary.fail_model = ""
    web.result = URLFetchCandidate(raw_content="second fetch raw")
    assert await fetch.url_fetch(URLFetchRequest(str(url))) == "cleaned body"
    resumed_raw = raw if cached else "second fetch raw"
    assert [m for m, _ in primary.calls[1:]] == ["judge-model", "clean-model", "safety-model"]
    assert primary.calls[1][1].endswith(resumed_raw)
    assert web.calls == ([] if cached else [url, url])
    assert later.calls == [] and len(backup.json_calls) == 1
    final = store.get(url)
    assert final is not None
    assert (final.status, final.raw_content, final.content) == (
        URLStatus.READY,
        resumed_raw,
        "cleaned body",
    )


@pytest.mark.parametrize("content", ["", "cached clean"])
async def test_cached_judge_backup_commits_original_pair_before_next_stage(content: str) -> None:
    store = URLStore()
    url = normalize_url("https://example.com/cached-judge")
    await store.admit_candidate(url, "known", raw_content="cached raw", content=content)
    primary = _FlowClient()
    primary.fail_model = "judge-model"
    next_model = "safety-model" if content else "clean-model"
    entered, release = primary.pause(next_model)
    backup = FakeLLMClient("public")
    web = FakeURLFetchProvider("web")
    fetch = _build(store, primary, [web], backup)

    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        task = tasks.create_task(fetch.url_fetch(URLFetchRequest(str(url))))
        await entered.wait()
        record = store.get(url)
        assert record is not None
        assert (record.status, record.raw_content, record.content) == (
            URLStatus.NEED_SAFETY if content else URLStatus.NEED_CLEAN,
            "cached raw",
            content,
        )
        release.set()
        assert await task == (content or "cleaned body")
    [(_, messages)] = backup.json_calls
    assert messages[-1]["content"] == primary.calls[0][1]
    assert primary.calls[0][1].endswith(content or "cached raw")
    assert [m for m, _ in primary.calls] == (
        ["judge-model", "safety-model"]
        if content
        else ["judge-model", "clean-model", "safety-model"]
    )
    assert web.calls == []


@pytest.mark.parametrize(
    ("second_outcome", "status"),
    [
        ("accept", URLStatus.READY),
        ("reject", URLStatus.UNAVAILABLE),
        ("failure", URLStatus.NEED_FETCH),
        ("invalid", URLStatus.NEED_FETCH),
    ],
)
async def test_fresh_judge_rejection_uses_next_web_body(
    fetch_entry: tuple[URLStore, NormalizedURL], second_outcome: str, status: URLStatus
) -> None:
    store, url = fetch_entry
    cheap = FakeURLFetchProvider(
        "empty", URLFetchCandidate(raw_content="private raw", content="  ")
    )
    first = FakeURLFetchProvider("web-a", URLFetchCandidate(raw_content="rejected first body"))
    second = FakeURLFetchProvider("web-b", URLFetchCandidate(raw_content="second body"))
    third = FakeURLFetchProvider("web-c")
    primary = _FlowClient()
    primary.fail_model = "judge-model"

    class WebBodyJudge(FakeLLMClient):
        async def complete_json(
            self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
        ) -> Mapping[str, object]:
            decision = await super().complete_json(invocation, messages)
            if messages[-1]["content"].endswith("second body"):
                if second_outcome == "failure":
                    raise ExecutionFailure(ErrorCode.PROTOCOL_ERROR, "second Judge failed")
                if second_outcome == "invalid":
                    return {"ok": "yes"}
                return {"ok": second_outcome == "accept", "reason": "judged second body"}
            return decision

    backup = WebBodyJudge("public", json_result={"ok": False, "reason": "rejected"})
    providers = [cheap, first, second]
    if second_outcome != "reject":
        providers.append(third)
    fetch = _build(store, primary, providers, backup)

    if status is URLStatus.NEED_FETCH:
        with pytest.raises(ExecutionFailure) as caught:
            await fetch.url_fetch(URLFetchRequest(str(url)))
        assert (caught.value.code, caught.value.message, caught.value.reason) == (
            ErrorCode.PROTOCOL_ERROR if second_outcome == "failure" else ErrorCode.LLM_STAGE_FAILED,
            "second Judge failed"
            if second_outcome == "failure"
            else "LLM decision response requires boolean ok",
            "judge_execution_failed",
        )
    else:
        assert await fetch.url_fetch(URLFetchRequest(str(url))) == (
            "cleaned body" if second_outcome == "accept" else UNAVAILABLE_MESSAGE
        )
    record = store.get(url)
    assert record is not None and record.status is status
    assert (record.raw_content, record.content) == (
        ("second body", "cleaned body") if status is URLStatus.READY else ("", "")
    )
    assert cheap.calls == first.calls == second.calls == [url] and third.calls == []
    expected_stages = ["judge-model", "judge-model"]
    if status is URLStatus.READY:
        expected_stages.extend(["clean-model", "safety-model"])
    assert [model for model, _ in primary.calls] == expected_stages
    prompts = [messages[-1]["content"] for _, messages in backup.json_calls]
    assert prompts == [text for _, text in primary.calls[:2]]
    assert prompts[0].endswith("rejected first body") and prompts[1].endswith("second body")

    if status is URLStatus.NEED_FETCH:
        primary.fail_model = ""
        first.result = URLFetchCandidate(raw_content="retry raw", content="retry content")
        assert await fetch.url_fetch(URLFetchRequest(str(url))) == "retry content"
        assert (
            cheap.calls == first.calls == [url, url] and second.calls == [url] and third.calls == []
        )
        assert [model for model, _ in primary.calls[2:]] == ["judge-model", "safety-model"]
        final = store.get(url)
        assert final is not None
        assert (final.status, final.raw_content, final.content) == (
            URLStatus.READY,
            "retry raw",
            "retry content",
        )
    else:
        assert await fetch.url_fetch(URLFetchRequest(str(url))) == (
            record.content or UNAVAILABLE_MESSAGE
        )
        assert store.get(url) is record
        assert cheap.calls == first.calls == second.calls == [url] and third.calls == []
        assert [model for model, _ in primary.calls] == expected_stages


async def test_clean_backup_commits_once_before_safety() -> None:
    store = URLStore()
    url = normalize_url("https://example.com/clean-backup")
    store.admit(url, "known")
    web = FakeURLFetchProvider("web", URLFetchCandidate(raw_content="original raw"))
    primary = _FlowClient()
    primary.fail_model = "clean-model"
    entered, release = primary.pause("safety-model")
    backup = FakeLLMClient("public", text_result="public cleaned body")
    fetch = _build(store, primary, [web], backup)

    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        task = tasks.create_task(fetch.url_fetch(URLFetchRequest(str(url))))
        await entered.wait()
        record = store.get(url)
        assert record is not None
        assert (record.status, record.raw_content, record.content) == (
            URLStatus.NEED_SAFETY,
            "original raw",
            "public cleaned body",
        )
        release.set()
        assert await task == "public cleaned body"
    assert [m for m, _ in primary.calls] == ["judge-model", "clean-model", "safety-model"]
    [(_, messages)] = backup.text_calls
    assert messages[-1]["content"] == primary.calls[1][1]
    assert primary.calls[1][1].endswith("original raw")
    assert primary.calls[2][1].endswith("public cleaned body")
    assert backup.json_calls == [] and web.calls == [url]


@pytest.mark.parametrize("ok", [True, False])
async def test_safety_backup_decision_is_final_and_cached(ok: bool) -> None:
    store = URLStore()
    url = normalize_url("https://example.com/safety-backup")
    await store.admit_candidate(url, "known", raw_content="accepted raw")
    primary = _FlowClient()
    primary.fail_model = "safety-model"
    backup = FakeLLMClient("public", json_result={"ok": ok, "reason": "judgment"})
    spare = FakeLLMClient("spare")
    web = FakeURLFetchProvider("web")
    fetch = _build(store, primary, [web], backup, spare)

    expected = "cleaned body" if ok else UNAVAILABLE_MESSAGE
    assert await fetch.url_fetch(URLFetchRequest(str(url))) == expected
    record = store.get(url)
    assert record is not None
    assert (record.status, record.raw_content, record.content) == (
        URLStatus.READY if ok else URLStatus.UNAVAILABLE,
        "accepted raw",
        "cleaned body",
    )
    assert await fetch.url_fetch(URLFetchRequest(str(url), None if ok else "focus")) == expected
    assert store.get(url) is record
    assert [m for m, _ in primary.calls] == ["judge-model", "clean-model", "safety-model"]
    [(_, messages)] = backup.json_calls
    assert messages[-1]["content"] == primary.calls[-1][1]
    assert primary.calls[-1][1].endswith("cleaned body")
    assert backup.text_calls == [] and spare.json_calls == [] and spare.text_calls == []
    assert web.calls == []


@pytest.mark.parametrize(
    ("model", "pending", "content", "retry"),
    [
        ("clean-model", URLStatus.NEED_CLEAN, "", ["clean-model", "safety-model"]),
        ("safety-model", URLStatus.NEED_SAFETY, "cleaned body", ["safety-model"]),
    ],
)
@pytest.mark.parametrize("invalid_output", [False, True], ids=["execution", "invalid-output"])
async def test_exhausted_clean_or_safety_resumes_without_repeating_previous_stages(
    fetch_entry: tuple[URLStore, NormalizedURL],
    model: str,
    pending: URLStatus,
    content: str,
    retry: list[str],
    invalid_output: bool,
) -> None:
    store, url = fetch_entry
    web = FakeURLFetchProvider("web", URLFetchCandidate(raw_content="raw page"))
    primary = _FlowClient()
    primary.fail_model = model
    original = ExecutionFailure(ErrorCode.PROTOCOL_ERROR, "invalid response")
    backup = FakeLLMClient(
        "public",
        failure=None if invalid_output else original,
        text_result="  ",
        json_result={"ok": "yes"},
    )
    fetch = _build(store, primary, [web], backup)

    with pytest.raises(ExecutionFailure) as caught:
        await fetch.url_fetch(URLFetchRequest(str(url)))
    assert caught.value.code is ErrorCode.LLM_STAGE_FAILED
    if not invalid_output:
        assert caught.value.__cause__ is original
    record = store.get(url)
    assert record is not None
    assert (record.status, record.raw_content, record.content) == (pending, "raw page", content)
    assert [m for m, _ in primary.calls] == (
        ["judge-model", "clean-model"]
        if not content
        else ["judge-model", "clean-model", "safety-model"]
    )
    [(_, messages)] = backup.text_calls + backup.json_calls
    assert messages[-1]["content"] == primary.calls[-1][1]
    assert primary.calls[-1][1].endswith(content or "raw page")

    primary.calls.clear()
    primary.fail_model = ""
    assert await fetch.url_fetch(URLFetchRequest(str(url))) == "cleaned body"
    assert [m for m, _ in primary.calls] == retry
    assert len(backup.text_calls) + len(backup.json_calls) == 1
    assert web.calls == [url]
    final = store.get(url)
    assert final is not None and final.status is URLStatus.READY


async def test_focus_exhaustion_and_later_backup_success_leave_ready_body_unchanged() -> None:
    store = URLStore()
    url = normalize_url("https://example.com/focus-backup")
    store.admit(url, "known")
    async with store.serialization(url):
        store.accept_candidate(url, content="original ready body")
        ready = store.mark_ready(url)
    primary = _FlowClient()
    primary.fail_model = "focus-model"
    original = ExecutionFailure(ErrorCode.PROTOCOL_ERROR, "invalid summary")
    backup = FakeLLMClient("public", failure=original)
    web = FakeURLFetchProvider("web")
    fetch = _build(store, primary, [web], backup)

    with pytest.raises(ExecutionFailure) as caught:
        await fetch.url_fetch(URLFetchRequest(str(url), "pricing"))
    assert caught.value.code is ErrorCode.LLM_STAGE_FAILED and caught.value.__cause__ is original
    assert store.get(url) is ready
    assert await fetch.url_fetch(URLFetchRequest(str(url))) == "original ready body"
    assert len(primary.calls) == len(backup.text_calls) == 1

    backup.failure = None
    for summary in ("first summary", "second summary"):
        backup.text_result = summary
        assert await fetch.url_fetch(URLFetchRequest(str(url), "pricing")) == summary
        assert store.get(url) is ready
    prompts = [text for model, text in primary.calls if model == "focus-model"]
    assert len(prompts) == len(primary.calls) == 3
    assert prompts == [messages[-1]["content"] for _, messages in backup.text_calls]
    assert all("pricing" in prompt and prompt.endswith("original ready body") for prompt in prompts)
    assert web.calls == [] and backup.json_calls == []


@pytest.mark.parametrize(
    ("model", "status", "retry"),
    [
        ("clean-model", URLStatus.NEED_CLEAN, ["clean-model", "safety-model", "focus-model"]),
        ("safety-model", URLStatus.NEED_SAFETY, ["safety-model", "focus-model"]),
        ("focus-model", URLStatus.READY, ["focus-model"]),
    ],
)
async def test_unexpected_processing_error_resumes_at_failed_stage(
    model: str, status: URLStatus, retry: list[str]
) -> None:
    class BrokenOnce(_FlowClient):
        async def _record_call(self, current: str, text: str) -> None:
            await super()._record_call(current, text)
            if current == self.fail_model:
                self.fail_model = ""
                raise RuntimeError("private stage error")

    store = URLStore()
    url = normalize_url("https://example.com/processing-error")
    await store.admit_candidate(url, "known", raw_content="original raw")
    primary = BrokenOnce()
    primary.fail_model = model
    stages = _flow_stages(primary)
    fetch = fetch_workflow(store, stages)
    request = URLFetchRequest(str(url), "pricing")

    with pytest.raises(ExecutionFailure) as caught:
        await fetch.url_fetch(request)
    assert caught.value.code is ErrorCode.LLM_STAGE_FAILED
    assert "private" not in str(caught.value)
    record = store.get(url)
    assert record is not None
    assert (record.status, record.raw_content, record.content) == (
        status,
        "original raw",
        "" if status is URLStatus.NEED_CLEAN else "cleaned body",
    )

    primary.calls.clear()
    assert await fetch.url_fetch(request) == "summary-1"
    assert [stage for stage, _ in primary.calls] == retry
    assert await fetch.url_fetch(URLFetchRequest(str(url))) == "cleaned body"
    final = store.get(url)
    assert final is not None and final.status is URLStatus.READY


async def test_clean_programming_error_keeps_outer_wrapper_without_llm_fallback() -> None:
    original = RuntimeError("unexpected clean implementation error")

    class BrokenClean(_FlowClient):
        async def complete_text(
            self,
            invocation: LLMInvocation,
            messages: Sequence[ChatMessage],
        ) -> str:
            await self._record_call(invocation.model, messages[-1]["content"])
            raise original

    store = URLStore()
    url = normalize_url("https://example.com/clean-error")
    await store.admit_candidate(url, "known", raw_content="original raw")
    primary = BrokenClean()
    backup = FakeLLMClient("public")
    web = FakeURLFetchProvider("web")
    fetch = _build(store, primary, [web], backup)

    with pytest.raises(ExecutionFailure) as caught:
        await fetch.url_fetch(URLFetchRequest(str(url)))
    assert (caught.value.code, caught.value.message) == (
        ErrorCode.LLM_STAGE_FAILED,
        "Content-clean LLM stage failed",
    )
    assert caught.value.__cause__ is original
    record = store.get(url)
    assert record is not None
    assert (record.status, record.raw_content, record.content) == (
        URLStatus.NEED_CLEAN,
        "original raw",
        "",
    )
    assert [m for m, _ in primary.calls] == ["judge-model", "clean-model"]
    assert backup.text_calls == [] and backup.json_calls == [] and web.calls == []


@pytest.mark.parametrize("safety_ok", [True, False])
async def test_baiduqianfan_agentic_raw_content_uses_existing_clean_and_safety_pipeline(
    tmp_path: Path,
    safety_ok: bool,
) -> None:
    raw_content = "Original page text with useful factual information."
    web_http = RecordingJsonExecutor([{"references": []}])
    agentic_http = RecordingJsonExecutor(
        [
            {
                "web_page_result": {
                    "web_pages": [
                        {
                            "url": "https://example.com/agentic-body",
                            "title": "Original page",
                            "snippet": "Admitted abstract",
                            "content": raw_content,
                        }
                    ]
                }
            },
        ]
    )
    name = "baiduqianfan"
    secret = SecretValue("sample")
    adapters = NativeAdapters(
        {
            ("web_search", "web"): WebSearch(name=name, secret=secret, http_executor=web_http),
            ("agentic_search", "web"): AgenticSearch(
                name=name, secret=secret, http_executor=agentic_http
            ),
        }
    )
    pool = CredentialPool("native", name, [CredentialMember(adapters)])
    store = URLStore()
    client = _FlowClient()
    client.safety_ok = safety_ok
    search = SearchExecutor(
        search_view=native_view(pool, {"web_search": {}, "agentic_search": {}}, interface="web"),
        store=store,
        result_writer=ResultWriter(tmp_path / "results"),
    )

    await search.search(SearchRequest(keywords=("query",)), request_id="17171717")
    assert len(web_http.requests) == len(agentic_http.requests) == 1

    url = normalize_url("https://example.com/agentic-body")
    snapshot = store.get(url)
    assert snapshot is not None and snapshot.abstract == "Admitted abstract"
    assert (snapshot.raw_content, snapshot.content) == (raw_content, "")
    assert snapshot.status is URLStatus.NEED_JUDGE
    assert client.calls == []

    webpage_fetch = FakeURLFetchProvider(
        "webpage-fetch",
        failure=ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "Unexpected webpage fetch"),
    )
    fetch = _build(store, client, [webpage_fetch])

    result = await fetch.url_fetch(URLFetchRequest(str(url)))

    assert result == ("cleaned body" if safety_ok else UNAVAILABLE_MESSAGE)
    assert [model for model, _ in client.calls] == ["judge-model", "clean-model", "safety-model"]
    assert raw_content in client.calls[1][1]
    assert "cleaned body" in client.calls[2][1]
    assert webpage_fetch.calls == []
    assert len(web_http.requests) == len(agentic_http.requests) == 1
    refreshed = store.get(url)
    assert refreshed is not None
    assert refreshed.raw_content == raw_content
    assert refreshed.content == "cleaned body"
    assert refreshed.status is (URLStatus.READY if safety_ok else URLStatus.UNAVAILABLE)
    if not safety_ok:
        assert raw_content not in result and "cleaned body" not in result
        assert await fetch.url_fetch(URLFetchRequest(str(url))) == UNAVAILABLE_MESSAGE
        assert len(client.calls) == 3


@pytest.mark.parametrize(
    ("status", "raw", "content", "models"),
    [
        (URLStatus.NEED_FETCH, "provider raw", "", ["judge-model", "clean-model", "safety-model"]),
        (URLStatus.NEED_FETCH, "provider raw", "provider clean", ["judge-model", "safety-model"]),
        (URLStatus.NEED_JUDGE, "cached raw", "", ["judge-model", "clean-model", "safety-model"]),
        (URLStatus.NEED_JUDGE, "", "cached clean", ["judge-model", "safety-model"]),
        (URLStatus.NEED_JUDGE, "cached raw", "cached clean", ["judge-model", "safety-model"]),
        (URLStatus.NEED_CLEAN, "accepted raw", "", ["clean-model", "safety-model"]),
        (URLStatus.NEED_SAFETY, "accepted raw", "clean", ["safety-model"]),
        (URLStatus.READY, "accepted raw", "clean", []),
        (URLStatus.UNAVAILABLE, "accepted raw", "unsafe", []),
    ],
)
async def test_fetch_resumes_from_url_status(
    status: URLStatus, raw: str, content: str, models: list[str]
) -> None:
    store = URLStore()
    url = normalize_url("https://example.com/state")
    if status is URLStatus.NEED_JUDGE:
        snapshot = await store.admit_candidate(url, "known", raw_content=raw, content=content)
    else:
        snapshot = store.admit(url, "known")
        async with store.serialization(url):
            if status is not URLStatus.NEED_FETCH:
                snapshot = store.accept_candidate(url, raw_content=raw, content=content)
            if status is URLStatus.READY:
                snapshot = store.mark_ready(url)
            elif status is URLStatus.UNAVAILABLE:
                snapshot = store.mark_unavailable(url)
    assert snapshot.status is status

    client = _FlowClient()
    provider = FakeURLFetchProvider("fetch", URLFetchCandidate(raw_content=raw, content=content))
    fetch = _build(store, client, [provider])
    result = await fetch.url_fetch(URLFetchRequest(str(url)))
    assert [model for model, _ in client.calls] == models
    assert provider.calls == ([url] if status is URLStatus.NEED_FETCH else [])

    final = store.get(url)
    assert final is not None
    if status is URLStatus.UNAVAILABLE:
        assert result == UNAVAILABLE_MESSAGE
        assert final is snapshot
    else:
        assert result == (content or "cleaned body")
        assert (final.status, final.raw_content, final.content) == (URLStatus.READY, raw, result)
        for model, prompt in client.calls:
            if model == "judge-model":
                assert prompt.endswith(content or raw)
            elif model == "clean-model":
                assert prompt.endswith(raw)
            else:
                assert prompt.endswith(result)


@pytest.mark.parametrize("rejection", ["cheap", "judge"])
async def test_cached_rejection_replaces_whole_pair_in_same_fetch(
    monkeypatch: pytest.MonkeyPatch, rejection: str
) -> None:
    store = URLStore()
    url = normalize_url("https://example.com/replacement")
    await store.admit_candidate(url, "known", raw_content="old raw", content="semantic-reject")
    if rejection == "cheap":
        monkeypatch.setattr(fetch_module, "cheap_check", lambda candidate: False)
    client = _FlowClient()
    provider = FakeURLFetchProvider("replacement", URLFetchCandidate(raw_content="fresh raw"))

    assert (
        await _build(store, client, [provider]).url_fetch(URLFetchRequest(str(url)))
        == "cleaned body"
    )

    models = [model for model, _ in client.calls]
    expected = ["judge-model"] if rejection == "judge" else []
    assert models == [*expected, "judge-model", "clean-model", "safety-model"]
    assert client.calls[-3][1].endswith("fresh raw")
    assert client.calls[-2][1].endswith("fresh raw")
    assert provider.calls == [url]
    snapshot = store.get(url)
    assert snapshot is not None
    assert (snapshot.status, snapshot.raw_content, snapshot.content) == (
        URLStatus.READY,
        "fresh raw",
        "cleaned body",
    )


@pytest.mark.parametrize("with_provider", [False, True])
async def test_cached_rejection_then_fetch_execution_failure_is_recoverable(
    with_provider: bool,
) -> None:
    store = URLStore()
    url = normalize_url("https://example.com/recover")
    await store.admit_candidate(url, "known", raw_content="old raw", content="semantic-reject")
    provider = FakeURLFetchProvider(
        "offline", failure=ExecutionFailure(ErrorCode.PROTOCOL_ERROR, "provider execution")
    )
    client = _FlowClient()
    client.fail_model = "judge-model"
    backup = FakeLLMClient("public", json_result={"ok": False, "reason": "rejected"})
    spare = FakeLLMClient("spare")
    fetch = _build(store, client, [provider] if with_provider else [], backup, spare)

    with pytest.raises(ExecutionFailure) as failure:
        await fetch.url_fetch(URLFetchRequest(str(url)))
    assert failure.value.code is (
        ErrorCode.ALL_PROVIDERS_FAILED if with_provider else ErrorCode.NO_URL_FETCH_PROVIDERS
    )
    if with_provider:
        assert failure.value.message == "All URL fetch provider pipelines failed"
        assert failure.value.__cause__ is provider.failure
    snapshot = store.get(url)
    assert snapshot is not None
    assert (snapshot.status, snapshot.raw_content, snapshot.content) == (
        URLStatus.NEED_FETCH,
        "",
        "",
    )
    assert provider.calls == ([url] if with_provider else [])
    assert [model for model, _ in client.calls] == ["judge-model"]
    assert client.calls[0][1].endswith("semantic-reject")

    [(_, messages)] = backup.json_calls
    assert messages[-1]["content"] == client.calls[0][1]
    assert spare.json_calls == [] and spare.text_calls == []
    client.fail_model = ""

    await store.admit_candidate(url, "new abstract", content="new content")
    assert await fetch.url_fetch(URLFetchRequest(str(url))) == "new content"
    assert [model for model, _ in client.calls[1:]] == ["judge-model", "safety-model"]


_GeneratedSource = tuple[BoundInstance, FakeLLMClient]


def _body_llm(client: FakeLLMClient) -> BoundInstance:
    settings = {
        "type": "llm",
        "instances": [
            {
                "protocol": "openai",
                "endpoint": "chat_completions",
                "name": "reader",
                "interface": "fetch",
                "model": "body",
                "enabled": True,
            }
        ],
    }
    [provider] = declare({"providers": {client.name: settings}})
    [item] = provider.instances
    return BoundInstance(item, pooled_test_llm(client, CapacityGate(1)))


@pytest.fixture(params=["llm", "agent"])
def generated_source(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> _GeneratedSource:
    source = FakeLLMClient(
        "first" if request.param == "llm" else "antigravity", text_result="## Unavailable"
    )
    if request.param == "llm":
        return _body_llm(source), source

    async def launch(model: str, prepared: PreparedInput, **kwargs: object) -> str:
        prompt = {"role": "user", "content": prepared.content.decode("utf-8")}
        return await source.complete_text(LLMInvocation(source.name, model), [prompt])

    monkeypatch.setattr("agent_search_gateway.providers.agent.runner.run_antigravity", launch)
    settings = {
        "command": "unused",
        "max_concurrency": 1,
        "timeout_seconds": 1,
        "instances": [{"name": "reader", "interface": "fetch", "model": "body", "enabled": True}],
    }
    [provider] = declare({"providers": {source.name: settings}})
    [item] = provider.instances
    assert provider.agent is not None
    runner = AntigravityRunner(
        provider.agent,
        CapacityGate(1),
        request_timeout_seconds=1,
        prompt_max_bytes=100_000,
    )
    return BoundInstance(item, runner), source


@pytest.mark.parametrize("code", [ErrorCode.PROTOCOL_ERROR, ErrorCode.ALL_PROVIDERS_FAILED])
async def test_new_judge_failure_after_unavailable_leaves_need_fetch(
    generated_source: _GeneratedSource,
    code: ErrorCode,
) -> None:
    first, source = generated_source
    second = FakeLLMClient("second", text_result="## Content\nunapproved")
    third = FakeLLMClient("third", text_result="## Content\nunused")
    store = URLStore()
    url = normalize_url("https://example.com/new-judge")
    client = _FlowClient()
    client.fail_model = "judge-model"
    failure = ExecutionFailure(
        code, "decision failed", reason="upstream_protocol_error", diagnostics={"http_status": 502}
    )
    backup = FakeLLMClient("backup", failure=failure)
    stages = _flow_stages(client, backup)
    fetch = fetch_workflow(store, stages, first, _body_llm(second), _body_llm(third))

    with pytest.raises(ExecutionFailure) as caught:
        await fetch.url_fetch(URLFetchRequest(str(url)))
    assert (caught.value.code, caught.value.reason) == (code, failure.reason)
    assert caught.value.diagnostics == {"http_status": 502}
    pending = store.get(url)
    assert pending is not None
    assert (pending.status, pending.raw_content, pending.content) == (URLStatus.NEED_FETCH, "", "")
    assert len(source.text_calls) == len(second.text_calls) == len(backup.json_calls) == 1
    assert not third.text_calls
    assert [model for model, _ in client.calls] == ["judge-model"]
    assert client.calls[0][1].endswith("unapproved")

    second.text_result = "## Content\nreplacement"
    client.fail_model = ""
    assert await fetch.url_fetch(URLFetchRequest(str(url))) == "replacement"
    ready = store.get(url)
    assert ready is not None
    assert (ready.status, ready.raw_content, ready.content) == (
        URLStatus.READY,
        "replacement",
        "replacement",
    )
    assert len(source.text_calls) == len(second.text_calls) == 2
    assert not third.text_calls and len(backup.json_calls) == 1
    assert [model for model, _ in client.calls] == ["judge-model", "judge-model", "safety-model"]


async def test_generated_unavailable_falls_back_and_caches_only_approved_body(
    generated_source: _GeneratedSource,
) -> None:
    first, source = generated_source
    second = FakeLLMClient("second", text_result="## Content\naccepted")
    store = URLStore()
    url = normalize_url("https://example.com/replacement")
    client = _FlowClient()
    stages = _flow_stages(client)
    fetch = fetch_workflow(store, stages, first, _body_llm(second))

    assert await fetch.url_fetch(URLFetchRequest(str(url))) == "accepted"
    ready = store.get(url)
    assert ready is not None
    assert (ready.status, ready.raw_content, ready.content) == (
        URLStatus.READY,
        "accepted",
        "accepted",
    )
    assert await fetch.url_fetch(URLFetchRequest(str(url))) == "accepted"
    assert len(source.text_calls) == len(second.text_calls) == 1
    assert [model for model, _ in client.calls] == ["judge-model", "safety-model"]
    assert all(prompt.endswith("accepted") for _, prompt in client.calls)


def _request_timeout() -> ExecutionFailure:
    return ExecutionFailure(
        ErrorCode.ALL_PROVIDERS_FAILED, "request timed out", reason="request_timeout"
    )


@pytest.mark.parametrize("rejection", ["unavailable", "cheap", "judge"])
async def test_generated_rejection_and_timeout_stay_unavailable(
    generated_source: _GeneratedSource,
    rejection: str,
) -> None:
    first, source = generated_source
    timeout = _request_timeout()
    if rejection == "cheap":
        # The Markdown parser rejects blank content before cheap_check. A native
        # candidate can reach that check, followed by a generated request timeout.
        native = FakeURLFetchProvider("web", URLFetchCandidate(raw_content="  "))
        source.failure = timeout
    else:
        native = FakeURLFetchProvider("web", failure=timeout)
        if rejection == "judge":
            source.text_result = "## Content\nsemantic-reject"
    web = pooled_web(native, CapacityGate(1), adapter_key=("fetch", "fetch"))
    store = URLStore()
    url = normalize_url("https://example.com/rejected")
    client = _FlowClient()
    stages = _flow_stages(client)
    sources = (web, first) if rejection == "cheap" else (first, web)
    fetch = fetch_workflow(store, stages, *sources)

    assert await fetch.url_fetch(URLFetchRequest(str(url))) == UNAVAILABLE_MESSAGE
    record = store.get(url)
    assert record is not None
    assert (record.status, record.raw_content, record.content) == (URLStatus.UNAVAILABLE, "", "")
    assert await fetch.url_fetch(URLFetchRequest(str(url), "focus")) == UNAVAILABLE_MESSAGE
    assert len(source.text_calls) == 1 and native.calls == [url]
    assert [model for model, _ in client.calls] == (["judge-model"] if rejection == "judge" else [])


async def test_generated_format_error_and_timeout_allow_independent_retry(
    generated_source: _GeneratedSource,
) -> None:
    first, source = generated_source
    source.text_result = "## Content\n  "
    native = FakeURLFetchProvider("web", failure=_request_timeout())
    store = URLStore()
    url = normalize_url("https://example.com/format-error")
    client = _FlowClient()
    stages = _flow_stages(client)
    fetch = fetch_workflow(
        store, stages, first, pooled_web(native, CapacityGate(1), adapter_key=("fetch", "fetch"))
    )

    with pytest.raises(ExecutionFailure) as caught:
        await fetch.url_fetch(URLFetchRequest(str(url)))
    assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    pending = store.get(url)
    assert pending is not None
    assert (pending.status, pending.raw_content, pending.content) == (URLStatus.NEED_FETCH, "", "")
    assert len(source.text_calls) == 1 and native.calls == [url] and not client.calls

    source.text_result = "## Content\nrecovered"
    assert await fetch.url_fetch(URLFetchRequest(str(url))) == "recovered"
    assert len(source.text_calls) == 2 and native.calls == [url]
    assert [model for model, _ in client.calls] == ["judge-model", "safety-model"]


@pytest.mark.parametrize("source", ["cheap", "fetch", "safety"])
async def test_explicit_rejection_stays_unavailable(
    fetch_entry: tuple[URLStore, NormalizedURL], source: str
) -> None:
    store, url = fetch_entry
    client = _FlowClient()
    client.safety_ok = False
    raw = {"cheap": "  ", "fetch": "semantic-reject", "safety": "accepted raw"}[source]
    provider = FakeURLFetchProvider("fetch", URLFetchCandidate(raw_content=raw))
    offline = FakeURLFetchProvider(
        "offline", failure=ExecutionFailure(ErrorCode.PROTOCOL_ERROR, "offline")
    )
    spare = FakeLLMClient("spare")
    fetch = _build(store, client, [provider, offline], spare)

    assert await fetch.url_fetch(URLFetchRequest(str(url), "focus")) == UNAVAILABLE_MESSAGE
    snapshot = store.get(url)
    assert snapshot is not None and snapshot.status is URLStatus.UNAVAILABLE
    expected_pair = (raw, client.clean_output) if source == "safety" else ("", "")
    assert (snapshot.raw_content, snapshot.content) == expected_pair
    refreshed = await store.admit_candidate(url, "again", content="other")
    if snapshot.abstract:
        assert refreshed is snapshot
    assert (refreshed.status, refreshed.raw_content, refreshed.content) == (
        URLStatus.UNAVAILABLE,
        *expected_pair,
    )
    for focus in (None, "focus"):
        assert await fetch.url_fetch(URLFetchRequest(str(url), focus)) == UNAVAILABLE_MESSAGE
    assert provider.calls == [url]
    assert offline.calls == ([] if source == "safety" else [url])
    expected_stages = {
        "cheap": [],
        "fetch": ["judge-model"],
        "safety": ["judge-model", "clean-model", "safety-model"],
    }
    assert [model for model, _ in client.calls] == expected_stages[source]
    assert spare.json_calls == spare.text_calls == []


@pytest.mark.parametrize(
    ("failed_model", "pending", "content", "retry"),
    [
        ("judge-model", URLStatus.NEED_JUDGE, "cached content", ["judge-model", "safety-model"]),
        ("clean-model", URLStatus.NEED_CLEAN, "", ["clean-model", "safety-model"]),
        ("blank-clean", URLStatus.NEED_CLEAN, "", ["clean-model", "safety-model"]),
        ("invalid-clean", URLStatus.NEED_CLEAN, "", ["clean-model", "safety-model"]),
        ("safety-model", URLStatus.NEED_SAFETY, "cleaned body", ["safety-model"]),
    ],
)
async def test_url_status_stage_failure_resumes_at_first_unfinished_stage(
    failed_model: str, pending: URLStatus, content: str, retry: list[str]
) -> None:
    store = URLStore()
    url = normalize_url("https://example.com/stage-failure")
    client = _FlowClient()
    client.fail_model = failed_model
    if failed_model == "blank-clean":
        client.clean_output = "   "
    elif failed_model == "invalid-clean":
        client.clean_output = cast(str, b"unexpected bytes")
    provider = FakeURLFetchProvider("fetch", URLFetchCandidate(raw_content="initial raw"))
    if pending is URLStatus.NEED_JUDGE:
        await store.admit_candidate(url, "known", raw_content="initial raw", content=content)
    else:
        store.admit(url, "known")
    fetch = _build(store, client, [provider])

    with pytest.raises(ExecutionFailure) as failure:
        await fetch.url_fetch(URLFetchRequest(str(url)))
    assert failure.value.code is ErrorCode.LLM_STAGE_FAILED
    if failed_model == "judge-model":
        cause = failure.value.__cause__
        assert isinstance(cause, ExecutionFailure)
        assert cause.code is ErrorCode.ALL_PROVIDERS_FAILED
    snapshot = store.get(url)
    assert snapshot is not None
    assert (snapshot.status, snapshot.raw_content, snapshot.content) == (
        pending,
        "initial raw",
        content,
    )
    stages = ["judge-model", "clean-model", "safety-model"]
    assert [model for model, _ in client.calls] == stages[: stages.index(retry[0]) + 1]

    client.calls.clear()
    client.fail_model = ""
    client.clean_output = "cleaned body"
    assert await fetch.url_fetch(URLFetchRequest(str(url))) == (content or "cleaned body")
    assert [model for model, _ in client.calls] == retry
    assert provider.calls == ([] if pending is URLStatus.NEED_JUDGE else [url])


@pytest.mark.parametrize(
    ("interrupted", "after_result", "pending", "content", "retry_from"),
    [
        ("judge-model", False, URLStatus.NEED_JUDGE, "", "judge-model"),
        ("clean-model", False, URLStatus.NEED_CLEAN, "", "clean-model"),
        ("safety-model", False, URLStatus.NEED_SAFETY, "cleaned body", "safety-model"),
        ("focus-model", False, URLStatus.READY, "cleaned body", "focus-model"),
        ("judge-model", True, URLStatus.NEED_CLEAN, "", "clean-model"),
        ("clean-model", True, URLStatus.NEED_SAFETY, "cleaned body", "safety-model"),
        ("safety-model", True, URLStatus.READY, "cleaned body", "focus-model"),
    ],
)
@pytest.mark.parametrize("cached", [False, True], ids=["direct", "search-candidate"])
async def test_stage_cancellation_preserves_last_committed_status(
    interrupted: str,
    after_result: bool,
    pending: URLStatus,
    content: str,
    retry_from: str,
    cached: bool,
) -> None:
    store = URLStore()
    url = normalize_url("https://example.com/cancel-stage")
    if cached:
        await store.admit_candidate(url, "known", raw_content="original raw")
    elif interrupted == "judge-model" and not after_result:
        pending = URLStatus.NEED_FETCH
    provider = FakeURLFetchProvider("fetch", URLFetchCandidate(raw_content="original raw"))
    client = _FlowClient()
    entered, release = client.pause(interrupted)
    backup = FakeLLMClient("public")
    fetch = _build(store, client, [provider], backup)
    stages = ["judge-model", "clean-model", "safety-model", "focus-model"]

    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        request = tasks.create_task(fetch.url_fetch(URLFetchRequest(str(url), "pricing")))
        await entered.wait()
        if after_result:
            # The next stage starts only after the previous result is committed.
            next_entered, next_release = client.pause(retry_from)
            release.set()
            await next_entered.wait()
            request.cancel()
        else:
            next_release = release
            request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request

    record = store.get(url)
    assert record is not None
    saved_raw = "" if pending is URLStatus.NEED_FETCH else "original raw"
    assert (record.status, record.raw_content, record.content) == (pending, saved_raw, content)
    initial_calls = [] if cached else [url]
    assert provider.calls == initial_calls
    assert backup.json_calls == [] and backup.text_calls == []
    attempted = [model for model, _ in client.calls]
    through_interruption = stages[: stages.index(interrupted) + 1]
    if after_result:
        assert attempted == [*through_interruption, retry_from]
    else:
        assert attempted == through_interruption

    client.calls.clear()
    next_release.set()
    async with asyncio.timeout(5):
        assert await fetch.url_fetch(URLFetchRequest(str(url), "pricing")) == "summary-1"
    assert [model for model, _ in client.calls] == stages[stages.index(retry_from) :]
    assert provider.calls == initial_calls + ([url] if pending is URLStatus.NEED_FETCH else [])
    final = store.get(url)
    assert final is not None
    assert (final.status, final.raw_content, final.content) == (
        URLStatus.READY,
        "original raw",
        "cleaned body",
    )


@pytest.mark.parametrize("direct", [False, True], ids=["ready", "direct"])
async def test_ready_focus_failure_does_not_fallback_to_full_content(direct: bool) -> None:
    store = URLStore()
    url = normalize_url("https://example.com/focus")
    if not direct:
        store.admit(url, "known")
        async with store.serialization(url):
            store.accept_candidate(url, content="full body")
            store.mark_ready(url)
    client = _FlowClient()
    provider = FakeURLFetchProvider(
        "fetch", URLFetchCandidate(raw_content="raw page", content="full body")
    )
    fetch = _build(store, client, [provider])
    client.fail_model = "focus-model"
    original = store.get(url)

    with pytest.raises(ExecutionFailure) as failure:
        await fetch.url_fetch(URLFetchRequest(str(url), "pricing"))
    assert failure.value.code is ErrorCode.LLM_STAGE_FAILED
    assert "full body" not in str(failure.value)
    ready = store.get(url)
    assert ready is not None and (ready.status, ready.content) == (URLStatus.READY, "full body")
    if original is not None:
        assert ready is original

    client.fail_model = ""
    assert await fetch.url_fetch(URLFetchRequest(str(url), "   ")) == "full body"
    assert await fetch.url_fetch(URLFetchRequest(str(url), "pricing")) == "summary-1"
    assert await fetch.url_fetch(URLFetchRequest(str(url), "pricing")) == "summary-2"
    prepared = ["judge-model", "safety-model"] if direct else []
    assert [model for model, _ in client.calls] == prepared + ["focus-model"] * 3
    assert all(prompt.endswith("full body") for _, prompt in client.calls)
    assert provider.calls == ([url] if direct else [])
    assert store.get(url) is ready


_LANDING = normalize_url("https://arxiv.org/abs/2402.54321")
_PDF = normalize_url("https://arxiv.org/pdf/2402.54321v2.pdf")
_PAPER = "  Extracted text from the paper.\n"
_PAGE = "  # Recovered Markdown\n\nA readable page.\n"


class _PaperFlow:
    """Run both Web adapters, their pools and the Fetch pipeline against scripted I/O."""

    def __init__(self, http: httpx.AsyncClient) -> None:
        self.store = URLStore()
        self.client = _FlowClient()
        self.stages = _flow_stages(self.client)
        self.gate = CapacityGate(1)
        self.paper = _PAPER
        self.page: str | None = _PAGE
        self.requests: list[httpx.Request] = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.http = http
        executor = HttpExecutor(http, RetryPolicy(2, 0, 0, 5), provider_name="epochal")
        secret = SecretValue("synthetic")
        self.epochal = EpochalFetch(
            name="epochal", api_url="https://live.test", secret=secret, http_executor=executor
        )
        self.search = EpochalSearch(
            name="epochal", api_url="https://live.test", secret=secret, http_executor=executor
        )

    async def respond(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/mcp":
            self.entered.set()
            await self.release.wait()
            return tool_response(request, self.paper)
        if request.url.path == "/v1/search":
            return httpx.Response(200, json={"results": [{"url": _LANDING, "title": "Web hit"}]})
        if self.page is None:
            return httpx.Response(
                200,
                json={"status": "error", "page_error": {"status": 503}, "content": "deceptive"},
            )
        return httpx.Response(200, json={"status": "success", "content": self.page})

    def build(
        self, *, alpha_only: bool = False, epochal_first: bool = False, keys: int = 1
    ) -> FetchWorkflow:
        members: list[CredentialMember[NativeAdapters]] = []
        for index in range(keys):
            adapter = AlphaXivFetchAdapter(
                name="alphaxiv",
                api_url="https://papers.test/mcp",
                secret=SecretValue(f"synthetic-{index}"),
                http_executor=HttpExecutor(
                    self.http, RetryPolicy(2, 0, 0, 5), provider_name="alphaxiv"
                ),
            )
            members.append(
                CredentialMember(
                    NativeAdapters({("get_paper_content", "fetch"): adapter}),
                    self.gate if not index else CapacityGate(1),
                )
            )
        alpha = PooledWebProvider(
            CredentialPool("web", "alphaxiv", members),
            key=InstanceKey("alphaxiv", "get_paper_content"),
            adapter_key=("get_paper_content", "fetch"),
            policies={"fetch": AlphaXivFetchAdapter.fetch_policy},
            supports_url=AlphaXivFetchAdapter.supports_url,
        )
        providers = [alpha]
        if not alpha_only:
            providers.append(
                pooled_web(
                    self.epochal,
                    policies={"fetch": self.epochal.fetch_policy},
                    adapter_key=("fetch", "fetch"),
                )
            )
        if epochal_first:
            providers.reverse()
        return fetch_workflow(self.store, self.stages, *providers)

    @property
    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]


@pytest.fixture
async def paper_flow() -> AsyncIterator[_PaperFlow]:
    async def respond(request: httpx.Request) -> httpx.Response:
        return await flow.respond(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        flow = _PaperFlow(http)
        yield flow
        assert flow.gate.in_use == 0


@pytest.mark.parametrize("source", ["direct", "landing", "web"])
async def test_missing_paper_falls_back_without_judging_the_notice(
    paper_flow: _PaperFlow, source: str
) -> None:
    flow = paper_flow
    if source == "landing":
        flow.store.admit(_LANDING, "Paper abstract")
    elif source == "web":
        (hit,) = await flow.search.search("paper")
        flow.store.admit(normalize_url(hit.url), hit.title)
    fixture = Path(__file__).parents[1] / "fixtures" / "providers" / "alphaxiv" / "content.json"
    flow.paper = json.loads(fixture.read_text())["missing_paper"]
    fetch = flow.build()

    assert await fetch.url_fetch(URLFetchRequest(_LANDING)) == _PAGE
    assert flow.paths == (["/v1/search"] if source == "web" else []) + ["/mcp", "/v1/fetch"]
    assert read_call(flow.requests[-2]).arguments == {"url": _LANDING, "fullText": True}
    assert json.loads(flow.requests[-1].content) == {"url": _LANDING}
    assert [model for model, _ in flow.client.calls] == ["judge-model", "safety-model"]
    for _, prompt in flow.client.calls:
        assert prompt.endswith(_PAGE) and flow.paper not in prompt
    record = flow.store.get(_LANDING)
    assert record is not None and record.status is URLStatus.READY
    assert record.raw_content == record.content == _PAGE
    assert await fetch.url_fetch(URLFetchRequest(_LANDING)) == _PAGE
    assert flow.paths.count("/mcp") == flow.paths.count("/v1/fetch") == 1
    assert len(flow.client.calls) == 2


@pytest.mark.parametrize(
    "url",
    [
        "https://publisher.test/file.pdf",
        "https://doi.org/10.1234/2402.54321",
        "https://www.example.test/",
        "https://arxiv.org.lookalike.test/abs/2402.54321",
        str(httpx.URL(_LANDING, username="user")),
        "https://arxiv.org:9999/abs/2402.54321",
        "https://arxiv.org/abs/2402.54321?more=true",
        "https://arxiv.org/abs%2f2402.54321",
        "https://alphaxiv.org/pdf/2402.54321",
    ],
)
async def test_ineligible_paper_skips_capacity_and_remains_retryable(
    paper_flow: _PaperFlow, url: str
) -> None:
    flow = paper_flow
    with pytest.raises(ExecutionFailure) as caught:
        await flow.build(alpha_only=True).url_fetch(URLFetchRequest(url))
    assert caught.value.code is ErrorCode.NO_URL_FETCH_PROVIDERS
    pending = flow.store.get(normalize_url(url))
    assert pending is not None and pending.status is URLStatus.NEED_FETCH
    assert not flow.paths and not flow.client.calls
    assert await flow.build().url_fetch(URLFetchRequest(url)) == _PAGE
    assert flow.gate.max_observed_in_use == 0
    assert flow.paths == ["/v1/fetch"]
    assert json.loads(flow.requests[0].content) == {"url": url}


async def test_eligible_paper_respects_existing_order_and_capacity(paper_flow: _PaperFlow) -> None:
    flow = paper_flow
    assert await flow.build(epochal_first=True).url_fetch(URLFetchRequest(_LANDING)) == _PAGE
    assert flow.gate.max_observed_in_use == 0
    async with asyncio.timeout(5), flow.gate.lease():
        assert await flow.build().url_fetch(URLFetchRequest(_PDF)) == _PAGE
    assert flow.paths == ["/v1/fetch", "/v1/fetch"]
    assert [json.loads(r.content)["url"] for r in flow.requests] == [_LANDING, _PDF]


async def test_paper_and_page_execution_errors_preserve_retry_boundary(
    paper_flow: _PaperFlow,
) -> None:
    flow = paper_flow
    flow.paper = "  "
    flow.page = None
    fetch = flow.build(keys=2)
    with pytest.raises(ExecutionFailure) as caught:
        await fetch.url_fetch(URLFetchRequest(_LANDING))
    assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    pending = flow.store.get(_LANDING)
    assert pending is not None and pending.status is URLStatus.NEED_FETCH
    assert not pending.raw_content and not pending.content and not flow.client.calls
    flow.paper = _PAPER
    assert await fetch.url_fetch(URLFetchRequest(_LANDING)) == _PAPER
    assert flow.paths == ["/mcp", "/mcp", "/v1/fetch", "/mcp"]
    assert [r.headers["Authorization"] for r in flow.requests[:2]] == [
        "Bearer synthetic-0",
        "Bearer synthetic-1",
    ]
    assert [model for model, _ in flow.client.calls] == ["judge-model", "safety-model"]


@pytest.mark.parametrize("decision", ["judge", "judge_and_page_error", "safety"])
async def test_paper_rejection_precedence_and_cached_options(
    paper_flow: _PaperFlow, decision: str
) -> None:
    flow = paper_flow
    if decision == "safety":
        flow.client.safety_ok = False
    else:
        flow.paper = "semantic-reject"
        if decision == "judge_and_page_error":
            flow.page = None

    fetch = flow.build()
    expected = _PAGE if decision == "judge" else UNAVAILABLE_MESSAGE
    assert await fetch.url_fetch(URLFetchRequest(_LANDING)) == expected
    record = flow.store.get(_LANDING)
    assert record is not None
    assert record.status is (URLStatus.READY if decision == "judge" else URLStatus.UNAVAILABLE)
    calls = flow.client.calls.copy()
    with pytest.raises(InputFailure) as caught:
        await fetch.url_fetch(
            URLFetchRequest(
                _LANDING, options={"alphaxiv": FetchOverrides(extra_body={"fullText": True})}
            )
        )
    assert caught.value.code is ErrorCode.BAD_REQUEST
    assert await fetch.url_fetch(URLFetchRequest(_LANDING)) == expected
    assert flow.client.calls == calls
    assert flow.paths == (["/mcp"] if decision == "safety" else ["/mcp", "/v1/fetch"])


@pytest.mark.parametrize(
    ("model", "status", "sends"),
    [
        ("judge-model", URLStatus.NEED_FETCH, 2),
        ("safety-model", URLStatus.NEED_SAFETY, 1),
        ("focus-model", URLStatus.READY, 1),
    ],
)
async def test_paper_llm_failure_resumes_without_provider_fallback(
    paper_flow: _PaperFlow, model: str, status: URLStatus, sends: int
) -> None:
    flow = paper_flow
    fetch = flow.build()
    if model == "judge-model":
        flow.client.invalid_judge_reply = True
    else:
        flow.client.fail_model = model
    with pytest.raises(ExecutionFailure) as caught:
        await fetch.url_fetch(URLFetchRequest(_PDF, "methods"))
    assert caught.value.code is ErrorCode.LLM_STAGE_FAILED
    record = flow.store.get(_PDF)
    assert record is not None and record.status is status
    flow.client.fail_model = ""
    flow.client.invalid_judge_reply = False
    assert await fetch.url_fetch(URLFetchRequest(_PDF, "methods")) == "summary-1"
    assert await fetch.url_fetch(URLFetchRequest(_PDF)) == _PAPER
    assert flow.paths == ["/mcp"] * sends
    assert all(read_call(request).arguments["url"] == _PDF for request in flow.requests)


@pytest.mark.parametrize("cancel", [False, True])
async def test_paper_singleflight_settles_before_reusing_capacity(
    paper_flow: _PaperFlow, cancel: bool, caplog: pytest.LogCaptureFixture
) -> None:
    flow = paper_flow
    fetch = flow.build()
    flow.release.clear()
    joined = asyncio.Event()
    distinct = asyncio.Event()

    def observe(record: logging.LogRecord) -> bool:
        name = getattr(record, "gateway_event", None)
        if name == "singleflight_joined":
            joined.set()
        if name == "singleflight_leader" and joined.is_set():
            distinct.set()
        return True

    caplog.set_level(logging.DEBUG)
    caplog.handler.addFilter(observe)
    try:
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            leader = tasks.create_task(fetch.url_fetch(URLFetchRequest(_PDF, " methods ")))
            await flow.entered.wait()
            follower = tasks.create_task(fetch.url_fetch(URLFetchRequest(_PDF, "methods")))
            await joined.wait()
            with pytest.raises(InputFailure):
                await fetch.url_fetch(
                    URLFetchRequest(
                        _PDF,
                        "methods",
                        options={"alphaxiv": FetchOverrides(extra_body={"fullText": False})},
                    )
                )
            assert flow.gate.in_use == 1 and not follower.done()
            if cancel:
                leader.cancel()
                for task in (leader, follower):
                    with pytest.raises(asyncio.CancelledError):
                        await task
                assert flow.gate.in_use == 0 and not flow.client.calls
                flow.release.set()
                assert await fetch.url_fetch(URLFetchRequest(_PDF, "methods")) == "summary-1"
            else:
                other = tasks.create_task(fetch.url_fetch(URLFetchRequest(_PDF, "datasets")))
                await distinct.wait()
                assert not other.done() and flow.paths == ["/mcp"]
                flow.release.set()
                assert await leader == await follower == "summary-1"
                assert await other == "summary-2"
    finally:
        flow.release.set()
        caplog.handler.removeFilter(observe)

    assert flow.paths == ["/mcp"] * (2 if cancel else 1)
    assert await fetch.url_fetch(URLFetchRequest(_PDF)) == _PAPER
    assert flow.client.focus_calls == (1 if cancel else 2)
