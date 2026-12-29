import asyncio
import json
import logging
import time
import tomllib
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import aclosing, asynccontextmanager, nullcontext
from pathlib import Path
from unittest.mock import create_autospec

import httpx
import pytest

from agent_search_gateway.concurrency import CapacityGate, CapacityLease
from agent_search_gateway.config.resolve import resolve_config
from agent_search_gateway.contracts.execution import (
    ChatMessage,
    FetchReservation,
    LLMInvocation,
    NativeAdapters,
    ReservableFetchProvider,
)
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.options import OptionError, PreparedOptions
from agent_search_gateway.contracts.requests import (
    FetchOverrides,
    URLFetchRequest,
    parse_fetch_request,
)
from agent_search_gateway.contracts.results import StageDecision, URLFetchCandidate
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.credentials.rate_limit import (
    RateGate,
    ResolvedRatePolicy,
    ResolvedRateWindow,
    SelectionBudget,
    consume_initial_rate_budget,
)
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ErrorCode, ExecutionFailure
from agent_search_gateway.fetch.options import FetchPreflight
from agent_search_gateway.fetch.sources import FetchOutcome, FetchScheduler
from agent_search_gateway.fetch.workflow import FetchWorkflow
from agent_search_gateway.llm.stages import LLMStages
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.observability.context import current_invocation, instance_context
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.llm.pooled import PooledLLMClient
from agent_search_gateway.providers.native.parallel.extract import ParallelExtract
from agent_search_gateway.providers.native.pooled import PooledWebProvider
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime.bindings import BoundInstance, RuntimeBindings, build_bindings
from agent_search_gateway.storage.url_store import URLStatus, URLStore
from agent_search_gateway.url_normalization import NormalizedURL, normalize_url
from tests.support.agent_cli import write_fake_cli
from tests.support.alphaxiv import AlphaXivRecorder
from tests.support.controlled import ManualClock
from tests.support.fakes import pooled_web
from tests.support.fetch_view import fetch_view
from tests.support.http import llm_text_response, recording_response_transport
from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML
from tests.support.llm_stages import make_llm_stages


@asynccontextmanager
async def _fetch_bindings(
    data: Mapping[str, object], transport: httpx.MockTransport
) -> AsyncIterator[RuntimeBindings]:
    config = resolve_config(data, builtin_definitions(), {"POST_KEY": "post", "KEY": "key"})

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport)

    async with aclosing(await build_bindings(config, http_client_factory=factory)) as bindings:
        yield bindings


async def test_two_extract_instances_keep_separate_options_and_wait_budgets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    data["providers"]["tavily"] = {
        "credentials": [{"api_url": "https://extract.test", "api_key_env": "KEY"}],
        "instances": [
            {"endpoint": "extract", "interface": "fetch", "name": name, "enabled": True}
            for name in ("basic", "advanced")
        ],
    }
    data["providers"]["jina"] = {
        "credentials": [{"api_url": "https://reader.test"}],
        "instances": [
            {"interface": "fetch", "endpoint": "reader", "name": "reader", "enabled": True}
        ],
    }
    data["fetch"] = {"order": [{"provider": "tavily", "instance": "basic"}, {"provider": "jina"}]}
    url = normalize_url("https://example.org/article")
    request = parse_fetch_request(
        {
            "url": str(url),
            "focus": None,
            "options": {
                "tavily": {
                    "extra_body": {"format": "markdown"},
                    "instances": {"advanced": {"extra_body": {"format": "text"}}},
                }
            },
        }
    )
    sent: list[tuple[str, object]] = []
    judged: list[str] = []
    budgets: list[SelectionBudget] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.host, json.loads(request.content)))
        if request.url.host == "reader.test":
            return httpx.Response(200, text="reader")
        body = "basic" if len(sent) == 1 else "advanced"
        return httpx.Response(200, json={"results": [{"url": url, "raw_content": body}]})

    async def judge(body: str) -> StageDecision:
        judged.append(body)
        return StageDecision(body == "advanced")

    fetch_reserved = PooledWebProvider.fetch_reserved

    async def observe(
        provider: PooledWebProvider,
        url: NormalizedURL,
        first: FetchReservation,
        budget: SelectionBudget,
        *,
        effective_options: PreparedOptions | None = None,
    ) -> URLFetchCandidate:
        budgets.append(budget)
        return await fetch_reserved(
            provider, url, first, budget, effective_options=effective_options
        )

    async with _fetch_bindings(data, httpx.MockTransport(respond)) as bindings:
        view = bindings.fetch_view
        prepared = FetchPreflight(view).prepare_fetch_options(request.options, url=url)
        stages = _stages()
        monkeypatch.setattr(stages, "judge", judge)
        monkeypatch.setattr(PooledWebProvider, "fetch_reserved", observe)
        scheduler = FetchScheduler(view, stages)
        outcome = await scheduler.fetch_until_accepted(url, prepared=prepared)

    assert sent == [
        ("extract.test", {"urls": [url], "format": "markdown"}),
        ("reader.test", {"url": url}),
        ("extract.test", {"urls": [url], "format": "text"}),
    ]
    assert judged == ["basic", "reader", "advanced"]
    assert outcome == FetchOutcome("accepted", URLFetchCandidate("advanced"))
    assert len(budgets) == len({id(budget) for budget in budgets}) == 3


async def test_cooling_first_instance_does_not_delay_a_ready_reader() -> None:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    data["providers"]["tavily"] = {
        "credentials": [
            {"api_url": "https://extract.test", "api_key_env": "KEY", "min_interval_seconds": 60}
        ],
        "instances": [
            {"interface": "fetch", "endpoint": "extract", "name": "basic", "enabled": True},
            {"interface": "fetch", "endpoint": "extract", "name": "advanced", "enabled": True},
        ],
    }
    data["providers"]["jina"] = {
        "credentials": [{"api_url": "https://reader.test"}],
        "instances": [
            {"name": "reader", "interface": "fetch", "endpoint": "reader", "enabled": True}
        ],
    }
    url = normalize_url("https://example.org/article")
    sent: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.host)
        if request.url.host == "reader.test":
            return httpx.Response(200, text="ready")
        return httpx.Response(200, json={"results": [{"url": url, "raw_content": "first"}]})

    async with _fetch_bindings(data, httpx.MockTransport(respond)) as bindings:
        view = bindings.fetch_view
        scheduler = FetchScheduler(view, _stages())
        async with asyncio.timeout(2):
            for body in ("first", "ready"):
                prepared = FetchPreflight(view).prepare_fetch_options({}, url=url)
                result = await scheduler.fetch_until_accepted(url, prepared=prepared)
                assert result.candidate is not None and result.candidate.raw_content == body
                assert not result.failures
    assert sent == ["extract.test", "reader.test"]


async def test_paper_only_fetch_filters_before_reservation_and_requests_full_text() -> None:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    data["providers"]["alphaxiv"] = {
        "credentials": [{"api_url": "https://paper.test", "api_key_env": "KEY"}],
        "instances": [
            {
                "name": "get_paper_content",
                "interface": "fetch",
                "endpoint": "get_paper_content",
                "enabled": True,
            }
        ],
    }
    recorder = AlphaXivRecorder()

    async with _fetch_bindings(data, httpx.MockTransport(recorder)) as bindings:
        view = bindings.fetch_view
        scheduler = FetchScheduler(view, _stages())
        preflight = FetchPreflight(view)
        ordinary = normalize_url("https://example.org/article")
        with pytest.raises(ExecutionFailure) as caught:
            await scheduler.fetch_until_accepted(
                ordinary, prepared=preflight.prepare_fetch_options({}, url=ordinary)
            )
        assert caught.value.code is ErrorCode.NO_URL_FETCH_PROVIDERS
        assert not recorder.calls
        paper = normalize_url("https://arxiv.org/pdf/1706.03762v2.pdf")
        result = await scheduler.fetch_until_accepted(
            paper, prepared=preflight.prepare_fetch_options({}, url=paper)
        )
        assert result.kind == "accepted"
    assert recorder.tool_names == ["get_paper_content"]
    assert recorder.calls[0].arguments == {"url": paper, "fullText": True}


async def test_llm_fetch_and_judge_share_a_single_slot() -> None:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    local = data["providers"]["local"]
    local["credentials"][0]["max_concurrency"] = 1
    local["instances"].append(
        {
            "protocol": "openai",
            "endpoint": "responses",
            "name": "read",
            "interface": "fetch",
            "model": "reader",
            "enabled": True,
        }
    )
    url = normalize_url("https://example.org/article")
    sent: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        sent.append(model)
        reply = "## Content\nbody" if model == "reader" else '{"ok": true}'
        return llm_text_response(request, reply)

    async with _fetch_bindings(data, httpx.MockTransport(respond)) as bindings:
        judge = bindings.directory[InstanceKey("local", "A")]
        stage = judge.resolved.invocation
        assert isinstance(stage, LLMInvocation) and isinstance(judge.target, PooledLLMClient)
        assert bindings.fetch_view[InstanceKey("local", "read")].target is judge.target
        stages = make_llm_stages(
            {"local": judge.target},
            judge=stage,
            safety=stage,
            content_clean=stage,
            focus_summary=stage,
        )
        view = bindings.fetch_view
        prepared = FetchPreflight(view).prepare_fetch_options({}, url=url)
        scheduler = FetchScheduler(view, stages)
        async with asyncio.timeout(2):
            result = await scheduler.fetch_until_accepted(url, prepared=prepared)
        assert result.candidate == URLFetchCandidate("body", "body")
    assert sent == ["reader", "same"]


async def test_agent_fetch_uses_its_bound_model_without_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    command = write_fake_cli(
        tmp_path,
        r"""
        model = sys.argv[sys.argv.index("--model") + 1]
        print(json.dumps({"status": "SUCCESS", "response": "## Content\n" + model}))
        """,
    )
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    data["providers"]["antigravity"] = {
        "credentials": [{"command": str(command)}],
        "instances": [{"name": "read", "interface": "fetch", "enabled": True, "model": "chosen"}],
    }
    transport, sent = recording_response_transport(500, b"")
    url = normalize_url("https://example.org/article")
    async with _fetch_bindings(data, transport) as bindings:
        view = bindings.fetch_view
        prepared = FetchPreflight(view).prepare_fetch_options({}, url=url)
        assert not prepared
        scheduler = FetchScheduler(view, _stages())
        async with asyncio.timeout(3):
            result = await scheduler.fetch_until_accepted(url, prepared=prepared)
        assert result.candidate == URLFetchCandidate("chosen", "chosen")
    assert not sent


class _AlwaysAcceptJudge:
    name = "judge"

    async def complete_json(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> Mapping[str, object]:
        return {"ok": True}

    async def complete_text(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> str:
        return "unused"

    async def aclose(self) -> None:
        return None


class _ControlledFetchProvider:
    def __init__(self, name: str, *, hold: bool = False) -> None:
        self.name = name
        self.hold = hold
        self.calls: list[NormalizedURL] = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.active = 0
        self.max_active = 0

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        self.calls.append(url)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.entered.set()
        try:
            if self.hold:
                await self.release.wait()
            return URLFetchCandidate(raw_content=f"raw:{self.name}:{url}")
        finally:
            self.active -= 1


@pytest.mark.parametrize("consumed", [True, False])
async def test_scheduler_releases_an_opaque_non_web_reservation(
    consumed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = CapacityGate(1)

    class Ticket:
        def __init__(self, lease: CapacityLease) -> None:
            self._lease = lease

        async def release(self) -> None:
            await self._lease.release()

    class Provider(_ControlledFetchProvider):
        async def try_reserve_fetch(self) -> Ticket | None:
            acquired = await gate.try_lease()
            assert acquired is not None
            ticket = Ticket(acquired)
            issued.append(ticket)
            return ticket

        async def wait_fetch_available(self, budget: SelectionBudget) -> None:
            await gate.wait_until_available()

        async def fetch_reserved(
            self,
            url: NormalizedURL,
            first: FetchReservation,
            budget: SelectionBudget,
            *,
            effective_options: PreparedOptions | None = None,
        ) -> URLFetchCandidate:
            assert isinstance(first, Ticket) and first is issued[-1]
            received.append(first)
            await self.release.wait()
            if consumed:
                await first.release()
            return await self.fetch(url, effective_options=effective_options)

    issued: list[Ticket] = []
    received: list[object] = []
    implementation = Provider("opaque")
    provider: ReservableFetchProvider = implementation
    stages = _stages()
    judge = stages.judge

    async def judge_after_release(body: str) -> StageDecision:
        assert gate.in_use == 0
        return await judge(body)

    monkeypatch.setattr(stages, "judge", judge_after_release)
    bound = create_autospec(BoundInstance, instance=True)
    bound.fetch_provider.return_value = provider
    scheduler = FetchScheduler({InstanceKey(provider.name, "fetch"): bound}, stages)
    url = normalize_url("https://example.org/")
    task = asyncio.create_task(scheduler.fetch_until_accepted(url, prepared={}))
    try:
        await _until(lambda: bool(received))
        assert gate.in_use == 1
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert gate.in_use == 0
    implementation.release.set()
    assert (await scheduler.fetch_until_accepted(url, prepared={})).kind == "accepted"
    assert len(issued) == 2 and received == issued
    assert gate.in_use == 0


@asynccontextmanager
async def _llm_fetch_pair(sent: list[str]) -> AsyncIterator[RuntimeBindings]:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    local = data["providers"]["local"]
    local["credentials"][0]["max_concurrency"] = 1
    local["credentials"][0]["min_interval_seconds"] = 10
    for name, endpoint in (
        ("reader", "responses"),
        ("same-pair", "responses"),
        ("other", "chat_completions"),
    ):
        local["instances"].append(
            dict(name=name, model=name, interface="fetch", protocol="openai", endpoint=endpoint)
        )

    def respond(request: httpx.Request) -> httpx.Response:
        identity = current_invocation()
        assert identity is not None and identity.interface == "fetch"
        assert identity.instance == json.loads(request.content)["model"]
        sent.append(request.url.path)
        return llm_text_response(request, "## Content\nbody")

    async with _fetch_bindings(data, httpx.MockTransport(respond)) as bindings:
        yield bindings


@pytest.mark.parametrize("sibling", ["other", "same-pair"])
async def test_bound_llm_fetch_owns_its_ticket_without_scheduler_context(sibling: str) -> None:
    sent: list[str] = []
    url = normalize_url("https://example.test/page")
    async with _llm_fetch_pair(sent) as bindings:
        owner = bindings.fetch_view[InstanceKey("local", "reader")].fetch_provider()
        other = bindings.fetch_view[InstanceKey("local", sibling)].fetch_provider()
        ticket = await owner.try_reserve_fetch()
        assert ticket is not None
        try:
            with pytest.raises(ValueError, match="another instance"):
                await other.fetch_reserved(url, ticket, SelectionBudget(1))
            assert not sent
            assert await other.try_reserve_fetch() is None
            result = await owner.fetch_reserved(url, ticket, SelectionBudget(1))
            assert result.raw_content == "body"
        finally:
            await ticket.release()
        assert sent == ["/v1/responses"]
        assert current_invocation() is None


@pytest.mark.parametrize("reason", ["another instance", "another pool"])
async def test_llm_fetch_rejects_unowned_tickets_before_preparing(
    reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = normalize_url("https://example.test/page")
    sent: list[str] = []

    owner_key = InstanceKey("local", "reader")
    foreign = reason == "another pool"
    other_key = owner_key if foreign else InstanceKey("local", "other")
    async with (
        _llm_fetch_pair(sent) as bindings,
        _llm_fetch_pair(sent) if foreign else nullcontext(bindings) as other,
    ):
        original = bindings.fetch_view[owner_key]
        owner = original.fetch_provider()
        assert isinstance(original.target, PooledLLMClient)
        gate = original.target._pool._members[0].capacity
        assert gate is not None
        recipient = other.fetch_view[other_key]
        assert isinstance(recipient.target, PooledLLMClient)
        prepare = create_autospec(recipient.target.prepare_request)
        monkeypatch.setattr(recipient.target, "prepare_request", prepare)
        with instance_context(owner_key, "fetch"):
            ticket = await owner.try_reserve_fetch()
            assert ticket is not None
            try:
                with instance_context(other_key, "fetch"), pytest.raises(ValueError, match=reason):
                    await recipient.fetch_provider().fetch_reserved(url, ticket, SelectionBudget(1))
                prepare.assert_not_called()
                assert not sent and gate.in_use == 1
                result = await owner.fetch_reserved(url, ticket, SelectionBudget(1))
                assert result.raw_content == "body"
            finally:
                await ticket.release()
        assert sent == ["/v1/responses"] and gate.in_use == 0


async def test_llm_fetch_preparation_failure_frees_the_slot_for_another_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = normalize_url("https://example.test/page")
    owner_key, other_key = InstanceKey("local", "reader"), InstanceKey("local", "other")
    sent: list[str] = []

    async with _llm_fetch_pair(sent) as bindings:
        original = bindings.fetch_view[owner_key]
        assert isinstance(original.target, PooledLLMClient)
        failure = ExecutionFailure(ErrorCode.LLM_STAGE_FAILED, "preparation failed")
        prepare = create_autospec(original.target.prepare_request, side_effect=failure)
        monkeypatch.setattr(original.target, "prepare_request", prepare)
        with instance_context(owner_key, "fetch"):
            owner = original.fetch_provider()
            ticket = await owner.try_reserve_fetch()
            assert ticket is not None
            with pytest.raises(ExecutionFailure) as caught:
                await owner.fetch_reserved(url, ticket, SelectionBudget(1))
            assert caught.value is failure and not sent

        with instance_context(other_key, "fetch"):
            sibling = bindings.fetch_view[other_key].fetch_provider()
            fresh = await sibling.try_reserve_fetch()
            assert fresh is not None
            result = await sibling.fetch_reserved(url, fresh, SelectionBudget(1))
            assert result.raw_content == "body"
        assert sent == ["/v1/chat/completions"]


async def test_fetch_rejects_foreign_pool_before_preparing_options() -> None:
    gate = CapacityGate(1)
    rate = RateGate(ResolvedRatePolicy(windows=()))
    a, b = _ControlledFetchProvider("a"), _ControlledFetchProvider("b")
    owner, other = (
        pooled_web(a, gate, rate, adapter_key=("fetch", "fetch")),
        pooled_web(b, gate, rate, adapter_key=("fetch", "fetch")),
    )
    url = normalize_url("https://example.org/")
    ticket = await owner.try_reserve_fetch()
    assert ticket is not None
    try:
        with pytest.raises(ValueError, match="another pool"):
            await other.fetch_reserved(
                url, ticket, SelectionBudget(1), effective_options=PreparedOptions({}, False)
            )
        assert gate.in_use == 1
        await owner.fetch_reserved(url, ticket, SelectionBudget(1))
        with pytest.raises(RuntimeError, match="no longer available"):
            await owner.fetch_reserved(url, ticket, SelectionBudget(1))
        assert a.calls == [url] and not b.calls
    finally:
        await ticket.release()
    assert gate.in_use == 0


async def test_native_fetch_releases_only_its_own_ticket_on_preparation_failure() -> None:
    gate = CapacityGate(1)
    adapter = _ControlledFetchProvider("native")
    provider = pooled_web(adapter, gate, adapter_key=("fetch", "fetch"))
    url = normalize_url("https://example.org/")
    options = PreparedOptions({}, False)
    foreign = await gate.try_lease()
    assert foreign is not None
    try:
        with pytest.raises(TypeError, match="credential reservation"):
            await provider.fetch_reserved(
                url, foreign, SelectionBudget(1), effective_options=options
            )
        assert gate.in_use == 1
    finally:
        await foreign.release()

    ticket = await provider.try_reserve_fetch()
    assert ticket is not None
    with pytest.raises(OptionError, match="Unsupported provider operation"):
        await provider.fetch_reserved(url, ticket, SelectionBudget(1), effective_options=options)
    assert gate.in_use == 0
    assert not adapter.calls


def _stages() -> LLMStages:
    invocation = LLMInvocation("judge", "model", {})
    return make_llm_stages(
        {"judge": _AlwaysAcceptJudge()},
        judge=invocation,
        safety=invocation,
        content_clean=invocation,
        focus_summary=invocation,
    )


def _scheduler(
    providers: list[_ControlledFetchProvider],
    capacities: dict[str, CapacityGate],
    clock: ManualClock | None = None,
    rates: dict[str, RateGate] | None = None,
) -> FetchScheduler:
    stages = _stages()
    facades = [
        pooled_web(
            provider,
            capacities[provider.name],
            (rates or {}).get(provider.name),
            adapter_key=("reader", "fetch"),
            monotonic=clock.monotonic if clock else time.monotonic,
            sleep=clock.sleep if clock else asyncio.sleep,
        )
        for provider in providers
    ]
    return FetchScheduler(
        fetch_view(*facades),
        stages,
        monotonic=clock.monotonic if clock else time.monotonic,
        request_timeout_seconds=0.5 if clock else 30,
    )


async def test_ineligible_provider_spends_no_selection_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = _ControlledFetchProvider("first"), _ControlledFetchProvider("second")
    gates = {"first": CapacityGate(1), "second": CapacityGate(1)}
    scheduler = _scheduler([first, second], gates)
    budgets: list[SelectionBudget] = []

    def count_budget(timeout: float) -> SelectionBudget:
        budgets.append(SelectionBudget(timeout))
        return budgets[-1]

    checked: list[str] = []

    def decline(provider: PooledWebProvider, url: NormalizedURL) -> bool:
        checked.append(provider.name)
        return provider.name != "first"

    monkeypatch.setattr("agent_search_gateway.fetch.sources.SelectionBudget", count_budget)
    monkeypatch.setattr(PooledWebProvider, "supports_url", decline, raising=False)
    url = normalize_url("https://example.org/")
    assert (await scheduler.fetch_until_accepted(url, prepared={})).kind == "accepted"
    assert checked == ["first", "second"]
    assert len(budgets) == 1
    assert gates["first"].max_observed_in_use == 0 and not first.calls
    assert gates["second"].max_observed_in_use == 1 and second.calls == [url]


async def test_fetch_scheduler_uses_available_provider_without_parallel_attempts_for_one_job() -> (
    None
):
    url = normalize_url("https://example.com/one")

    first = _ControlledFetchProvider("first")
    second = _ControlledFetchProvider("second")
    capacities = {"first": CapacityGate(1), "second": CapacityGate(1)}
    scheduler = _scheduler([first, second], capacities)

    held_first = await capacities["first"].try_lease()
    assert held_first is not None
    try:
        result = await scheduler.fetch_until_accepted(url, prepared={})
    finally:
        await held_first.release()
    assert result.kind == "accepted"
    assert first.calls == []
    assert second.calls == [url]

    wait_first = _ControlledFetchProvider("first")
    wait_second = _ControlledFetchProvider("second")
    wait_capacities = {"first": CapacityGate(1), "second": CapacityGate(1)}
    wait_scheduler = _scheduler([wait_first, wait_second], wait_capacities)
    held_a = await wait_capacities["first"].try_lease()
    held_b = await wait_capacities["second"].try_lease()
    assert held_a is not None and held_b is not None
    waiting_task = asyncio.create_task(wait_scheduler.fetch_until_accepted(url, prepared={}))
    await asyncio.sleep(0)
    assert wait_first.calls == [] and wait_second.calls == []
    await held_b.release()
    waited_result = await waiting_task
    await held_a.release()
    assert waited_result.kind == "accepted"
    assert wait_first.calls == []
    assert wait_second.calls == [url]

    order_first = _ControlledFetchProvider("first")
    order_second = _ControlledFetchProvider("second")
    order_capacities = {"first": CapacityGate(1), "second": CapacityGate(1)}
    order_result = await _scheduler(
        [order_first, order_second],
        order_capacities,
    ).fetch_until_accepted(url, prepared={})
    assert order_result.kind == "accepted"
    assert order_first.calls == [url]
    assert order_second.calls == []

    parallel_first = _ControlledFetchProvider("first", hold=True)
    parallel_second = _ControlledFetchProvider("second", hold=True)
    parallel_capacities = {"first": CapacityGate(1), "second": CapacityGate(1)}
    parallel_scheduler = _scheduler([parallel_first, parallel_second], parallel_capacities)
    url_two = normalize_url("https://example.com/two")
    task_one = asyncio.create_task(parallel_scheduler.fetch_until_accepted(url, prepared={}))
    await parallel_first.entered.wait()
    task_two = asyncio.create_task(parallel_scheduler.fetch_until_accepted(url_two, prepared={}))
    await parallel_second.entered.wait()
    assert parallel_first.active == 1
    assert parallel_second.active == 1
    assert parallel_first.max_active == 1
    assert parallel_second.max_active == 1
    parallel_first.release.set()
    parallel_second.release.set()
    results = await asyncio.gather(task_one, task_two)
    assert [result.kind for result in results] == ["accepted", "accepted"]


async def test_fetch_prefers_rate_ready_provider_over_earlier_limited_provider() -> None:
    first = _ControlledFetchProvider("first")
    second = _ControlledFetchProvider("second")
    capacities = {"first": CapacityGate(1), "second": CapacityGate(1)}
    gate = RateGate(ResolvedRatePolicy(min_interval_seconds=3600))
    await gate.permit(timeout_seconds=0)
    rates = {first.name: gate}
    url = normalize_url("https://example.test")

    result = await _scheduler([first, second], capacities, rates=rates).fetch_until_accepted(
        url, prepared={}
    )

    assert result.kind == "accepted"
    assert first.calls == []
    assert second.calls == [url]


async def _blocked_gate(
    rates: dict[str, RateGate], name: str, clock: ManualClock, interval: float
) -> RateGate:
    gate = RateGate(
        ResolvedRatePolicy(min_interval_seconds=interval),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    await gate.permit(timeout_seconds=0)
    rates[name] = gate
    return gate


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(1):
        while not condition():
            await asyncio.sleep(0)


@asynccontextmanager
async def _fetching(scheduler: FetchScheduler) -> AsyncIterator[asyncio.Task[FetchOutcome]]:
    task = asyncio.create_task(
        scheduler.fetch_until_accepted(normalize_url("https://example.test"), prepared={})
    )
    try:
        yield task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_fetch_wakes_at_observed_rate_opening_after_slow_logging(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock()
    provider = _ControlledFetchProvider("limited")
    capacities = {"limited": CapacityGate(1)}
    rates: dict[str, RateGate] = {}
    await _blocked_gate(rates, provider.name, clock, 0.375)

    def slow_log(record: logging.LogRecord) -> None:
        if getattr(record, "gateway_event", None) == "rate_limit_waiting":
            clock.now += 0.25

    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(caplog.handler, "emit", slow_log)
    async with _fetching(_scheduler([provider], capacities, clock, rates)) as task:
        await _until(lambda: bool(clock.sleepers))
        assert list(clock.sleepers.values()) == [0.375]
        await clock.advance_to(0.375)
        assert (await asyncio.wait_for(task, 1)).kind == "accepted"


@pytest.mark.parametrize("wake_at", [0.5, 2.0])
async def test_fetch_all_rate_blocked_expires_even_if_late_wakeup_finds_capacity(
    wake_at: float, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    clock = ManualClock()
    providers = [_ControlledFetchProvider("a"), _ControlledFetchProvider("b")]
    capacities = {"a": CapacityGate(1), "b": CapacityGate(1)}
    rates: dict[str, RateGate] = {}
    for provider in providers:
        await _blocked_gate(rates, provider.name, clock, 1)
    scheduler = _scheduler(providers, capacities, clock, rates)
    async with _fetching(scheduler) as task:
        await _until(lambda: bool(clock.sleepers))
        assert set(clock.sleepers.values()) == {0.5}
        await clock.advance_to(wake_at)
        outcome = await asyncio.wait_for(task, 1)
    assert outcome.kind == "execution_failure"
    assert [f.reason for f in outcome.failures] == ["rate_limit_wait_timeout"] * 2
    assert not any(p.calls for p in providers)
    assert not clock.sleepers
    events = [
        (vars(r)["gateway_event"], vars(r)["gateway_fields"])
        for r in caplog.records
        if getattr(r, "gateway_event", None)
    ]
    for name in ("a", "b"):
        common = {
            "provider": name,
            "instance": "reader",
            "interface": "fetch",
            "stage": "fetch",
            "attempt": 1,
        }
        assert ("rate_limit_waiting", {**common, "estimated_wait_ms": 1000}) in events
        assert (
            "rate_limit_wait_timeout",
            {**common, "elapsed_ms": int(wake_at * 1000), "reason": "rate_limit_wait_timeout"},
        ) in events
    assert not any(event.startswith("http_") or "preview" in event for event, _ in events)
    await clock.advance_to(max(1, wake_at))
    fresh = await scheduler.fetch_until_accepted(normalize_url("https://example.test"), prepared={})
    assert fresh.kind == "accepted" and fresh.failures == ()


@pytest.mark.parametrize("acquired", [False, True])
async def test_first_http_permit_uses_remaining_selection_budget(
    acquired: bool, caplog: pytest.LogCaptureFixture
) -> None:
    clock = ManualClock()
    caplog.set_level(logging.DEBUG)
    capacities = {"a": CapacityGate(1)}
    rates: dict[str, RateGate] = {}
    if acquired:
        gate = RateGate(
            ResolvedRatePolicy((ResolvedRateWindow(2, 0.5),)),
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )
        await gate.permit(timeout_seconds=0)
        await clock.advance_to(0.1)
        await gate.permit(timeout_seconds=0)
        rates["a"] = gate
    else:
        gate = await _blocked_gate(rates, "a", clock, 0.4)
    started = clock.now
    sends: list[float] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        sends.append(clock.now)
        await clock.sleep(0.125)
        return httpx.Response(200, text="body")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        executor = HttpExecutor(
            client,
            RetryPolicy(2, 0, 0, 0.5),
            provider_name="a",
            rate_gate=gate,
            monotonic=clock.monotonic,
        )

        class RacedProvider(_ControlledFetchProvider):
            async def fetch(
                self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
            ) -> URLFetchCandidate:
                # Another request wins the permit after the scheduler's read-only estimate.
                await gate.permit(timeout_seconds=0)
                self.entered.set()
                body = await executor.request_text("GET", str(url), stage="fetch")
                return URLFetchCandidate(body)

        provider = RacedProvider("a")
        scheduler = _scheduler([provider], capacities, clock, rates)
        async with _fetching(scheduler) as task:
            await _until(lambda: bool(clock.sleepers))
            await clock.advance_to(started + 0.4)
            async with asyncio.timeout(1):
                await provider.entered.wait()
            assert list(clock.sleepers.values()) == pytest.approx([started + 0.5])
            await clock.advance_to(started + 0.5)
            if acquired:
                assert sends == [clock.now]
                await clock.advance_to(clock.now + 0.125)
            outcome = await asyncio.wait_for(task, 1)

    events = [
        (vars(r)["gateway_event"], vars(r)["gateway_fields"])
        for r in caplog.records
        if getattr(r, "gateway_event", None)
    ]
    if acquired:
        assert outcome.kind == "accepted"
        assert [f["waited_ms"] for e, f in events if e == "rate_limit_acquired"] == [500]
        assert [f["elapsed_ms"] for e, f in events if e == "http_attempt_completed"] == [125]
    else:
        assert not sends
        assert outcome.kind == "execution_failure"
        assert [f.reason for f in outcome.failures] == ["rate_limit_wait_timeout"]
        assert [f["elapsed_ms"] for e, f in events if e == "rate_limit_wait_timeout"] == [500]
        assert not any(e.startswith("http_attempt") for e, _ in events)
    assert not clock.sleepers
    assert capacities["a"].in_use == 0


@pytest.mark.parametrize("signal", ["capacity", "rate", "cancel", "waiter-error"])
async def test_fetch_waits_for_first_relevant_signal_and_joins_all_waiters(
    signal: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock = ManualClock()
    first, second = _ControlledFetchProvider("a"), _ControlledFetchProvider("b")
    capacities = {"a": CapacityGate(1), "b": CapacityGate(1)}
    rates: dict[str, RateGate] = {}
    await _blocked_gate(rates, "b", clock, 0.25)
    scheduler = _scheduler([first, second], capacities, clock, rates)
    capacity = capacities["a"]
    fail_waiter = asyncio.Event()
    if signal == "waiter-error":

        async def failing_wait() -> None:
            await fail_waiter.wait()
            raise ValueError("capacity observation failed")

        monkeypatch.setattr(capacity, "wait_until_available", failing_wait)

    caplog.set_level(logging.DEBUG)
    baseline = asyncio.all_tasks()
    async with capacity.lease() as held, _fetching(scheduler) as task:
        await _until(lambda: bool(clock.sleepers))
        assert set(clock.sleepers.values()) == {0.25, 0.5}
        if signal == "capacity":
            await clock.advance_to(0.125)
            await held.release()
        elif signal == "rate":
            await clock.advance_to(0.25)
        elif signal == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            fail_waiter.set()
            with pytest.raises(ValueError, match="capacity observation failed"):
                await asyncio.wait_for(task, 1)
        if signal in {"capacity", "rate"}:
            assert (await asyncio.wait_for(task, 1)).kind == "accepted"
    assert len(first.calls) == int(signal == "capacity")
    assert len(second.calls) == int(signal == "rate")
    assert not clock.sleepers
    assert asyncio.all_tasks() == baseline
    assert capacity.in_use == capacities["b"].in_use == 0
    waits = [r for r in caplog.records if getattr(r, "gateway_event", "") == "scheduler_waiting"]
    assert len(waits) == 1


@pytest.mark.parametrize("waiting", ["capacity", "backoff"])
async def test_cancelled_optioned_fetch_releases_capacity_and_retries_fresh(waiting: str) -> None:
    clock = ManualClock()
    gate = CapacityGate(1)
    store = URLStore()
    url = normalize_url("https://example.test/article")
    sent: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        marker = json.loads(request.content)["objective"]
        sent.append(marker)
        if marker == "cancel":
            return httpx.Response(503)
        return httpx.Response(
            200, json={"results": [{"url": url, "full_content": "fresh"}], "errors": []}
        )

    invocation = LLMInvocation("judge", "model", {})
    stages = make_llm_stages(
        {"judge": _AlwaysAcceptJudge()},
        judge=invocation,
        safety=invocation,
        content_clean=invocation,
        focus_summary=invocation,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        executor = HttpExecutor(
            http,
            RetryPolicy(2, 1, 1, 5),
            provider_name="p",
            sleep=clock.sleep,
            monotonic=clock.monotonic,
        )
        adapter = ParallelExtract(
            name="p",
            api_url="https://api.example.test",
            secret=SecretValue("synthetic"),
            http_executor=executor,
        )
        provider = pooled_web(
            adapter,
            gate,
            adapter_key=("extract", "fetch"),
            policies={"fetch": adapter.fetch_policy},
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )
        view = fetch_view(provider)
        scheduler = FetchScheduler(view, stages, monotonic=clock.monotonic)
        fetch = FetchWorkflow(store=store, scheduler=scheduler, stages=stages, fetch_view=view)
        baseline = asyncio.all_tasks()
        async with asyncio.timeout(3):
            hold = gate.lease() if waiting == "capacity" else nullcontext()
            async with hold, asyncio.TaskGroup() as tasks:
                leader = tasks.create_task(
                    fetch.url_fetch(
                        URLFetchRequest(
                            str(url),
                            options={"p": FetchOverrides(extra_body={"objective": "cancel"})},
                        )
                    )
                )
                await _until(lambda: bool(clock.sleepers))
                assert gate.in_use == 1
                leader.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await leader
            assert not clock.sleepers and gate.in_use == 0 and asyncio.all_tasks() == baseline
            assert sent == (["cancel"] if waiting == "backoff" else [])
            record = store.get(url)
            assert record is not None and record.status is URLStatus.NEED_FETCH
            assert (
                await fetch.url_fetch(
                    URLFetchRequest(
                        str(url), options={"p": FetchOverrides(extra_body={"objective": "new"})}
                    )
                )
                == "fresh"
            )
            assert sent[-1] == "new" and gate.in_use == 0


class _BudgetProvider(_ControlledFetchProvider):
    def __init__(self, name: str, gate: RateGate) -> None:
        super().__init__(name)
        self.gate = gate
        self.budgets: list[SelectionBudget | None] = []

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        self.budgets.append(consume_initial_rate_budget(self.gate))
        return await super().fetch(url, effective_options=effective_options)


async def test_rate_and_capacity_waits_spend_one_first_attempt_budget(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = ManualClock()
    capacities = {"a": CapacityGate(1, logger=logging.getLogger())}
    rates: dict[str, RateGate] = {}
    gate = await _blocked_gate(rates, "a", clock, 0.1)
    provider = _BudgetProvider("a", gate)
    caplog.set_level(logging.DEBUG)
    scheduler = _scheduler([provider], capacities, clock, rates)
    async with capacities["a"].lease() as held, _fetching(scheduler) as task:
        await _until(lambda: bool(clock.sleepers))
        await clock.advance_to(0.1)
        await _until(
            lambda: any(getattr(r, "gateway_event", "") == "quota_waiting" for r in caplog.records)
        )
        await clock.advance_to(0.375)
        await held.release()
        assert (await asyncio.wait_for(task, 1)).kind == "accepted"
    assert provider.budgets == [SelectionBudget(0.125, 0.375)]


async def test_selected_provider_retains_peer_expiry_and_zero_remaining_at_exact_deadline() -> None:
    clock = ManualClock()
    capacities = {"expired": CapacityGate(1), "ready": CapacityGate(1)}
    rates: dict[str, RateGate] = {}
    expired = _ControlledFetchProvider("expired")
    await _blocked_gate(rates, expired.name, clock, 1)
    gate = await _blocked_gate(rates, "ready", clock, 0.5)
    ready = _BudgetProvider("ready", gate)
    scheduler = _scheduler([expired, ready], capacities, clock, rates)
    async with _fetching(scheduler) as task:
        await _until(lambda: bool(clock.sleepers))
        await clock.advance_to(0.5)
        outcome = await asyncio.wait_for(task, 1)
    assert not expired.calls
    assert ready.budgets == [SelectionBudget(0, 0.5)]
    assert outcome.kind == "accepted"
    assert [failure.reason for failure in outcome.failures] == ["rate_limit_wait_timeout"]


async def test_zero_budget_reblocked_during_waiter_cleanup_expires_without_another_timer(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    clock = ManualClock()
    capacities = {"limited": CapacityGate(1), "other": CapacityGate(1)}
    rates: dict[str, RateGate] = {}
    gate = await _blocked_gate(rates, "limited", clock, 0.5)
    limited = _ControlledFetchProvider("limited")
    failure = ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "other failed")

    class FailingProvider(_ControlledFetchProvider):
        async def fetch(
            self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
        ) -> URLFetchCandidate:
            raise failure

    scheduler = _scheduler([limited, FailingProvider("other")], capacities, clock, rates)
    capacity = capacities["other"]
    original_wait = capacity.wait_until_available
    async with capacity.lease() as held:

        async def wait_with_competition() -> None:
            try:
                await original_wait()
            finally:
                await gate.permit(timeout_seconds=0)
                await clock.advance_to(0.75)
                await held.release()

        monkeypatch.setattr(capacity, "wait_until_available", wait_with_competition)
        async with _fetching(scheduler) as task:
            await _until(lambda: bool(clock.sleepers))
            await clock.advance_to(0.5)
            outcome = await asyncio.wait_for(task, 1)
    assert outcome.kind == "execution_failure"
    assert failure in outcome.failures
    assert [f.reason for f in outcome.failures if f is not failure] == ["rate_limit_wait_timeout"]
    assert not limited.calls
    assert not clock.sleepers
    assert [
        vars(r)["gateway_fields"]["elapsed_ms"]
        for r in caplog.records
        if getattr(r, "gateway_event", "") == "rate_limit_wait_timeout"
    ] == [500]


async def test_timer_first_scheduled_at_deadline_rechecks_without_another_wait() -> None:
    clock = ManualClock()
    capacities = {"limited": CapacityGate(1)}
    rates: dict[str, RateGate] = {}
    await _blocked_gate(rates, "limited", clock, 1)
    provider = _ControlledFetchProvider("limited")
    async with _fetching(_scheduler([provider], capacities, clock, rates)) as task:
        # Let selection start the wait, then advance before the timer task gets its first turn.
        await asyncio.sleep(0)
        assert not clock.sleepers
        await clock.advance_to(0.5)
        outcome = await asyncio.wait_for(task, 1)
    assert outcome.kind == "execution_failure"
    assert [f.reason for f in outcome.failures] == ["rate_limit_wait_timeout"]
    assert not provider.calls and not clock.sleepers


@pytest.mark.parametrize("both_blocked", [False, True])
async def test_fetch_uses_first_logical_provider_with_ready_credential(both_blocked: bool) -> None:
    first, second, later = [_ControlledFetchProvider(name) for name in ("a1", "a2", "b")]
    one, two = CapacityGate(1), CapacityGate(1)
    pool = PooledWebProvider(
        CredentialPool(
            "web",
            "a",
            [
                CredentialMember(NativeAdapters({("fetch", "fetch"): first}), one),
                CredentialMember(NativeAdapters({("fetch", "fetch"): second}), two),
            ],
        ),
        key=InstanceKey("a", "fetch"),
        adapter_key=("fetch", "fetch"),
    )
    invocation = LLMInvocation("judge", "model", {})
    stages = make_llm_stages(
        {"judge": _AlwaysAcceptJudge()},
        judge=invocation,
        safety=invocation,
        content_clean=invocation,
        focus_summary=invocation,
    )
    scheduler = FetchScheduler(
        fetch_view(pool, pooled_web(later, adapter_key=("fetch", "fetch"))), stages
    )
    url = normalize_url("https://example.test")
    async with one.lease():
        held = await two.try_lease() if both_blocked else None
        try:
            assert (await scheduler.fetch_until_accepted(url, prepared={})).kind == "accepted"
        finally:
            if held is not None:
                await held.release()
    assert first.calls == []
    assert second.calls == ([] if both_blocked else [url])
    assert later.calls == ([url] if both_blocked else [])


async def test_capacity_only_selection_budget_expires_without_dispatch() -> None:
    clock = ManualClock()
    adapter = _ControlledFetchProvider("a")
    capacity = CapacityGate(1)
    async with capacity.lease(), _fetching(_scheduler([adapter], {"a": capacity}, clock)) as task:
        await _until(lambda: bool(clock.sleepers))
        await clock.advance_to(0.5)
        outcome = await asyncio.wait_for(task, 1)
    assert outcome.kind == "execution_failure"
    assert [failure.reason for failure in outcome.failures] == ["rate_limit_wait_timeout"]
    assert not adapter.calls and not clock.sleepers


async def test_late_pool_timeout_survives_cancellation_during_waiter_cleanup() -> None:
    clock = ManualClock()
    first, second, other = [_ControlledFetchProvider(name) for name in ("a1", "a2", "b")]
    cleanup_started, finish_cleanup = asyncio.Event(), asyncio.Event()
    observers: list[asyncio.Task[None]] = []

    class SlowCleanupGate(CapacityGate):
        async def wait_until_available(self) -> None:
            try:
                await super().wait_until_available()
            finally:
                cleanup_started.set()
                await finish_cleanup.wait()

    class ObservedPool(PooledWebProvider):
        async def wait_fetch_available(self, budget: SelectionBudget) -> None:
            observer = asyncio.current_task()
            assert observer is not None
            observers.append(observer)
            await super().wait_fetch_available(budget)

    rates: dict[str, RateGate] = {}
    await _blocked_gate(rates, "a2", clock, 0.625)
    await _blocked_gate(rates, "b", clock, 2)
    capacity = SlowCleanupGate(1)
    pool = ObservedPool(
        CredentialPool(
            "web",
            "a",
            [
                CredentialMember(NativeAdapters({("fetch", "fetch"): first}), capacity),
                CredentialMember(NativeAdapters({("fetch", "fetch"): second}), rate=rates["a2"]),
            ],
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        ),
        key=InstanceKey("a", "fetch"),
        adapter_key=("fetch", "fetch"),
    )
    later = pooled_web(
        other,
        rate=rates["b"],
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        adapter_key=("fetch", "fetch"),
    )
    invocation = LLMInvocation("judge", "model", {})
    stages = make_llm_stages(
        {"judge": _AlwaysAcceptJudge()},
        judge=invocation,
        safety=invocation,
        content_clean=invocation,
        focus_summary=invocation,
    )
    scheduler = FetchScheduler(
        fetch_view(pool, later), stages, request_timeout_seconds=0.5, monotonic=clock.monotonic
    )
    async with capacity.lease(), _fetching(scheduler) as task:
        try:
            await _until(lambda: len(clock.sleepers) == 2)
            await clock.advance_to(0.75)
            await asyncio.wait_for(cleanup_started.wait(), 1)
            await _until(lambda: bool(observers[0].cancelling()))
        finally:
            finish_cleanup.set()
        outcome = await asyncio.wait_for(task, 1)
    assert not first.calls and not second.calls and not other.calls
    assert outcome.kind == "execution_failure"
    assert [failure.reason for failure in outcome.failures] == ["rate_limit_wait_timeout"] * 2
