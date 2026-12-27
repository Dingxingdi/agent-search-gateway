import asyncio
import json
import logging
import tomllib
from collections.abc import Mapping, Sequence
from contextlib import aclosing, nullcontext
from inspect import signature
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.config.resolve import resolve_config
from agent_search_gateway.contracts.execution import ChatMessage, LLMInvocation
from agent_search_gateway.contracts.options import PreparedOptions
from agent_search_gateway.contracts.requests import (
    FetchOverrides,
    URLFetchRequest,
    parse_fetch_request,
)
from agent_search_gateway.contracts.results import URLFetchCandidate
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.fetch.processing import ProcessingScheduler
from agent_search_gateway.fetch.sources import FetchScheduler
from agent_search_gateway.fetch.workflow import FetchWorkflow
from agent_search_gateway.llm.stages import LLMStages
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.observability.request_ids import bind_request_id, current_request_id
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.parallel.extract import ParallelExtract
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime.bindings import build_bindings
from agent_search_gateway.storage.url_store import URLStatus, URLStore
from agent_search_gateway.url_normalization import NormalizedURL, normalize_url
from tests.support.controlled import ControlledProvider
from tests.support.fakes import FakeLLMClient, pooled_web
from tests.support.fetch_view import fetch_view
from tests.support.http import llm_text_response
from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML
from tests.support.llm_stages import make_llm_stages, pooled_test_llm, processing_pool
from tests.support.logging import structured_test_logger
from tests.support.mixed_llm import mixed_instance, mixed_runtime, mixed_toml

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

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        self.calls.append(url)
        self.entered.set()
        await self.release.wait()
        return URLFetchCandidate(raw_content=f"raw:{url}", content=f"content:{url}")


class _SingleflightClient:
    name = "llm"

    def __init__(self) -> None:
        self.judge_calls = 0
        self.safety_calls = 0
        self.failing_focus: str | None = None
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
            self.judge_calls += 1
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
        if focus == self.failing_focus:
            raise ExecutionFailure(ErrorCode.PROTOCOL_ERROR, "summary failed")
        return f"summary:{focus}"

    async def aclose(self) -> None:
        return None


async def _await_focus(client: _SingleflightClient, focus: str) -> None:
    await asyncio.wait_for(client.entered_event(focus).wait(), timeout=_WAIT_TIMEOUT_SECONDS)


def _stages(client: _SingleflightClient, logger: logging.Logger | None = None) -> LLMStages:
    return make_llm_stages(
        {"llm": client},
        judge=LLMInvocation("llm", "judge-model", {}),
        safety=LLMInvocation("llm", "safety-model", {}),
        content_clean=LLMInvocation("llm", "clean-model", {}),
        focus_summary=LLMInvocation("llm", "focus-model", {}),
        logger=logger,
    )


def _build(
    store: URLStore,
    client: _SingleflightClient,
    provider: _ControlledFetch,
    *,
    logger: logging.Logger | None = None,
) -> FetchWorkflow:
    stages = _stages(client, logger)
    view = fetch_view(pooled_web(provider, CapacityGate(2), adapter_key=("fetch", "fetch")))
    return FetchWorkflow(
        store=store,
        fetch_view=view,
        scheduler=FetchScheduler(view, stages, logger=logger),
        stages=stages,
        logger=logger,
    )


async def test_different_valid_instance_options_share_the_first_fetch() -> None:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    data["providers"]["tavily"] = {
        "credentials": [{"api_url": "https://native.test", "api_key_env": "KEY"}],
        "instances": [
            {"interface": "fetch", "endpoint": "extract", "name": "basic", "enabled": True},
            {"interface": "fetch", "endpoint": "extract", "name": "tail", "enabled": True},
        ],
    }
    config = resolve_config(data, builtin_definitions(), {"POST_KEY": "post", "KEY": "test"})
    logger, _ = structured_test_logger("tests.fetch.instance-options")
    joined = _event_signal(logger, "singleflight_joined")
    url = normalize_url("https://example.com/page")
    source = ControlledProvider()
    bodies: list[object] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return await source.run(
            httpx.Response(200, json={"results": [{"url": url, "raw_content": "article"}]})
        )

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    def request(address: str, focus: str, fmt: str) -> URLFetchRequest:
        overrides = {"basic": {"extra_body": {"format": fmt}}}
        return parse_fetch_request(
            {"url": address, "focus": focus, "options": {"tavily": {"instances": overrides}}}
        )

    store = URLStore()
    client = _SingleflightClient()
    client.release_event("pricing").set()
    stages = _stages(client)
    first = request(" HTTPS://EXAMPLE.COM/page ", " pricing ", "text")
    second = request(str(url), "pricing", "markdown")
    async with aclosing(await build_bindings(config, http_client_factory=factory)) as bindings:
        flow = FetchWorkflow(
            store=store,
            scheduler=FetchScheduler(bindings.fetch_view, stages),
            stages=stages,
            fetch_view=bindings.fetch_view,
            logger=logger,
        )
        async with asyncio.timeout(_WAIT_TIMEOUT_SECONDS), asyncio.TaskGroup() as tasks:
            leader = tasks.create_task(flow.url_fetch(first))
            await source.entered.wait()
            follower = tasks.create_task(flow.url_fetch(second))
            await joined.wait()
            joined.clear()
            cancelled = tasks.create_task(flow.url_fetch(second))
            await joined.wait()
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
            assert source.active == 1 and not leader.done() and not follower.done()
            source.release.set()
            assert await leader == await follower == "summary:pricing"

        ready = store.get(url)
        assert ready is not None and ready.status is URLStatus.READY
        assert await flow.url_fetch(request(str(url), " ", "markdown")) == "cleaned"
        assert store.get(url) is ready

    assert bodies == [{"urls": [url], "format": "text"}]
    assert client.judge_calls == client.safety_calls == 1
    assert client.focus_calls == ["pricing"]


async def test_mixed_fetch_only_admits_valid_followers_to_the_leader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    logger, _ = structured_test_logger("tests.fetch.mixed-options")
    joined = _event_signal(logger, "singleflight_joined")
    source = ControlledProvider()
    toml = mixed_toml() + mixed_instance("later", "fetch", "messages")

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            return await source.run(llm_text_response(request, "## Content\narticle"))
        return llm_text_response(request, '{"ok":true}')

    def request(url: str, tokens: int) -> URLFetchRequest:
        options = {"mixed": FetchOverrides(extra_body={"max_tokens": tokens})}
        return URLFetchRequest(url, options=options)

    url = "https://example.org/page"
    async with (
        mixed_runtime(tmp_path, toml, respond) as (runtime, calls),
        asyncio.timeout(_WAIT_TIMEOUT_SECONDS),
        asyncio.TaskGroup() as tasks,
    ):
        flow = runtime.fetch_orchestrator
        monkeypatch.setattr(flow, "_logger", logger)
        leader = tasks.create_task(flow.url_fetch(request(" HTTPS://EXAMPLE.ORG/page ", 128)))
        await source.entered.wait()
        follower = tasks.create_task(flow.url_fetch(request(url, 64)))
        await joined.wait()
        joined.clear()
        with pytest.raises(InputFailure) as bad:
            await flow.url_fetch(request(url, 0))
        assert bad.value.code is ErrorCode.BAD_REQUEST
        assert not joined.is_set() and not leader.done() and not follower.done()
        assert len(calls) == 1
        source.release.set()
        assert await leader == await follower == "article"

    assert [json.loads(call.content)["model"] for call in calls] == [
        "reader",
        "processor",
        "processor",
    ]
    assert json.loads(calls[0].content)["max_tokens"] == 128


async def test_invalid_override_cannot_join_a_valid_fetch_leader() -> None:
    assert tuple(signature(FetchWorkflow.url_fetch).parameters) == ("self", "request")
    assert "options" in signature(URLFetchRequest).parameters
    store = URLStore()
    url = normalize_url("https://example.com/page")
    gate = CapacityGate(1)
    logger, stream = structured_test_logger("tests.fetch.option-flight")
    entered, release = asyncio.Event(), asyncio.Event()
    joined = _event_signal(logger, "singleflight_joined")
    bodies: list[object] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        entered.set()
        await release.wait()
        return httpx.Response(
            200, json={"results": [{"url": url, "full_content": "article"}], "errors": []}
        )

    client = FakeLLMClient("llm", text_result="summary")
    invocation = LLMInvocation("llm", "model", {})
    stages = make_llm_stages(
        {"llm": client},
        judge=invocation,
        safety=invocation,
        content_clean=invocation,
        focus_summary=invocation,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        adapter = ParallelExtract(
            name="p",
            api_url="https://api.example.test",
            secret=SecretValue("synthetic"),
            http_executor=HttpExecutor(http, RetryPolicy(1, 0, 0, 5), provider_name="p"),
        )
        provider = pooled_web(
            adapter,
            gate,
            policies={"fetch": adapter.fetch_policy},
            adapter_key=("extract", "fetch"),
        )
        view = fetch_view(provider)
        fetch = FetchWorkflow(
            fetch_view=view,
            store=store,
            scheduler=FetchScheduler(view, stages),
            stages=stages,
            logger=logger,
        )

        async def invoke(marker: str, focus: str = " pricing ") -> str:
            return await fetch.url_fetch(
                URLFetchRequest(
                    "https://EXAMPLE.com/page",
                    focus,
                    options={"p": FetchOverrides(extra_body={"objective": marker})},
                )
            )

        async with asyncio.timeout(_WAIT_TIMEOUT_SECONDS), asyncio.TaskGroup() as tasks:
            leader = tasks.create_task(invoke("leader-marker"))
            await entered.wait()
            follower = tasks.create_task(
                fetch.url_fetch(
                    URLFetchRequest(
                        str(url),
                        "pricing",
                        options={"p": FetchOverrides(extra_body={"objective": "other-marker"})},
                    )
                )
            )
            await joined.wait()
            pending = store.get(url)
            with pytest.raises(InputFailure) as bad:
                await fetch.url_fetch(
                    URLFetchRequest(
                        str(url), "pricing", options={"missing-marker": FetchOverrides()}
                    )
                )
            assert bad.value.code is ErrorCode.BAD_REQUEST
            assert "missing-marker" not in str(bad.value)
            assert stream.getvalue().count("event=singleflight_joined ") == 1
            assert store.get(url) is pending and gate.in_use == 1
            assert not leader.done() and not follower.done()

            joined.clear()
            departing = tasks.create_task(invoke("cancelled-marker"))
            await joined.wait()
            departing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await departing
            different = _event_signal(logger, "singleflight_leader")
            other = tasks.create_task(invoke("focus-marker", "availability"))
            await different.wait()
            assert not other.done() and not client.text_calls
            release.set()
            assert await leader == await follower == await other == "summary"

    assert bodies == [
        {
            "urls": [str(url)],
            "advanced_settings": {"full_content": True},
            "objective": "leader-marker",
        }
    ]
    assert gate.in_use == 0
    assert len(client.json_calls) == len(client.text_calls) == 2
    assert [m[-1]["content"].splitlines()[0] for _, m in client.text_calls] == [
        "Focus: pricing",
        "Focus: availability",
    ]
    assert "-marker" not in repr((client.json_calls, client.text_calls, store.get(url)))
    assert "-marker" not in stream.getvalue()


async def test_url_fetch_singleflight_shares_exact_request_and_serializes_different_focus() -> None:
    store = URLStore()
    url = normalize_url("https://example.com/page")
    store.admit(url, "known")
    client = _SingleflightClient()
    provider = _ControlledFetch()
    logger, _ = structured_test_logger("tests.fetch.singleflight-overlap")
    joined = _event_signal(logger, "singleflight_joined")
    orchestrator = _build(store, client, provider, logger=logger)

    first = asyncio.create_task(orchestrator.url_fetch(URLFetchRequest(str(url))))
    await provider.entered.wait()
    second = asyncio.create_task(orchestrator.url_fetch(URLFetchRequest(str(url))))
    await asyncio.wait_for(joined.wait(), timeout=_WAIT_TIMEOUT_SECONDS)
    joined.clear()
    departing = asyncio.create_task(orchestrator.url_fetch(URLFetchRequest(str(url))))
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
    same_focus_first = asyncio.create_task(
        orchestrator.url_fetch(URLFetchRequest(str(url), "pricing"))
    )
    await _await_focus(client, "pricing")
    joined.clear()
    same_focus_second = asyncio.create_task(
        orchestrator.url_fetch(URLFetchRequest(str(url), " pricing "))
    )
    await asyncio.wait_for(joined.wait(), timeout=_WAIT_TIMEOUT_SECONDS)
    client.release_event("pricing").set()
    assert tuple(await asyncio.gather(same_focus_first, same_focus_second)) == (
        "summary:pricing",
        "summary:pricing",
    )
    assert client.focus_calls.count("pricing") == 1

    client.release_event("alpha")
    alpha = asyncio.create_task(orchestrator.url_fetch(URLFetchRequest(str(url), "alpha")))
    await _await_focus(client, "alpha")
    client.release_event("beta")
    next_leader = _event_signal(logger, "singleflight_leader")
    beta = asyncio.create_task(orchestrator.url_fetch(URLFetchRequest(str(url), "beta")))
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
    one = asyncio.create_task(orchestrator.url_fetch(URLFetchRequest(str(url), "one")))
    await _await_focus(client, "one")
    client.release_event("two")
    two = asyncio.create_task(orchestrator.url_fetch(URLFetchRequest(str(other), "two")))
    await _await_focus(client, "two")
    assert client.active == 2
    client.release_event("one").set()
    client.release_event("two").set()
    assert tuple(await asyncio.gather(one, two)) == ("summary:one", "summary:two")


@pytest.mark.parametrize("failure", [False, True], ids=["shared-result", "shared-error"])
async def test_direct_fetch_shares_normalized_focus_and_serializes_other_focus(
    failure: bool, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway.storage.url_store")
    store = URLStore()
    url = normalize_url("https://example.com/direct")
    logger, _ = structured_test_logger("tests.fetch.direct-focus")
    joined = _event_signal(logger, "singleflight_joined")
    client = _SingleflightClient()
    if failure:
        client.failing_focus = "alpha"
    provider = _ControlledFetch()
    fetch = _build(store, client, provider, logger=logger)

    async def summarize(address: str, focus: str) -> str | ExecutionFailure:
        try:
            return await fetch.url_fetch(URLFetchRequest(address, focus))
        except ExecutionFailure as exc:
            return exc

    async with asyncio.timeout(_WAIT_TIMEOUT_SECONDS), asyncio.TaskGroup() as tasks:
        leader = tasks.create_task(summarize(str(url), "alpha"))
        await provider.entered.wait()
        follower = tasks.create_task(summarize(" HTTPS://EXAMPLE.COM/direct ", " alpha "))
        await joined.wait()
        next_leader = _event_signal(logger, "singleflight_leader")
        other = tasks.create_task(summarize(str(url), "beta"))
        await next_leader.wait()
        assert provider.calls == [url] and client.focus_calls == []

        provider.release.set()
        await _await_focus(client, "alpha")
        assert client.focus_calls == ["alpha"]
        client.release_event("alpha").set()
        result, shared = await leader, await follower
        if failure:
            assert (
                isinstance(result, ExecutionFailure) and result.code is ErrorCode.LLM_STAGE_FAILED
            )
            assert shared is result
        else:
            assert result == shared == "summary:alpha"
        await _await_focus(client, "beta")
        client.release_event("beta").set()
        assert await other == "summary:beta"
        assert client.focus_calls == ["alpha", "beta"]
        client.failing_focus = None
        assert await fetch.url_fetch(URLFetchRequest(str(url), "alpha")) == "summary:alpha"

    final = store.get(url)
    assert final is not None
    assert (final.status, final.raw_content, final.content) == (
        URLStatus.READY,
        f"raw:{url}",
        f"content:{url}",
    )
    assert provider.calls == [url] and client.judge_calls == client.safety_calls == 1
    assert client.focus_calls == ["alpha", "beta", "alpha"] and client.max_active == 1
    commits = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if vars(record).get("gateway_event") == "url_state_committed"
    ]
    assert [commit for commit in commits if commit["previous_status"] is None] == [
        {"previous_status": None, "status": "need_fetch"}
    ]


@pytest.mark.parametrize("before_creation", [True, False], ids=["waiting-for-lock", "in-provider"])
async def test_cancelled_direct_leader_retries_from_last_committed_state(
    before_creation: bool,
) -> None:
    store = URLStore()
    url = normalize_url("https://example.com/interrupted")
    client = _SingleflightClient()
    provider = _ControlledFetch()
    logger, _ = structured_test_logger("tests.fetch.direct-cancellation")
    leader = _event_signal(logger, "singleflight_leader")
    fetch = _build(store, client, provider, logger=logger)
    async with asyncio.timeout(_WAIT_TIMEOUT_SECONDS), asyncio.TaskGroup() as tasks:
        async with store.serialization(url) if before_creation else nullcontext():
            request = tasks.create_task(fetch.url_fetch(URLFetchRequest(str(url))))
            await (leader if before_creation else provider.entered).wait()
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
            snapshot = store.get(url)
            if before_creation:
                assert snapshot is None and provider.calls == []
            else:
                assert snapshot is not None and provider.calls == [url]
                assert (snapshot.status, snapshot.raw_content, snapshot.content) == (
                    URLStatus.NEED_FETCH,
                    "",
                    "",
                )
            assert client.judge_calls == client.safety_calls == 0

        provider.release.set()
        assert await fetch.url_fetch(URLFetchRequest(str(url))) == f"content:{url}"
    assert provider.calls == ([url] if before_creation else [url, url])
    assert client.judge_calls == client.safety_calls == 1
    final = store.get(url)
    assert final is not None and final.status is URLStatus.READY


async def test_independent_direct_urls_enter_provider_before_either_returns() -> None:
    store = URLStore()
    client = _SingleflightClient()
    provider = _ControlledFetch()
    fetch = _build(store, client, provider)
    first = normalize_url("https://example.com/first")
    second = normalize_url("https://example.com/second")

    async with asyncio.timeout(_WAIT_TIMEOUT_SECONDS), asyncio.TaskGroup() as tasks:
        one = tasks.create_task(fetch.url_fetch(URLFetchRequest(str(first))))
        await provider.entered.wait()
        provider.entered.clear()
        two = tasks.create_task(fetch.url_fetch(URLFetchRequest(str(second))))
        await provider.entered.wait()
        assert provider.calls == [first, second]
        for url in (first, second):
            pending = store.get(url)
            assert pending is not None and pending.status is URLStatus.NEED_FETCH
        provider.release.set()
        assert (await one, await two) == (f"content:{first}", f"content:{second}")

    for url in (first, second):
        ready = store.get(url)
        assert ready is not None
        assert (ready.status, ready.raw_content, ready.content) == (
            URLStatus.READY,
            f"raw:{url}",
            f"content:{url}",
        )
    assert client.judge_calls == client.safety_calls == 2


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
        leader = tasks.create_task(fetch.url_fetch(URLFetchRequest(str(url), "alpha")))
        await _await_focus(client, "alpha")
        follower = tasks.create_task(fetch.url_fetch(URLFetchRequest(str(url), " alpha ")))
        await joined.wait()
        next_leader = _event_signal(logger, "singleflight_leader")
        independent = tasks.create_task(fetch.url_fetch(URLFetchRequest(str(url), "beta")))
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
        assert await fetch.url_fetch(URLFetchRequest(str(url), "alpha")) == "summary:alpha"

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
    gate = CapacityGate(1, logger=logger)
    client = FocusClient("llm")
    clients = {"llm": pooled_test_llm(client, gate)}
    llm = ProcessingScheduler(
        public_pool=processing_pool(
            clients, ("first", LLMInvocation("llm", "a")), ("second", LLMInvocation("llm", "b"))
        ),
        stage_pools={},
        request_timeout_seconds=_WAIT_TIMEOUT_SECONDS,
        logger=logger,
    )
    stages = LLMStages(fetch_scheduler=llm)
    fetch = FetchWorkflow(
        store=store,
        scheduler=FetchScheduler({}, stages),
        fetch_view={},
        stages=stages,
        logger=logger,
    )

    async def invoke(url: NormalizedURL, request_id: str) -> str:
        with bind_request_id(request_id):
            return await fetch.url_fetch(URLFetchRequest(str(url), "pricing"))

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
            return await orchestrator.url_fetch(URLFetchRequest(str(url)))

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
