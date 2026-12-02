import asyncio
import logging
from collections.abc import Mapping, Sequence

import pytest

from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.config import ResolvedLLMInvocationPool
from agent_search_gateway.errors import ErrorCode, ExecutionFailure
from agent_search_gateway.llm.stages import LLMStages
from agent_search_gateway.models import LLMInvocation, URLStatus
from agent_search_gateway.orchestrators.fetch import FetchOrchestrator
from agent_search_gateway.providers.contracts import ChatMessage, URLFetchCandidate
from agent_search_gateway.request_ids import bind_request_id, current_request_id
from agent_search_gateway.scheduler.fetch import FetchScheduler
from agent_search_gateway.scheduler.llm import FetchLLMScheduler
from agent_search_gateway.url_normalization import NormalizedURL, normalize_url
from agent_search_gateway.url_store import URLStore
from tests.support.fakes import FakeLLMClient, pooled_web
from tests.support.llm_stages import make_llm_stages, pooled_test_llm
from tests.support.logging import structured_test_logger

_WAIT_TIMEOUT_SECONDS = 5.0


def _event_signal(logger: logging.Logger, name: str) -> asyncio.Event:
    signal = asyncio.Event()

    def observe(record: logging.LogRecord) -> bool:
        if getattr(record, "gateway_event", None) == name:
            signal.set()
        return True

    logger.handlers[0].addFilter(observe)
    return signal


class _ControlledFetch:
    name = "fetch"

    def __init__(self) -> None:
        self.calls: list[NormalizedURL] = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def fetch(self, url: NormalizedURL) -> URLFetchCandidate:
        self.calls.append(url)
        self.entered.set()
        await self.release.wait()
        return URLFetchCandidate(raw_content=f"raw:{url}", content=f"content:{url}")


class _SingleflightClient:
    name = "llm"

    def __init__(self) -> None:
        self.safety_calls = 0
        self.focus_calls: list[str] = []
        self.focus_entered: dict[str, asyncio.Event] = {}
        self.focus_release: dict[str, asyncio.Event] = {}
        self.active = 0
        self.max_active = 0

    def entered_event(self, focus: str) -> asyncio.Event:
        return self.focus_entered.setdefault(focus, asyncio.Event())

    def release_event(self, focus: str) -> asyncio.Event:
        return self.focus_release.setdefault(focus, asyncio.Event())

    async def complete_json(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> Mapping[str, object]:
        if invocation.model == "judge-model":
            return {"ok": True}
        self.safety_calls += 1
        return {"ok": True}

    async def complete_text(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> str:
        if invocation.model == "clean-model":
            return "cleaned"
        prompt = messages[-1]["content"]
        focus_line = prompt.splitlines()[0]
        focus = focus_line.removeprefix("Focus: ")
        self.focus_calls.append(focus)
        entered = self.entered_event(focus)
        release = self.release_event(focus)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        entered.set()
        try:
            await release.wait()
        finally:
            self.active -= 1
        return f"summary:{focus}"

    async def aclose(self) -> None:
        return None


async def _await_focus(client: _SingleflightClient, focus: str) -> None:
    await asyncio.wait_for(client.entered_event(focus).wait(), timeout=_WAIT_TIMEOUT_SECONDS)


def _build(
    store: URLStore,
    client: _SingleflightClient,
    provider: _ControlledFetch,
    *,
    logger: logging.Logger | None = None,
) -> FetchOrchestrator:
    judge = LLMInvocation("llm", "judge-model", {})
    safety = LLMInvocation("llm", "safety-model", {})
    clean = LLMInvocation("llm", "clean-model", {})
    focus = LLMInvocation("llm", "focus-model", {})
    stages = make_llm_stages(
        {"llm": client},
        judge=judge,
        safety=safety,
        content_clean=clean,
        focus_summary=focus,
        logger=logger,
    )
    scheduler = FetchScheduler(
        [pooled_web(provider, CapacityGate(2))],
        stages,
        logger=logger,
    )
    return FetchOrchestrator(
        store=store,
        scheduler=scheduler,
        stages=stages,
        logger=logger,
    )


async def test_url_fetch_singleflight_shares_exact_request_and_serializes_different_focus() -> None:
    store = URLStore()
    url = normalize_url("https://example.com/page")
    store.admit(url, "known")
    client = _SingleflightClient()
    provider = _ControlledFetch()
    logger, _ = structured_test_logger("tests.fetch.singleflight-overlap")
    joined = _event_signal(logger, "singleflight_joined")
    orchestrator = _build(store, client, provider, logger=logger)

    first = asyncio.create_task(orchestrator.url_fetch(str(url)))
    await provider.entered.wait()
    second = asyncio.create_task(orchestrator.url_fetch(str(url)))
    await asyncio.wait_for(joined.wait(), timeout=_WAIT_TIMEOUT_SECONDS)
    joined.clear()
    departing = asyncio.create_task(orchestrator.url_fetch(str(url)))
    await asyncio.wait_for(joined.wait(), timeout=_WAIT_TIMEOUT_SECONDS)
    departing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await departing
    assert not first.done() and not second.done()
    pending = store.get(url)
    assert pending is not None and pending.status is URLStatus.NEED_FETCH
    assert (pending.raw_content, pending.content) == ("", "")
    provider.release.set()
    assert tuple(await asyncio.gather(first, second)) == (f"content:{url}", f"content:{url}")
    assert provider.calls == [url]
    assert client.safety_calls == 1

    client.release_event("pricing")
    same_focus_first = asyncio.create_task(orchestrator.url_fetch(str(url), "pricing"))
    await _await_focus(client, "pricing")
    joined.clear()
    same_focus_second = asyncio.create_task(orchestrator.url_fetch(str(url), " pricing "))
    await asyncio.wait_for(joined.wait(), timeout=_WAIT_TIMEOUT_SECONDS)
    client.release_event("pricing").set()
    assert tuple(await asyncio.gather(same_focus_first, same_focus_second)) == (
        "summary:pricing",
        "summary:pricing",
    )
    assert client.focus_calls.count("pricing") == 1

    client.release_event("alpha")
    alpha = asyncio.create_task(orchestrator.url_fetch(str(url), "alpha"))
    await _await_focus(client, "alpha")
    client.release_event("beta")
    next_leader = _event_signal(logger, "singleflight_leader")
    beta = asyncio.create_task(orchestrator.url_fetch(str(url), "beta"))
    await asyncio.wait_for(next_leader.wait(), timeout=_WAIT_TIMEOUT_SECONDS)
    assert "beta" not in client.focus_entered
    client.release_event("alpha").set()
    await _await_focus(client, "beta")
    client.release_event("beta").set()
    assert tuple(await asyncio.gather(alpha, beta)) == ("summary:alpha", "summary:beta")
    assert client.max_active == 1

    other = normalize_url("https://example.com/other")
    await store.admit_candidate(other, "known", content="content-other")
    client.release_event("one")
    one = asyncio.create_task(orchestrator.url_fetch(str(url), "one"))
    await _await_focus(client, "one")
    client.release_event("two")
    two = asyncio.create_task(orchestrator.url_fetch(str(other), "two"))
    await _await_focus(client, "two")
    assert client.active == 2
    client.release_event("one").set()
    client.release_event("two").set()
    assert tuple(await asyncio.gather(one, two)) == ("summary:one", "summary:two")


async def test_cancelled_focus_leader_releases_url_for_waiting_focus_and_retry() -> None:
    store = URLStore()
    url = normalize_url("https://example.com/cancel-focus")
    await store.admit_candidate(url, "known", content="verified by first fetch")
    logger, _ = structured_test_logger("tests.fetch.singleflight-cancel")
    joined = _event_signal(logger, "singleflight_joined")
    client = _SingleflightClient()
    provider = _ControlledFetch()
    fetch = _build(store, client, provider, logger=logger)

    async with asyncio.timeout(_WAIT_TIMEOUT_SECONDS), asyncio.TaskGroup() as tasks:
        leader = tasks.create_task(fetch.url_fetch(str(url), "alpha"))
        await _await_focus(client, "alpha")
        follower = tasks.create_task(fetch.url_fetch(str(url), " alpha "))
        await joined.wait()
        next_leader = _event_signal(logger, "singleflight_leader")
        independent = tasks.create_task(fetch.url_fetch(str(url), "beta"))
        await next_leader.wait()
        assert client.focus_calls == ["alpha"]

        leader.cancel()
        for caller in (leader, follower):
            with pytest.raises(asyncio.CancelledError):
                await caller
        await _await_focus(client, "beta")
        client.release_event("beta").set()
        assert await independent == "summary:beta"

        client.release_event("alpha").set()
        assert await fetch.url_fetch(str(url), "alpha") == "summary:alpha"

    final = store.get(url)
    assert final is not None
    assert (final.status, final.raw_content, final.content) == (
        URLStatus.READY,
        "",
        "verified by first fetch",
    )
    assert client.focus_calls == ["alpha", "beta", "alpha"]
    assert client.safety_calls == 1
    assert client.max_active == 1 and client.active == 0
    assert provider.calls == []


async def test_distinct_url_fetches_share_quota_and_cursor_but_keep_request_state() -> None:
    store = URLStore()
    first = normalize_url("https://example.com/first")
    second = normalize_url("https://example.com/second")
    for url, body in ((first, "first private body"), (second, "second private body")):
        store.admit(url, "known")
        async with store.serialization(url):
            store.accept_candidate(url, content=body)
            store.mark_ready(url)

    entered, release = asyncio.Event(), asyncio.Event()

    class FocusClient(FakeLLMClient):
        async def complete_text(
            self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
        ) -> str:
            await super().complete_text(invocation, messages)
            if invocation.model == "b":
                raise ExecutionFailure(ErrorCode.PROTOCOL_ERROR, "model b failed")
            if messages[-1]["content"].endswith("first private body"):
                entered.set()
                await release.wait()
                return "first summary"
            return "second summary"

    logger, stream = structured_test_logger("tests.fetch.distinct-urls")
    waiting = _event_signal(logger, "quota_waiting")
    gate = CapacityGate(1, provider="llm", quota_kind="llm", logger=logger)
    client = FocusClient("llm")
    pool = ResolvedLLMInvocationPool(
        tuple(LLMInvocation("llm", model, {}) for model in ("a", "b")),
        "round_robin",
    )
    llm = FetchLLMScheduler(
        {"llm": pooled_test_llm(client, gate)},
        public_pool=pool,
        stage_pools={},
        request_timeout_seconds=_WAIT_TIMEOUT_SECONDS,
        logger=logger,
    )
    stages = LLMStages({"llm": client}, fetch_scheduler=llm, logger=logger)
    fetch = FetchOrchestrator(
        store=store,
        scheduler=FetchScheduler([], stages),
        stages=stages,
        logger=logger,
    )

    async def invoke(url: NormalizedURL, request_id: str) -> str:
        with bind_request_id(request_id):
            return await fetch.url_fetch(str(url), "pricing")

    async with asyncio.timeout(_WAIT_TIMEOUT_SECONDS), asyncio.TaskGroup() as tasks:
        one = tasks.create_task(invoke(first, "11111111"))
        await entered.wait()
        two = tasks.create_task(invoke(second, "22222222"))
        await waiting.wait()
        assert len(client.text_calls) == 1 and gate.in_use == 1
        release.set()
        assert (await one, await two) == ("first summary", "second summary")

    assert [inv.model for inv, _ in client.text_calls] == ["a", "b", "a"]
    first_prompt, second_prompt, retry = [msgs[-1]["content"] for _, msgs in client.text_calls]
    assert first_prompt.endswith("first private body")
    assert second_prompt == retry and retry.endswith("second private body")
    assert gate.max_observed_in_use == 1 and gate.in_use == 0
    for url, body in ((first, "first private body"), (second, "second private body")):
        saved = store.get(url)
        assert saved is not None and (saved.status, saved.content) == (URLStatus.READY, body)

    logged = stream.getvalue()
    starts = [line for line in logged.splitlines() if "event=llm_stage_started " in line]
    assert len(starts) == 3
    for line, request_id, model in zip(
        starts, ["11111111", "22222222", "22222222"], ["a", "b", "a"], strict=True
    ):
        assert f"request={request_id}" in line and f"model={model} " in line
        assert "provider=llm" in line and "stage=focus_summary" in line
    failures = [line for line in logged.splitlines() if "event=llm_invocation_failed " in line]
    assert len(failures) == 1 and "request=22222222" in failures[0] and "model=b " in failures[0]
    assert "private body" not in logged


async def test_url_fetch_singleflight_preserves_leader_provider_correlation() -> None:
    logger, stream = structured_test_logger("tests.fetch.singleflight-events")
    store = URLStore()
    url = normalize_url("https://example.com/correlated?id=42&mode=test")
    store.admit(url, "known")
    client = _SingleflightClient()
    provider = _ControlledFetch()
    orchestrator = _build(store, client, provider, logger=logger)

    async def invoke(request_id: str) -> str:
        with bind_request_id(request_id):
            return await orchestrator.url_fetch(str(url))

    leader = asyncio.create_task(invoke("11111111"))
    await provider.entered.wait()
    joined = _event_signal(logger, "singleflight_joined")
    follower = asyncio.create_task(invoke("22222222"))
    await asyncio.wait_for(joined.wait(), timeout=_WAIT_TIMEOUT_SECONDS)
    provider.release.set()

    expected = f"content:{url}"
    assert tuple(await asyncio.gather(leader, follower)) == (expected, expected)
    assert provider.calls == [url]
    assert client.safety_calls == 1
    assert current_request_id() is None

    lines = stream.getvalue().splitlines()
    leader_lines = [line for line in lines if "request=11111111" in line]
    follower_lines = [line for line in lines if "request=22222222" in line]
    assert any("event=singleflight_leader" in line for line in leader_lines)
    assert any("event=singleflight_joined" in line for line in follower_lines)
    assert any(
        "event=provider_started" in line and "provider=fetch" in line for line in leader_lines
    )
    assert any(
        "event=provider_completed" in line and "provider=fetch" in line for line in leader_lines
    )
    assert any("event=url_lock_acquired" in line for line in leader_lines)
    assert all("event=provider_started" not in line for line in follower_lines)
    assert all("event=provider_completed" not in line for line in follower_lines)
    assert all("event=url_lock_acquired" not in line for line in follower_lines)
    assert "url=https://example.com/correlated " in stream.getvalue()
    assert "?id=42&mode=test" not in stream.getvalue()
