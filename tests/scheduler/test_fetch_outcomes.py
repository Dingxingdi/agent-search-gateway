import asyncio
import logging
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from unittest.mock import create_autospec, patch

import httpx
import pytest

from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.contracts.execution import (
    ChatMessage,
    LLMClient,
    LLMInvocation,
    NativeAdapters,
)
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.options import OperationPolicy, PreparedOptions
from agent_search_gateway.contracts.requests import FetchOverrides, URLFetchRequest
from agent_search_gateway.contracts.results import URLFetchCandidate
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.credentials.rate_limit import (
    RateGate,
    ResolvedRatePolicy,
    SelectionBudget,
    consume_initial_rate_budget,
)
from agent_search_gateway.errors import UNAVAILABLE_MESSAGE, ErrorCode, ExecutionFailure
from agent_search_gateway.fetch import sources
from agent_search_gateway.fetch.options import FetchPreflight
from agent_search_gateway.fetch.sources import FetchScheduler
from agent_search_gateway.fetch.workflow import FetchWorkflow
from agent_search_gateway.llm.stages import LLMStages
from agent_search_gateway.observability import DiagnosticText
from agent_search_gateway.observability.request_ids import bind_request_id
from agent_search_gateway.providers.llm.pooled import PooledLLMClient
from agent_search_gateway.providers.native.pooled import PooledWebProvider
from agent_search_gateway.runtime.bindings import BoundInstance
from agent_search_gateway.storage.url_store import URLRecord, URLStatus, URLStore
from agent_search_gateway.url_normalization import NormalizedURL, normalize_url
from tests.support.controlled import ManualClock
from tests.support.fakes import FakeLLMClient, FakeURLFetchProvider, pooled_web
from tests.support.fetch_view import fetch_view
from tests.support.http import llm_text_response
from tests.support.instance_config import PROCESSOR_TOML, declare
from tests.support.instance_gateway import CountingAsyncClient
from tests.support.llm_stages import make_llm_stages, pooled_test_llm, same_model_scheduler
from tests.support.logging import structured_test_logger
from tests.support.mixed_llm import mixed_toml
from tests.support.unified_quotas import quota_runtime


class _JudgeClient:
    name = "judge"

    async def complete_json(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> Mapping[str, object]:
        content = messages[-1]["content"]
        if "judge-execution" in content:
            raise ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "judge failed")
        if "judge-reject" in content:
            return {"ok": False, "reason": "rejected"}
        return {"ok": True}

    async def complete_text(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> str:
        return "unused"

    async def aclose(self) -> None:
        return None


def _scheduler(
    providers: list[FakeURLFetchProvider],
    *,
    logger: logging.Logger | None = None,
    capacities: dict[str, CapacityGate] | None = None,
    rates: dict[str, RateGate] | None = None,
    judge: _JudgeClient | None = None,
    timeout: float = 30,
) -> FetchScheduler:
    invocation = LLMInvocation("judge", "model", {})
    stages = make_llm_stages(
        {"judge": judge or _JudgeClient()},
        judge=invocation,
        safety=invocation,
        content_clean=invocation,
        focus_summary=invocation,
    )
    view = fetch_view(
        *(
            pooled_web(
                p,
                (capacities or {}).get(p.name),
                (rates or {}).get(p.name),
                adapter_key=("fetch", "fetch"),
            )
            for p in providers
        )
    )
    return FetchScheduler(
        view,
        stages,
        logger=logger,
        request_timeout_seconds=timeout,
    )


@pytest.mark.parametrize("response", ["## Unavailable", "## Unavailable\nPRIVATE_PAGE"])
@pytest.mark.parametrize("with_fallback", [False, True])
async def test_generated_fetch_rejection_skips_judge_and_allows_fallback(
    response: str, with_fallback: bool
) -> None:
    from agent_search_gateway.contracts.execution import FetchReservation
    from agent_search_gateway.errors import ParserFailure
    from agent_search_gateway.fetch.parser import parse_fetch_markdown

    class GeneratedProvider(PooledWebProvider):
        async def fetch_reserved(
            self,
            url: NormalizedURL,
            first: FetchReservation,
            budget: SelectionBudget,
            *,
            effective_options: PreparedOptions | None = None,
        ) -> URLFetchCandidate:
            result = await super().fetch_reserved(
                url, first, budget, effective_options=effective_options
            )
            return parse_fetch_markdown(result.raw_content)

    adapter = FakeURLFetchProvider("generated", URLFetchCandidate(response))
    member = CredentialMember(NativeAdapters({("fetch", "fetch"): adapter}), None, None)
    generated = GeneratedProvider(
        CredentialPool("web", adapter.name, [member]),
        key=InstanceKey(adapter.name, "fetch"),
        adapter_key=("fetch", "fetch"),
    )
    providers: list[PooledWebProvider] = [generated]
    later = URLFetchCandidate("later body")
    if with_fallback:
        providers.append(
            pooled_web(FakeURLFetchProvider("later", later), adapter_key=("fetch", "fetch"))
        )
    judge = FakeLLMClient("judge")
    invocation = LLMInvocation("judge", "model", {})
    stages = make_llm_stages(
        {"judge": judge},
        judge=invocation,
        safety=invocation,
        content_clean=invocation,
        focus_summary=invocation,
    )
    scheduler = FetchScheduler(fetch_view(*providers), stages)
    outcome = await scheduler.fetch_until_accepted(
        normalize_url("https://example.org"), prepared={}
    )
    if response == "## Unavailable":
        assert not outcome.failures
        assert outcome.kind == ("accepted" if with_fallback else "semantic_failure")
    else:
        assert len(outcome.failures) == 1
        assert isinstance(outcome.failures[0], ParserFailure)
        assert outcome.kind == ("accepted" if with_fallback else "execution_failure")
    assert outcome.candidate == (later if with_fallback else None)
    assert len(judge.json_calls) == int(with_fallback)
    if with_fallback:
        assert "later body" in judge.json_calls[0][1][-1]["content"]


async def test_busy_chat_pool_yields_to_messages_without_preparing_chat(tmp_path: Path) -> None:
    toml = (
        mixed_toml(fetch="messages")
        + """
[providers.fast]
type = "llm"
credentials = [{api_url = "https://fast.test", api_key_env = "FAST", max_concurrency = 1}]
[[providers.fast.instances]]
name = "page"
interface = "fetch"
protocol = "openai"
endpoint = "chat_completions"
model = "chat"

[[fetch.order]]
provider = "fast"
"""
    )
    env = {"MIXED_A": "first", "MIXED_B": "second", "FAST": "other"}
    paths: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        paths.append(path)
        text = '{"ok":true}' if path == "/v1/responses" else f"## Content\n{path}"
        return llm_text_response(request, text)

    def factory(**kwargs: object) -> CountingAsyncClient:
        return CountingAsyncClient(respond)

    async with quota_runtime(tmp_path, toml, env, factory) as runtime, asyncio.timeout(3):
        fast = runtime.bindings.fetch_view[InstanceKey("fast", "page")].target
        assert isinstance(fast, PooledLLMClient)
        fetch = runtime.fetch_orchestrator.url_fetch
        ticket = await fast.try_reserve()
        assert ticket is not None
        try:
            with patch.object(fast, "prepare_request", wraps=fast.prepare_request) as prepare:
                assert await fetch(URLFetchRequest("https://example.org/a")) == "/v1/messages"
                prepare.assert_not_called()
        finally:
            await ticket.release()
        assert await fetch(URLFetchRequest("https://example.org/b")) == "/v1/chat/completions"

    assert paths == [
        "/v1/messages",
        "/v1/responses",
        "/v1/responses",
        "/v1/chat/completions",
        "/v1/responses",
        "/v1/responses",
    ]


async def test_fetch_scheduler_classifies_execution_semantic_and_accepted_outcomes() -> None:
    url = normalize_url("https://example.com")

    failed = FakeURLFetchProvider(
        "failed",
        failure=ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "provider failed"),
    )
    accepted = FakeURLFetchProvider(
        "accepted",
        URLFetchCandidate(raw_content="raw", content="clean"),
    )
    result = await _scheduler([failed, accepted]).fetch_until_accepted(url, prepared={})
    assert result.kind == "accepted"
    assert result.candidate == URLFetchCandidate("raw", "clean")
    assert len(result.failures) == 1
    assert failed.calls == [url]
    assert accepted.calls == [url]

    malformed = FakeURLFetchProvider("malformed", URLFetchCandidate(raw_content=""))
    malformed_result = await _scheduler([malformed]).fetch_until_accepted(url, prepared={})
    assert malformed_result.kind == "execution_failure"
    assert len(malformed_result.failures) == 1

    cheap_semantic = FakeURLFetchProvider("cheap", URLFetchCandidate(raw_content="   "))
    semantic_result = await _scheduler([cheap_semantic]).fetch_until_accepted(url, prepared={})
    assert semantic_result.kind == "semantic_failure"

    judge_semantic = FakeURLFetchProvider(
        "judge-semantic",
        URLFetchCandidate(raw_content="judge-reject"),
    )
    semantic_result = await _scheduler([judge_semantic]).fetch_until_accepted(url, prepared={})
    assert semantic_result.kind == "semantic_failure"

    judge_execution = FakeURLFetchProvider(
        "judge-execution",
        URLFetchCandidate(raw_content="judge-execution"),
    )
    later_success = FakeURLFetchProvider("later", URLFetchCandidate(raw_content="later-success"))
    with pytest.raises(ExecutionFailure) as caught:
        await _scheduler([judge_execution, later_success]).fetch_until_accepted(url, prepared={})
    assert caught.value.message == "judge failed"
    assert later_success.calls == []

    mixed = await _scheduler(
        [
            FakeURLFetchProvider(
                "bad", failure=ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "bad")
            ),
            FakeURLFetchProvider("semantic", URLFetchCandidate(raw_content="judge-reject")),
        ]
    ).fetch_until_accepted(url, prepared={})
    assert mixed.kind == "semantic_failure"

    first_success = FakeURLFetchProvider("first", URLFetchCandidate(raw_content="first"))
    never_called = FakeURLFetchProvider("never", URLFetchCandidate(raw_content="second"))
    stopped = await _scheduler([first_success, never_called]).fetch_until_accepted(url, prepared={})
    assert stopped.kind == "accepted"
    assert never_called.calls == []


async def test_fetch_scheduler_attributes_judge_dependency_failure_and_stops_fallback() -> None:
    logger, stream = structured_test_logger("tests.fetch.judge-failure")
    invocation = LLMInvocation("judge", "judge-model", {})
    stages = make_llm_stages(
        {"judge": _JudgeClient()},
        judge=invocation,
        safety=invocation,
        content_clean=invocation,
        focus_summary=invocation,
        logger=logger,
    )
    failed_judge = FakeURLFetchProvider(
        "first",
        URLFetchCandidate(raw_content="judge-execution"),
    )
    later = FakeURLFetchProvider("later", URLFetchCandidate(raw_content="later-success"))
    scheduler = FetchScheduler(
        fetch_view(
            pooled_web(failed_judge, adapter_key=("fetch", "fetch")),
            pooled_web(later, adapter_key=("fetch", "fetch")),
        ),
        stages,
        logger=logger,
    )

    with pytest.raises(ExecutionFailure):
        await scheduler.fetch_until_accepted(normalize_url("https://example.com"), prepared={})

    assert later.calls == []
    assert any(
        "event=provider_failed" in line
        and "provider=first" in line
        and "failed_stage=judge" in line
        and "dependency=fetch_llm.judge" in line
        for line in stream.getvalue().splitlines()
    )


async def test_fetch_scheduler_debug_events_cover_fallback_semantics_and_acceptance() -> None:
    logger, stream = structured_test_logger("tests.fetch.scheduler-events")
    invocation = LLMInvocation("judge", "judge-model", {})
    stages = make_llm_stages(
        {"judge": _JudgeClient()},
        judge=invocation,
        safety=invocation,
        content_clean=invocation,
        focus_summary=invocation,
        logger=logger,
    )
    providers = [
        FakeURLFetchProvider(
            "failed",
            failure=ExecutionFailure(
                ErrorCode.ALL_PROVIDERS_FAILED,
                "PROVIDER_FAILURE_SENTINEL",
            ),
        ),
        FakeURLFetchProvider(
            "semantic",
            URLFetchCandidate(raw_content="judge-reject PAGE_REJECT_SENTINEL"),
        ),
        FakeURLFetchProvider(
            "accepted",
            URLFetchCandidate(
                raw_content="PAGE_ACCEPT_SENTINEL",
                content="CLEAN_ACCEPT_SENTINEL",
            ),
        ),
    ]
    view = fetch_view(*(pooled_web(p, adapter_key=("fetch", "fetch")) for p in providers))
    scheduler = FetchScheduler(view, stages, logger=logger)
    url = normalize_url("https://example.com/fetch?id=42&mode=test")

    with bind_request_id("0badc0de"):
        outcome = await scheduler.fetch_until_accepted(url, prepared={})

    assert outcome.kind == "accepted"
    assert outcome.candidate == URLFetchCandidate(
        raw_content="PAGE_ACCEPT_SENTINEL",
        content="CLEAN_ACCEPT_SENTINEL",
    )
    assert [provider.calls for provider in providers] == [[url], [url], [url]]

    logged = stream.getvalue()
    lines = logged.splitlines()
    assert all("request=0badc0de" in line for line in lines)
    assert "url=https://example.com/fetch " in logged
    assert "?id=42&mode=test" not in logged
    assert sum("event=provider_selected" in line for line in lines) == 3
    assert any(
        "event=provider_failed" in line
        and "provider=failed" in line
        and "error_type=ExecutionFailure" in line
        for line in lines
    )
    assert any(
        "event=provider_fallback" in line
        and "provider=failed" in line
        and "outcome=execution_failure" in line
        for line in lines
    )
    assert any(
        "event=body_rejected" in line
        and "provider=semantic" in line
        and "reason=judge_rejected" in line
        for line in lines
    )
    assert "decision_reason=" not in logged
    assert "reason=rejected" not in logged
    assert any(
        "event=provider_fallback" in line
        and "provider=semantic" in line
        and "outcome=semantic_failure" in line
        for line in lines
    )
    assert any(
        "event=body_accepted" in line
        and "provider=accepted" in line
        and "raw_chars=" in line
        and "content_chars=" in line
        for line in lines
    )
    assert any(
        "event=provider_completed" in line
        and "provider=accepted" in line
        and "outcome=accepted" in line
        for line in lines
    )
    for sentinel in (
        "PROVIDER_FAILURE_SENTINEL",
        "PAGE_REJECT_SENTINEL",
        "PAGE_ACCEPT_SENTINEL",
        "CLEAN_ACCEPT_SENTINEL",
    ):
        assert sentinel not in logged


async def test_fetch_failure_terminal_preserves_diagnostics_before_successful_fallback() -> None:
    logger, stream = structured_test_logger("tests.fetch.terminal-diagnostics")
    failure = ExecutionFailure(
        ErrorCode.ALL_PROVIDERS_FAILED,
        "MESSAGE_SENTINEL",
        reason="REASON_SENTINEL",
        diagnostics={
            "upstream_code": "quota_exhausted",
            "http_status": 429,
            "provider": "OWNER_SENTINEL",
            "category": "OWNER_SENTINEL",
        },
    )
    failed = FakeURLFetchProvider("failed", failure=failure)
    accepted = FakeURLFetchProvider("accepted", URLFetchCandidate("body"))
    scheduler = _scheduler([failed, accepted], logger=logger)
    outcome = await scheduler.fetch_until_accepted(
        normalize_url("https://example.test"), prepared={}
    )
    assert outcome.kind == "accepted"
    assert outcome.failures == (failure,)
    assert len(failed.calls) == len(accepted.calls) == 1
    logged = stream.getvalue()
    terminal = [line for line in logged.splitlines() if "event=provider_failed " in line]
    assert len(terminal) == 1
    assert "provider=failed " in terminal[0]
    assert "upstream_code=quota_exhausted" in terminal[0]
    assert "http_status=429" in terminal[0]
    assert "reason=execution_failure" in terminal[0]
    assert logged.count("event=provider_completed ") == 1
    assert logged.count("event=provider_fallback ") == 1
    assert "SENTINEL" not in logged


async def test_fetch_private_diagnostics_apply_only_to_selected_attempt() -> None:
    logger, stream = structured_test_logger("tests.fetch.private-diagnostics")
    private = FakeURLFetchProvider(
        "first",
        failure=ExecutionFailure(
            ErrorCode.ALL_PROVIDERS_FAILED,
            "private-marker",
            reason="private-marker",
            diagnostics={"upstream_code": "private-marker", "http_status": 400},
        ),
    )
    plain = FakeURLFetchProvider(
        "plain",
        failure=ExecutionFailure(
            ErrorCode.ALL_PROVIDERS_FAILED,
            "failure",
            diagnostics={"upstream_code": "plain_code"},
        ),
    )
    invocation = LLMInvocation("judge", "model", {})
    stages = make_llm_stages(
        {"judge": _JudgeClient()},
        judge=invocation,
        safety=invocation,
        content_clean=invocation,
        focus_summary=invocation,
    )
    policies = {"fetch": OperationPolicy()}
    view = fetch_view(
        *(
            pooled_web(p, policies=policies, adapter_key=("fetch", "fetch"))
            for p in (private, plain)
        )
    )
    scheduler = FetchScheduler(view, stages, logger=logger)
    url = normalize_url("https://example.test")
    prepared = FetchPreflight(view).prepare_fetch_options(
        {"first": FetchOverrides(extra_body={"objective": "private-marker"})}, url=url
    )
    outcome = await scheduler.fetch_until_accepted(url, prepared=prepared)
    assert outcome.kind == "execution_failure"
    assert "private-marker" not in stream.getvalue()
    assert "plain_code" in stream.getvalue()
    first, second = outcome.failures
    assert first.diagnostics == {"http_status": 400}
    assert "private-marker" not in repr((first, first.reason))
    assert second is plain.failure


async def test_all_failed_fetch_attempts_each_own_one_terminal() -> None:
    logger, stream = structured_test_logger("tests.fetch.all-failed-terminals")
    failures = [
        ExecutionFailure(
            ErrorCode.ALL_PROVIDERS_FAILED,
            "MESSAGE_SENTINEL",
            reason="no_matching_result",
            diagnostics={"upstream_code": f"code_{i}"},
        )
        for i in range(2)
    ]
    providers = [
        FakeURLFetchProvider(f"fetch-{i}", failure=failure) for i, failure in enumerate(failures)
    ]
    scheduler = _scheduler(providers, logger=logger)
    outcome = await scheduler.fetch_until_accepted(
        normalize_url("https://example.test"), prepared={}
    )
    assert outcome.kind == "execution_failure"
    assert outcome.failures == tuple(failures)
    logged = stream.getvalue()
    assert logged.count("event=provider_started") == 2
    assert logged.count("event=provider_failed ") == 2
    assert logged.count("event=provider_fallback ") == 2
    assert "event=provider_completed " not in logged
    for i in range(2):
        terminal = next(
            line
            for line in logged.splitlines()
            if "event=provider_failed " in line and f"provider=fetch-{i} " in line
        )
        assert f"upstream_code=code_{i}" in terminal
        assert "reason=no_matching_result" in terminal
    assert "SENTINEL" not in logged


@pytest.mark.parametrize("body", ["   ", "judge-reject"])
async def test_semantic_fetch_rejection_completes_once_before_fallback(body: str) -> None:
    logger, stream = structured_test_logger("tests.fetch.semantic-terminals")
    providers = [
        FakeURLFetchProvider("rejected", URLFetchCandidate(body)),
        FakeURLFetchProvider("accepted", URLFetchCandidate("body")),
    ]
    scheduler = _scheduler(providers, logger=logger)
    outcome = await scheduler.fetch_until_accepted(
        normalize_url("https://example.test"), prepared={}
    )
    assert outcome.kind == "accepted"
    assert outcome.failures == ()
    logged = stream.getvalue()
    assert logged.count("event=provider_started") == 2
    assert logged.count("event=provider_completed ") == 2
    assert "event=provider_failed " not in logged
    assert logged.count("event=provider_fallback ") == 1
    assert logged.count("event=body_rejected ") == 1
    terminal = next(
        line
        for line in logged.splitlines()
        if "event=provider_completed " in line and "provider=rejected " in line
    )
    assert "outcome=semantic_failure" in terminal


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (ErrorCode.LLM_STAGE_FAILED, "timeout"),
        (ErrorCode.PROTOCOL_ERROR, "timeout"),
        (ErrorCode.PROTOCOL_ERROR, None),
        (ErrorCode.PROTOCOL_ERROR, ""),
    ],
)
async def test_judge_failure_keeps_diagnostics_and_public_failure_without_fallback(
    code: ErrorCode,
    reason: str | None,
) -> None:
    logger, stream = structured_test_logger("tests.fetch.judge-terminal")
    invocation = LLMInvocation("judge", "judge-model", {})
    original = ExecutionFailure(
        code,
        "PUBLIC_MESSAGE_SENTINEL",
        reason=reason,
        diagnostics={
            "upstream_code": "judge_busy",
            "upstream_type": "capacity",
            "http_status": 503,
            "stage": "OWNER_SENTINEL",
        },
    )
    stages = make_llm_stages(
        {"judge": FakeLLMClient("judge", failure=original)},
        judge=invocation,
        safety=invocation,
        content_clean=invocation,
        focus_summary=invocation,
        logger=logger,
    )
    first = FakeURLFetchProvider("first", URLFetchCandidate("body"))
    later = FakeURLFetchProvider("later")
    scheduler = FetchScheduler(
        fetch_view(
            pooled_web(first, adapter_key=("fetch", "fetch")),
            pooled_web(later, adapter_key=("fetch", "fetch")),
        ),
        stages,
        logger=logger,
    )
    with pytest.raises(ExecutionFailure) as caught:
        await scheduler.fetch_until_accepted(normalize_url("https://example.test"), prepared={})
    assert caught.value.code == original.code
    assert caught.value.message == original.message
    expected_reason = reason or "judge_execution_failed"
    assert caught.value.reason == expected_reason
    assert caught.value.__cause__ is original
    assert later.calls == []
    logged = stream.getvalue()
    assert logged.count("event=provider_started") == 1
    terminal = [line for line in logged.splitlines() if "event=provider_failed " in line]
    assert len(terminal) == 1
    assert all(
        field in terminal[0]
        for field in (
            "provider=first",
            "stage=fetch",
            "failed_stage=judge",
            "dependency=fetch_llm.judge",
            f"reason={expected_reason}",
            "upstream_code=judge_busy",
            "upstream_type=capacity",
            "http_status=503",
        )
    )
    assert "upstream_status=" not in terminal[0]
    diagnostics = caught.value.diagnostics
    assert set(diagnostics) == {"upstream_code", "upstream_type", "http_status"}
    assert diagnostics["http_status"] == 503
    for key, expected in (("upstream_code", "judge_busy"), ("upstream_type", "capacity")):
        value = diagnostics[key]
        assert isinstance(value, DiagnosticText) and value.text == expected
    assert "event=provider_completed " not in logged
    assert "event=provider_fallback " not in logged
    assert "SENTINEL" not in logged


@pytest.mark.parametrize("phase", ["adapter", "judge"])
async def test_fetch_cancellation_records_one_terminal_and_never_falls_back(phase: str) -> None:
    entered = asyncio.Event()

    class BlockingProvider(FakeURLFetchProvider):
        async def fetch(
            self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
        ) -> URLFetchCandidate:
            if phase == "adapter":
                entered.set()
                await asyncio.Event().wait()
            return URLFetchCandidate("body")

    class BlockingJudge(_JudgeClient):
        async def complete_json(
            self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
        ) -> Mapping[str, object]:
            entered.set()
            await asyncio.Event().wait()
            return {"ok": True}

    logger, stream = structured_test_logger("tests.fetch.cancel-terminal")
    invocation = LLMInvocation("judge", "model", {})
    stages = make_llm_stages(
        {"judge": BlockingJudge()},
        judge=invocation,
        safety=invocation,
        content_clean=invocation,
        focus_summary=invocation,
    )
    later = FakeURLFetchProvider("later")
    capacity = CapacityGate(1)
    scheduler = FetchScheduler(
        fetch_view(
            pooled_web(BlockingProvider("first"), capacity, adapter_key=("fetch", "fetch")),
            pooled_web(later, adapter_key=("fetch", "fetch")),
        ),
        stages,
        logger=logger,
    )
    task = asyncio.create_task(
        scheduler.fetch_until_accepted(normalize_url("https://example.test"), prepared={})
    )
    async with asyncio.timeout(1):
        await entered.wait()
        if phase == "judge":
            lease = await capacity.try_lease()
            assert lease is not None
            await lease.release()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    logged = stream.getvalue()
    assert later.calls == []
    assert capacity.in_use == 0
    assert logged.count("event=provider_started") == 1
    assert logged.count("event=provider_failed ") == 1
    assert "reason=cancelled" in logged
    assert "event=provider_completed " not in logged
    assert "event=provider_fallback " not in logged
    if phase == "judge":
        assert "failed_stage=judge" in logged and "dependency=fetch_llm.judge" in logged


async def test_unexpected_fetch_validation_error_logs_once_without_changing_propagation() -> None:
    unexpected = ValueError("UNEXPECTED_PAYLOAD_SENTINEL")

    class InvalidText(str):
        def strip(self, chars: str | None = None) -> str:
            raise unexpected

    logger, stream = structured_test_logger("tests.fetch.unexpected")
    first = FakeURLFetchProvider("first", URLFetchCandidate(InvalidText("body")))
    later = FakeURLFetchProvider("later")
    scheduler = _scheduler([first, later], logger=logger)
    with pytest.raises(ValueError) as caught:
        await scheduler.fetch_until_accepted(normalize_url("https://example.test"), prepared={})
    assert caught.value is unexpected
    assert later.calls == []
    logged = stream.getvalue()
    assert logged.count("event=provider_started") == 1
    assert logged.count("event=provider_failed ") == 1
    assert "reason=execution_failure" in logged
    assert "event=provider_completed " not in logged
    assert "event=provider_fallback " not in logged
    assert "SENTINEL" not in logged


@pytest.mark.parametrize("rejected_body", ["   ", "judge-reject"])
async def test_semantic_rejection_precedes_exhaustion_of_rate_limited_fallbacks(
    rejected_body: str,
) -> None:
    rejected = FakeURLFetchProvider("rejected", URLFetchCandidate(rejected_body))
    limited = FakeURLFetchProvider("limited")
    gate = RateGate(ResolvedRatePolicy(min_interval_seconds=3600))
    await gate.permit(timeout_seconds=0)
    scheduler = _scheduler([rejected, limited], rates={"limited": gate}, timeout=0)
    outcome = await scheduler.fetch_until_accepted(
        normalize_url("https://example.test"), prepared={}
    )
    assert outcome.kind == "semantic_failure"
    assert [f.reason for f in outcome.failures] == ["rate_limit_wait_timeout"]
    assert not limited.calls


@pytest.mark.parametrize("phase", ["provider", "judge"])
async def test_other_providers_fetch_and_judge_do_not_spend_a_blocked_candidates_budget(
    phase: str,
) -> None:
    clock = ManualClock()
    capacities = {"limited": CapacityGate(1), "other": CapacityGate(1)}
    gate = RateGate(
        ResolvedRatePolicy(min_interval_seconds=0.4), monotonic=clock.monotonic, sleep=clock.sleep
    )
    await gate.permit(timeout_seconds=0)
    budgets: list[SelectionBudget | None] = []
    failure = ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "other failed")

    class LaterReady(FakeURLFetchProvider):
        async def fetch(
            self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
        ) -> URLFetchCandidate:
            budgets.append(consume_initial_rate_budget(gate))
            return await super().fetch(url, effective_options=effective_options)

    class Other(FakeURLFetchProvider):
        async def fetch(
            self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
        ) -> URLFetchCandidate:
            if phase == "provider":
                await clock.advance_to(0.8)
                raise failure
            return URLFetchCandidate("judge-reject")

    class SlowJudge(_JudgeClient):
        async def complete_json(
            self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
        ) -> Mapping[str, object]:
            if "judge-reject" in messages[-1]["content"]:
                assert capacities["other"].in_use == 0
                await clock.advance_to(0.8)
            return await super().complete_json(invocation, messages)

    scheduler = _scheduler(
        [LaterReady("limited"), Other("other")],
        capacities=capacities,
        rates={"limited": gate},
        judge=SlowJudge(),
        timeout=0.5,
    )
    outcome = await scheduler.fetch_until_accepted(
        normalize_url("https://example.test"), prepared={}
    )
    assert outcome.kind == "accepted"
    assert outcome.failures == ((failure,) if phase == "provider" else ())
    assert budgets == [SelectionBudget(0.5, 0)]
    assert capacities["limited"].in_use == capacities["other"].in_use == 0


@pytest.mark.parametrize("first_result", ["accepted", "execution_failure", "semantic_failure"])
async def test_first_reservation_and_credential_fallback_stay_in_logical_provider(
    first_result: str,
) -> None:
    first = FakeURLFetchProvider(
        "a1",
        URLFetchCandidate("judge-reject" if first_result == "semantic_failure" else "first"),
        failure=ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "retries exhausted")
        if first_result == "execution_failure"
        else None,
    )
    second = FakeURLFetchProvider("a2", URLFetchCandidate("second"))
    later = FakeURLFetchProvider("b", URLFetchCandidate("later"))
    pool = PooledWebProvider(
        CredentialPool(
            "web",
            "a",
            [
                CredentialMember(NativeAdapters({("fetch", "fetch"): first}), CapacityGate(1)),
                CredentialMember(NativeAdapters({("fetch", "fetch"): second}), CapacityGate(1)),
            ],
        ),
        policies={"fetch": OperationPolicy()},
        extra_body={"fetch": {"nested": {"bound": 1}}},
        key=InstanceKey("a", "fetch"),
        adapter_key=("fetch", "fetch"),
    )
    invocation = LLMInvocation("judge", "model", {})
    stages = make_llm_stages(
        {"judge": _JudgeClient()},
        judge=invocation,
        safety=invocation,
        content_clean=invocation,
        focus_summary=invocation,
    )
    view = fetch_view(
        pool,
        pooled_web(later, policies={"fetch": OperationPolicy()}, adapter_key=("fetch", "fetch")),
    )
    scheduler = FetchScheduler(view, stages)
    url = normalize_url("https://example.test")
    preflight = FetchPreflight(view)
    prepared = preflight.prepare_fetch_options(
        {
            "a": FetchOverrides(extra_body={"nested": {"override": 2}}),
            "b": FetchOverrides(extra_body={"other": True}),
        },
        url=url,
    )
    async with asyncio.timeout(1):
        outcome = await scheduler.fetch_until_accepted(url, prepared=prepared)
    assert outcome.kind == "accepted" and first.calls == [url]
    expected = PreparedOptions({"nested": {"bound": 1, "override": 2}}, private=True)
    assert first.options_calls == [expected]
    assert second.options_calls == ([expected] if first_result == "execution_failure" else [])
    assert later.options_calls == (
        [PreparedOptions({"other": True}, private=True)]
        if first_result == "semantic_failure"
        else []
    )
    assert second.calls == ([url] if first_result == "execution_failure" else [])
    assert later.calls == ([url] if first_result == "semantic_failure" else [])
    if first_result == "accepted":
        next_reservation = await pool.try_reserve_fetch()
        assert next_reservation is not None
        assert next_reservation.member.adapter.require_web(("fetch", "fetch")) is second
        await next_reservation.release()
        fresh = preflight.prepare_fetch_options({}, url=url)
        assert (await scheduler.fetch_until_accepted(url, prepared=fresh)).kind == "accepted"
        assert first.options_calls[-1] == PreparedOptions({"nested": {"bound": 1}}, private=True)


class _InstanceFlow:
    """Three readers sharing one provider, with a separate two-instance Judge pool."""

    def __init__(self) -> None:
        self.store = URLStore()
        self.url = normalize_url("https://example.org/article")
        reader = create_autospec(LLMClient, instance=True)
        reader.name = "reader"
        self.read = reader.complete_text
        judge = create_autospec(LLMClient, instance=True)
        judge.name = "local"
        self.decide = judge.complete_json

        provider = tomllib.loads(PROCESSOR_TOML)["providers"]["local"]
        provider["instances"] = [
            {
                "protocol": "openai",
                "endpoint": "responses",
                "name": name,
                "interface": "fetch",
                "model": name,
                "enabled": True,
            }
            for name in ("A", "B", "C")
        ]
        client = pooled_test_llm(reader)
        view = {
            item.key: BoundInstance(item, client)
            for item in declare({"providers": {"reader": provider}})[0].instances
        }
        router = same_model_scheduler(pooled_test_llm(judge), "judge", "fill_first")
        stages = LLMStages(fetch_scheduler=router)
        self.workflow = FetchWorkflow(
            store=self.store,
            scheduler=FetchScheduler(view, stages),
            stages=stages,
            fetch_view=view,
        )

    @property
    def models(self) -> list[str]:
        return [call.args[0].model for call in self.read.await_args_list]

    async def fetch(self) -> str:
        return await self.workflow.url_fetch(URLFetchRequest(str(self.url)))


def test_fetch_outcome_belongs_to_source_selection() -> None:
    assert sources.FetchOutcome.__module__ == sources.__name__


async def test_second_instance_judge_protocol_error_stops_after_prior_rejection() -> None:
    flow = _InstanceFlow()
    store, url = flow.store, flow.url
    flow.read.side_effect = ["## Unavailable", "## Content\nsecond", "## Content\nnew"]
    flow.decide.side_effect = [
        {"ok": "invalid"},
        ExecutionFailure(
            ErrorCode.PROTOCOL_ERROR,
            "Invalid judge reply",
            reason="upstream_protocol_error",
            diagnostics={"http_status": 502, "stage": "PRIVATE"},
        ),
        {"ok": True},
        {"ok": True},
    ]

    with pytest.raises(ExecutionFailure) as caught:
        await flow.fetch()
    failure = caught.value
    assert (failure.code, failure.message, failure.reason) == (
        ErrorCode.PROTOCOL_ERROR,
        "Invalid judge reply",
        "upstream_protocol_error",
    )
    assert failure.diagnostics == {"http_status": 502}
    assert store.get(url) == URLRecord(url)
    assert flow.models == ["A", "B"]
    attempts = flow.decide.await_args_list
    assert [call.args[0].extra_body["temperature"] for call in attempts] == [0.1, 0.8]
    assert all(call.args[1][-1]["content"].endswith("second") for call in attempts)

    assert await flow.fetch() == "new"
    assert flow.models == ["A", "B", "A"]
    assert store.get(url) == URLRecord(url, "new", "new", status=URLStatus.READY)


@pytest.mark.parametrize("cached", [False, True])
async def test_unexpected_judge_error_discards_private_exception_and_resumes(cached: bool) -> None:
    flow = _InstanceFlow()
    store, url = flow.store, flow.url
    flow.read.side_effect = (
        ["## Content\nnew"]
        if cached
        else ["## Unavailable", "## Content\nsecond", "## Content\nnew"]
    )
    responses: list[object] = [ValueError("PRIVATE_JUDGE_DATA")]
    if cached:
        await store.admit_candidate(url, "known", raw_content="original", content="cached")
        responses.append({"ok": False})
    flow.decide.side_effect = [*responses, {"ok": True}, {"ok": True}]

    with pytest.raises(ExecutionFailure) as caught:
        await flow.fetch()
    failure = caught.value
    assert (failure.code, failure.message) == (ErrorCode.LLM_STAGE_FAILED, "Judge LLM stage failed")
    assert failure.__cause__ is failure.__context__ is None
    assert failure.diagnostics == {}
    expected = (
        URLRecord(url, "original", "cached", "known", URLStatus.NEED_JUDGE)
        if cached
        else URLRecord(url)
    )
    assert store.get(url) == expected
    initial = [] if cached else ["A", "B"]
    assert flow.models == initial
    flow.decide.assert_awaited_once()

    assert await flow.fetch() == "new"
    assert flow.models == [*initial, "A"]
    if cached:
        attempts = flow.decide.await_args_list
        assert len(attempts) == 4
        assert all(call.args[1][-1]["content"].endswith("cached") for call in attempts[:2])
        assert attempts[2].args[1][-1]["content"].endswith("new")
    assert store.get(url) == URLRecord(url, "new", "new", expected.abstract, URLStatus.READY)


@pytest.mark.parametrize("rejection", [0, 2, None])
async def test_instance_exhaustion_counts_only_explicit_rejection(rejection: int | None) -> None:
    flow = _InstanceFlow()
    store, url = flow.store, flow.url
    timeout = ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "timeout", reason="request_timeout")
    marker = "## Unavailable" if rejection is not None else "## Unavailable\nexplanation"
    replies = [marker, "## Content\n ", timeout]
    if rejection == 2:
        replies.reverse()
    flow.read.side_effect = [*replies, "## Content\nnew"]
    flow.decide.side_effect = [{"ok": True}, {"ok": True}]

    if rejection is None:
        with pytest.raises(ExecutionFailure) as caught:
            await flow.fetch()
        assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
        assert store.get(url) == URLRecord(url)
    else:
        assert await flow.fetch() == UNAVAILABLE_MESSAGE
        assert store.get(url) == URLRecord(url, status=URLStatus.UNAVAILABLE)
    flow.decide.assert_not_awaited()
    assert flow.models == ["A", "B", "C"]

    if rejection is None:
        assert await flow.fetch() == "new"
        assert store.get(url) == URLRecord(url, "new", "new", status=URLStatus.READY)
        assert flow.models == ["A", "B", "C", "A"]
        assert flow.decide.await_count == 2
    else:
        assert await flow.fetch() == UNAVAILABLE_MESSAGE
        assert flow.read.await_count == 3
        flow.decide.assert_not_awaited()


async def test_cancelled_judge_overrides_earlier_rejection() -> None:
    flow = _InstanceFlow()
    store, url = flow.store, flow.url
    flow.read.side_effect = ["## Unavailable", "## Content\nsecond", "## Content\nnew"]
    flow.decide.side_effect = [asyncio.CancelledError(), {"ok": True}, {"ok": True}]

    with pytest.raises(asyncio.CancelledError):
        await flow.fetch()
    assert store.get(url) == URLRecord(url)
    assert flow.models == ["A", "B"]
    flow.decide.assert_awaited_once()

    assert await flow.fetch() == "new"
    assert flow.models == ["A", "B", "A"]
    assert store.get(url) == URLRecord(url, "new", "new", status=URLStatus.READY)
