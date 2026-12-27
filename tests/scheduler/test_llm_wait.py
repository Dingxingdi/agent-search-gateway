from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Literal
from unittest.mock import create_autospec

import httpx
import pytest

from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.contracts.execution import (
    FetchLLMStage,
    LLMAdapters,
    LLMInvocation,
    PreparedLLMClient,
    StageScheduler,
)
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.credentials.pool import (
    CredentialMember,
    CredentialPool,
    CredentialReservation,
)
from agent_search_gateway.credentials.rate_limit import (
    RateGate,
    ResolvedRatePolicy,
    SelectionBudget,
    consume_initial_rate_budget,
)
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ErrorCode, ExecutionFailure
from agent_search_gateway.fetch.processing import (
    ProcessingCandidate,
    ProcessingPool,
    ProcessingScheduler,
)
from agent_search_gateway.input_limits import PreparedInput
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.llm.pooled import PooledLLMClient
from tests.scheduler.test_llm import stage_result
from tests.support.controlled import ManualClock
from tests.support.llm_stages import same_model_scheduler


class Candidate:
    def __init__(self, name: str, clock: ManualClock, *, interval: float = 1) -> None:
        self.invocation = LLMInvocation(name, "model")
        self.capacity = CapacityGate(1)
        self.rate = RateGate(
            ResolvedRatePolicy(min_interval_seconds=interval),
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )
        self.adapter = create_autospec(PreparedLLMClient, instance=True)
        self.adapter.complete_text_prepared.return_value = name
        self.adapter.prepare_request.return_value = PreparedInput(b"{}", 2, False)
        pair = ("openai", "responses")
        adapters = {pair: self.adapter}
        credentials = CredentialPool[LLMAdapters](
            "llm",
            name,
            [CredentialMember(adapters, self.capacity, self.rate)],
            error_code=ErrorCode.LLM_STAGE_FAILED,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )
        self.client = PooledLLMClient(credentials, pair, adapters)


def scheduler(
    clock: ManualClock,
    *,
    stage: tuple[Candidate, ...] = (),
    public: tuple[Candidate, ...],
    timeout: float = 2,
    strategy: Literal["round_robin", "fill_first"] = "round_robin",
    phase: FetchLLMStage = "judge",
) -> ProcessingScheduler[InstanceKey]:
    def bind(candidates: tuple[Candidate, ...]) -> ProcessingPool[InstanceKey]:
        return ProcessingPool(
            tuple(
                ProcessingCandidate(
                    InstanceKey(c.client.name, "processor"),
                    c.invocation,
                    c.client,
                    index,
                )
                for index, c in enumerate(candidates)
            ),
            strategy,
        )

    return ProcessingScheduler(
        stage_pools={phase: bind(stage)},
        public_pool=bind(public),
        request_timeout_seconds=timeout,
        monotonic=clock.monotonic,
    )


@asynccontextmanager
async def running(router: StageScheduler) -> AsyncIterator[asyncio.Task[str]]:
    task = asyncio.create_task(stage_result(router, "judge"))
    try:
        async with asyncio.timeout(2):
            yield task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def until(task: asyncio.Task[str], predicate: Callable[[], bool]) -> None:
    while not predicate():
        if task.done():
            pytest.fail(f"stage ended before expected wait: {task.result()}")
        await asyncio.sleep(0)


async def test_all_blocked_candidates_wait_then_rescan_stage_priority(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway.fetch.processing")
    clock = ManualClock()
    stage, public = Candidate("S", clock), Candidate("G", clock)
    router = scheduler(clock, stage=(stage,), public=(public,))
    baseline = asyncio.all_tasks()
    async with stage.capacity.lease() as held_stage, public.capacity.lease() as held_public:
        observe = public.client.wait_available

        async def wake_public_first(budget: SelectionBudget) -> None:
            await observe(budget)
            assert public.capacity.in_use == 0
            assert stage.capacity.in_use == 1
            await held_stage.release()

        monkeypatch.setattr(public.client, "wait_available", wake_public_first)
        async with running(router) as task:
            await until(task, lambda: len(clock.sleepers) == 2)
            assert stage.adapter.complete_text_prepared.await_count == 0
            assert public.adapter.complete_text_prepared.await_count == 0
            await held_public.release()
            assert await task == "s"

    assert stage.adapter.complete_text_prepared.await_count == 1
    assert public.adapter.complete_text_prepared.await_count == 0
    assert stage.rate.next_available_in_seconds() == public.rate.next_available_in_seconds() == 0
    assert stage.capacity.in_use == public.capacity.in_use == 0
    assert not clock.sleepers
    assert asyncio.all_tasks() == baseline
    records = [
        record
        for record in caplog.records
        if record.name == "agent_search_gateway.fetch.processing"
    ]
    assert [getattr(record, "gateway_event", None) for record in records] == [
        "llm_stage_waiting",
        "llm_stage_started",
        "llm_stage_completed",
    ]
    waiting = getattr(records[0], "gateway_fields", {})
    assert waiting["stage"] == "judge" and waiting["remaining_count"] == 2
    assert not {"provider", "model", "credential_index", "pool_tier"} & waiting.keys()


async def test_timed_out_stage_identity_stays_shadowed_while_ready_public_continues(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway.fetch.processing")
    clock = ManualClock()
    stage, public = Candidate("S", clock), Candidate("G", clock, interval=2)
    router = scheduler(clock, stage=(stage,), public=(stage, public))
    await public.rate.permit(timeout_seconds=0)
    observed: list[str] = []
    async with stage.capacity.lease() as held:
        stage_wait = stage.client.wait_available
        public_wait = public.client.wait_available
        stage_expired = asyncio.Event()

        async def expire_stage(budget: SelectionBudget) -> None:
            observed.append("S")
            try:
                await stage_wait(budget)
            except ExecutionFailure:
                await held.release()
                stage_expired.set()
                raise

        async def ready_public(budget: SelectionBudget) -> None:
            observed.append("G")
            await public_wait(budget)
            await stage_expired.wait()

        monkeypatch.setattr(stage.client, "wait_available", expire_stage)
        monkeypatch.setattr(public.client, "wait_available", ready_public)
        async with running(router) as task:
            await until(task, lambda: len(clock.sleepers) == 2)
            await clock.advance_to(2)
            assert await task == "g"
    assert observed == ["S", "G"]
    assert stage.adapter.complete_text_prepared.await_count == 0
    assert public.adapter.complete_text_prepared.await_count == 1
    assert not clock.sleepers
    records = [
        record
        for record in caplog.records
        if record.name == "agent_search_gateway.fetch.processing"
    ]
    assert [getattr(record, "gateway_event", None) for record in records] == [
        "llm_stage_waiting",
        "llm_candidate_wait_timed_out",
        "llm_stage_started",
        "llm_stage_completed",
    ]
    expired = getattr(records[1], "gateway_fields", {})
    assert expired["stage"] == "judge"
    assert expired["provider"] == "S" and expired["model"] == "model"
    assert expired["pool_tier"] == "stage"
    assert expired["reason"] == "rate_limit_wait_timeout"
    assert "credential_index" not in expired


@pytest.mark.parametrize("cleanup_at", [1.5, 2, 3])
async def test_observer_join_time_consumes_selection_and_first_permit_budget(
    cleanup_at: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock()
    stage, public = Candidate("S", clock), Candidate("G", clock)
    router = scheduler(clock, stage=(stage,), public=(public,))
    cleaning, finish = asyncio.Event(), asyncio.Event()
    wait_gate = stage.capacity.wait_until_available
    first_send_budgets: list[tuple[float, float]] = []

    async def hold_cleanup() -> None:
        try:
            await wait_gate()
        finally:
            cleaning.set()
            await finish.wait()

    def first_permit(*args: object) -> str:
        budget = consume_initial_rate_budget(stage.rate)
        assert budget is not None
        first_send_budgets.append((budget.remaining_seconds, budget.waited_seconds))
        return "accepted"

    monkeypatch.setattr(stage.capacity, "wait_until_available", hold_cleanup)
    stage.adapter.complete_text_prepared.side_effect = first_permit
    baseline = asyncio.all_tasks()
    async with (
        stage.capacity.lease() as held_stage,
        public.capacity.lease() as held_public,
        running(router) as task,
    ):
        try:
            await until(task, lambda: len(clock.sleepers) == 2)
            await clock.advance_to(1)
            await held_public.release()
            await cleaning.wait()
            await clock.advance_to(cleanup_at)
            await held_stage.release()
        finally:
            finish.set()
        if cleanup_at > 2:
            with pytest.raises(ExecutionFailure) as caught:
                await task
            assert caught.value.reason == "rate_limit_wait_timeout"
            stage.adapter.complete_text_prepared.assert_not_awaited()
            assert first_send_budgets == []
        else:
            assert await task == "accepted"
            assert first_send_budgets == [(2 - cleanup_at, cleanup_at)]
    public.adapter.complete_text_prepared.assert_not_awaited()
    assert stage.capacity.in_use == public.capacity.in_use == 0
    assert not clock.sleepers and asyncio.all_tasks() == baseline


@pytest.mark.parametrize("wake_at", [2, 4])
async def test_pure_wait_timeout_is_llm_failure_without_dispatch(wake_at: float) -> None:
    clock = ManualClock()
    stage, public = Candidate("S", clock, interval=3), Candidate("G", clock)
    router = scheduler(clock, stage=(stage,), public=(public,))
    await stage.rate.permit(timeout_seconds=0)
    async with public.capacity.lease(), running(router) as task:
        await until(task, lambda: len(clock.sleepers) == 2)
        await clock.advance_to(wake_at)
        with pytest.raises(ExecutionFailure) as caught:
            await task
    assert (caught.value.code, caught.value.reason) == (
        ErrorCode.LLM_STAGE_FAILED,
        "rate_limit_wait_timeout",
    )
    assert stage.adapter.complete_text_prepared.await_count == 0
    assert public.adapter.complete_text_prepared.await_count == 0
    assert not clock.sleepers


@pytest.mark.parametrize(("observer_start", "ready"), [(2, True), (3, False)])
async def test_registration_delay_charged_before_first_observer_turn(
    observer_start: float, ready: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock()
    candidate = Candidate("A", clock, interval=2)
    router = scheduler(clock, public=(candidate,))
    await candidate.rate.permit(timeout_seconds=0)
    reserve = candidate.client.try_reserve

    async def probe_then_schedule_delay() -> CredentialReservation[LLMAdapters] | None:
        first = await reserve()
        if first is None:
            asyncio.get_running_loop().call_soon(setattr, clock, "now", observer_start)
        return first

    monkeypatch.setattr(candidate.client, "try_reserve", probe_then_schedule_delay)
    if ready:

        def read_budget(*args: object) -> str:
            assert consume_initial_rate_budget(candidate.rate) == SelectionBudget(0, 2)
            return "accepted"

        candidate.adapter.complete_text_prepared.side_effect = read_budget
        async with running(router) as task:
            assert await task == "accepted"
    else:
        async with running(router) as task:
            with pytest.raises(ExecutionFailure) as caught:
                await task
        assert caught.value.reason == "rate_limit_wait_timeout"
        assert candidate.adapter.complete_text_prepared.await_count == 0
    assert not clock.sleepers


async def test_losing_observer_past_deadline_stays_expired_during_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock()
    stage, public = Candidate("S", clock), Candidate("G", clock, interval=5)
    router = scheduler(clock, stage=(stage,), public=(public,))
    await public.rate.permit(timeout_seconds=0)
    observed: list[asyncio.Task[None]] = []
    wait = stage.client.wait_available
    wait_gate = stage.capacity.wait_until_available
    cleanup, finish = asyncio.Event(), asyncio.Event()

    async def observe(budget: SelectionBudget) -> None:
        observer = asyncio.current_task()
        assert observer is not None
        observed.append(observer)
        await wait(budget)

    async def slow_cleanup() -> None:
        try:
            await wait_gate()
        finally:
            cleanup.set()
            await finish.wait()

    monkeypatch.setattr(stage.client, "wait_available", observe)
    monkeypatch.setattr(stage.capacity, "wait_until_available", slow_cleanup)
    async with stage.capacity.lease() as held, running(router) as task:
        try:
            await until(task, lambda: len(clock.sleepers) == 2)
            await clock.advance_to(3)
            await cleanup.wait()
            await until(task, lambda: observed[0].cancelling() > 0)
            await held.release()
        finally:
            finish.set()
        with pytest.raises(ExecutionFailure) as caught:
            await task
    assert caught.value.reason == "rate_limit_wait_timeout"
    assert stage.adapter.complete_text_prepared.await_count == 0
    assert public.adapter.complete_text_prepared.await_count == 0
    assert observed[0].done() and not clock.sleepers


@pytest.mark.parametrize(
    "failure",
    [
        asyncio.CancelledError(),
        ValueError("broken observation"),
        ExecutionFailure(ErrorCode.LLM_STAGE_FAILED, "unexpected observation"),
    ],
)
async def test_observer_failure_propagates_after_peers_are_joined(
    failure: BaseException, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock()
    a, b = Candidate("A", clock), Candidate("B", clock)
    router = scheduler(clock, stage=(a,), public=(b,))
    wait = a.client.wait_available

    async def fail(budget: SelectionBudget) -> None:
        await wait(budget)
        raise failure

    monkeypatch.setattr(a.client, "wait_available", fail)
    baseline = asyncio.all_tasks()
    async with a.capacity.lease() as held, b.capacity.lease(), running(router) as task:
        await until(task, lambda: len(clock.sleepers) == 2)
        await held.release()
        with pytest.raises(type(failure)):
            await task
    assert asyncio.all_tasks() == baseline
    assert not clock.sleepers
    assert all(c.adapter.complete_text_prepared.await_count == 0 for c in (a, b))


async def test_observer_already_cancelling_is_joined_and_its_cancellation_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock()
    a, b, c = (Candidate(name, clock) for name in ("A", "B", "C"))
    router = scheduler(clock, stage=(a,), public=(b, c))
    cleaning, finish, peer_joined = asyncio.Event(), asyncio.Event(), asyncio.Event()
    observers: list[asyncio.Task[None]] = []
    observe_a, observe_c = a.client.wait_available, c.client.wait_available

    async def external(budget: SelectionBudget) -> None:
        observer = asyncio.current_task()
        assert observer is not None
        observers.append(observer)
        try:
            await observe_a(budget)
        finally:
            cleaning.set()
            await finish.wait()

    async def peer(budget: SelectionBudget) -> None:
        try:
            await observe_c(budget)
        finally:
            peer_joined.set()

    monkeypatch.setattr(a.client, "wait_available", external)
    monkeypatch.setattr(c.client, "wait_available", peer)
    baseline = asyncio.all_tasks()
    async with (
        a.capacity.lease(),
        b.capacity.lease() as held,
        c.capacity.lease(),
        running(router) as task,
    ):
        await until(task, lambda: len(clock.sleepers) == 3)
        observers[0].cancel()
        try:
            await cleaning.wait()
            await held.release()
            await peer_joined.wait()
            assert not task.done()
            assert observers[0].cancelling() == 1
        finally:
            finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not clock.sleepers
    assert asyncio.all_tasks() == baseline
    assert all(candidate.adapter.complete_text_prepared.await_count == 0 for candidate in (a, b, c))


async def test_parent_stage_cancellation_joins_every_observer() -> None:
    clock = ManualClock()
    a, b = Candidate("A", clock), Candidate("B", clock)
    router = scheduler(clock, stage=(a,), public=(b,))
    baseline = asyncio.all_tasks()
    async with a.capacity.lease(), b.capacity.lease(), running(router) as task:
        await until(task, lambda: len(clock.sleepers) == 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not clock.sleepers
    assert asyncio.all_tasks() == baseline
    assert all(c.adapter.complete_text_prepared.await_count == 0 for c in (a, b))


@pytest.mark.parametrize("steal_at_deadline", [False, True])
async def test_reblocked_parallel_observers_keep_independent_budgets(
    steal_at_deadline: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock()
    a, b = Candidate("A", clock, interval=0.5), Candidate("B", clock)
    router = scheduler(clock, stage=(a,), public=(b,), timeout=1.5)
    await a.rate.permit(timeout_seconds=0)
    a_budgets: list[SelectionBudget] = []
    b_budgets: list[SelectionBudget] = []
    observe_a, observe_b = a.client.wait_available, b.client.wait_available

    async def race(budget: SelectionBudget) -> None:
        a_budgets.append(budget)
        await observe_a(budget)
        if clock.now < 1.5 or steal_at_deadline:
            await a.rate.permit(timeout_seconds=0)

    async def observe_peer(budget: SelectionBudget) -> None:
        b_budgets.append(budget)
        await observe_b(budget)

    monkeypatch.setattr(a.client, "wait_available", race)
    monkeypatch.setattr(b.client, "wait_available", observe_peer)
    async with b.capacity.lease(), running(router) as task:
        await until(task, lambda: sorted(clock.sleepers.values()) == [0.5, 1.5])
        alarms = tuple(clock.sleepers)
        await clock.advance_to(0.25, wake_early=True)
        await until(
            task, lambda: len(clock.sleepers) == 2 and clock.sleepers.keys().isdisjoint(alarms)
        )
        for index, now in enumerate((0.5, 1.0), start=2):
            await clock.advance_to(now)
            await until(
                task, lambda: len(clock.sleepers) == 2 and all(not f.done() for f in clock.sleepers)
            )
            assert len(a_budgets) == index
            assert sorted(clock.sleepers.values()) == [now + 0.5, 1.5]
        await clock.advance_to(1.5)
        if steal_at_deadline:
            with pytest.raises(ExecutionFailure) as caught:
                await task
            assert caught.value.reason == "rate_limit_wait_timeout"
        else:
            assert await task == "a"
    for observations in (a_budgets, b_budgets):
        assert len(observations) >= 3
        assert all(budget is observations[0] for budget in observations)
        assert observations[0] == SelectionBudget(0, 1.5)
    assert a_budgets[0] is not b_budgets[0]
    assert a.adapter.complete_text_prepared.await_count == int(not steal_at_deadline)
    assert b.adapter.complete_text_prepared.await_count == 0
    assert not clock.sleepers


@pytest.mark.parametrize("public_ready", [False, True])
async def test_network_time_and_unattempted_wait_preserve_b_budget_and_last_failure(
    public_ready: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock()
    a, b = Candidate("A", clock), Candidate("B", clock)
    router = scheduler(clock, stage=(a,), public=(a, b))
    failure = ExecutionFailure(ErrorCode.LLM_STAGE_FAILED, "terminal response", reason="upstream")
    cause = ValueError("invalid upstream output")

    async def slow_upstream(*args: object) -> str:
        await clock.advance_to(20)
        raise failure from cause

    async def attempted_observer(budget: SelectionBudget) -> None:
        pytest.fail("observer registered for a previously attempted invocation")

    def read_budget(*args: object) -> str:
        assert consume_initial_rate_budget(b.rate) == SelectionBudget(0.5, 1.5)
        return "accepted"

    a.adapter.complete_text_prepared.side_effect = slow_upstream
    b.adapter.complete_text_prepared.side_effect = read_budget
    monkeypatch.setattr(a.client, "wait_available", attempted_observer)
    async with b.capacity.lease() as held, running(router) as task:
        await until(task, lambda: bool(clock.sleepers))
        assert list(clock.sleepers.values()) == [22]
        if public_ready:
            await clock.advance_to(21.5)
            await held.release()
            assert await task == "accepted"
        else:
            await clock.advance_to(22)
            with pytest.raises(ExecutionFailure) as caught:
                await task
            assert caught.value is failure and caught.value.__cause__ is cause
    assert a.adapter.complete_text_prepared.await_count == 1
    assert b.adapter.complete_text_prepared.await_count == int(public_ready)
    assert not clock.sleepers


@pytest.mark.parametrize(
    ("interval", "succeeds", "prior_failure"),
    [(0.5, True, False), (1.5, False, False), (1.5, False, True)],
)
async def test_first_http_permit_race_uses_remaining_budget_in_reserved_task(
    interval: float, succeeds: bool, prior_failure: bool, caplog: pytest.LogCaptureFixture
) -> None:
    clock = ManualClock()
    candidate = Candidate("A", clock, interval=interval)
    earlier = Candidate("earlier", clock)
    earlier.invocation = LLMInvocation(
        "earlier", "judge-model", {"vendor": "private-option"}, options_supplied=True
    )
    earlier.adapter.complete_text_prepared.side_effect = ExecutionFailure(
        ErrorCode.PROTOCOL_ERROR, "private response"
    )
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway.fetch.processing")
    router = scheduler(clock, stage=(earlier,) if prior_failure else (), public=(candidate,))
    sends: list[float] = []
    selected, competitor_sent = asyncio.Event(), asyncio.Event()

    def respond(request: httpx.Request) -> httpx.Response:
        sends.append(clock.now)
        return httpx.Response(200, text="accepted")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        executor = HttpExecutor(
            http,
            RetryPolicy(2, 0, 0, 2),
            provider_name="A",
            rate_gate=candidate.rate,
            rate_limit_error_code=ErrorCode.LLM_STAGE_FAILED,
            monotonic=clock.monotonic,
        )

        async def request(*args: object) -> str:
            assert asyncio.current_task() is task
            selected.set()
            await competitor_sent.wait()
            return await executor.request_text("POST", "https://llm.test/", stage="judge")

        candidate.adapter.complete_text_prepared.side_effect = request
        async with candidate.capacity.lease() as held, running(router) as task:
            await until(task, lambda: bool(clock.sleepers))
            await clock.advance_to(1.5)
            await held.release()
            await selected.wait()
            assert candidate.capacity.in_use == 1
            await candidate.rate.permit(timeout_seconds=0)
            competitor_sent.set()
            await until(task, lambda: bool(clock.sleepers))
            assert list(clock.sleepers.values()) == [2]
            assert not sends
            await clock.advance_to(2)
            if succeeds:
                assert await task == "accepted"
            else:
                with pytest.raises(ExecutionFailure) as caught:
                    await task
                if prior_failure:
                    assert caught.value.code is ErrorCode.PROTOCOL_ERROR
                    assert str(caught.value) == "Invalid judge reply"
                    assert caught.value.__context__ is None
                    [fields] = [
                        getattr(record, "gateway_fields", {})
                        for record in caplog.records
                        if getattr(record, "gateway_event", None) == "llm_stage_failed"
                    ]
                    assert fields["provider"] == "earlier" and fields["model"] == "judge-model"
                    assert fields["instance"] == "processor"
                    assert (
                        "private-option" not in caplog.text
                        and "private response" not in caplog.text
                    )
                    assert fields["pool_tier"] == "stage"
                else:
                    assert caught.value.reason == "rate_limit_wait_timeout"
    assert sends == ([2] if succeeds else [])
    # A timed-out first send leaves the competitor's original permit timestamp intact.
    last_send = 2 if succeeds else 1.5
    assert candidate.rate.next_available_in_seconds() == last_send + interval - clock.now
    assert candidate.capacity.in_use == 0 and not clock.sleepers


async def test_registration_order_determines_simultaneous_unexpected_observer_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock()
    names = ("S1", "S2", "G1", "G2")
    candidates = {name: Candidate(name, clock) for name in names}
    router = scheduler(
        clock,
        stage=(candidates["S1"], candidates["S2"]),
        public=(candidates["G1"], candidates["S2"], candidates["G2"]),
    )
    assert await stage_result(router, "judge") == "s1"
    assert await stage_result(router, "safety") == "g1"
    registered: list[str] = []
    completed: list[str] = []
    signals = {name: asyncio.Event() for name in names}
    errors = {name: ValueError(name) for name in names}

    def observer(name: str) -> Callable[[SelectionBudget], Awaitable[None]]:
        async def fail(budget: SelectionBudget) -> None:
            registered.append(name)
            await signals[name].wait()
            completed.append(name)
            raise errors[name]

        return fail

    for name, candidate in candidates.items():
        await candidate.rate.permit(timeout_seconds=0)
        monkeypatch.setattr(candidate.client, "wait_available", observer(name))

    async with running(router) as task:
        await until(task, lambda: len(registered) == len(names))
        assert registered == list(names)
        for name in reversed(names):
            signals[name].set()
        with pytest.raises(ValueError) as caught:
            await task
    assert completed == list(reversed(names))
    assert caught.value is errors["S1"]


@pytest.mark.parametrize("phase", ["judge", "safety", "content_clean", "focus_summary"])
@pytest.mark.parametrize("strategy", ["round_robin", "fill_first"])
async def test_ready_backup_yields_to_stage_after_cooldown(
    phase: FetchLLMStage, strategy: Literal["round_robin", "fill_first"]
) -> None:
    clock = ManualClock()
    a, b = Candidate("A", clock), Candidate("B", clock)
    router = scheduler(clock, stage=(a,), public=(a, b), strategy=strategy, phase=phase)
    await a.rate.permit(timeout_seconds=0)
    assert await stage_result(router, phase) == "b"
    assert clock.monotonic() == 0
    await clock.advance_to(1)
    assert await stage_result(router, phase) == "a"
    assert not clock.sleepers


async def test_shared_quota_blocks_both_instances_with_separate_wait_budgets(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock = ManualClock()
    shared = Candidate("local", clock, interval=5)
    router = same_model_scheduler(shared.client, "judge", "round_robin", monotonic=clock.monotonic)
    await shared.rate.permit(timeout_seconds=0)
    budgets: list[SelectionBudget] = []
    wait = shared.client.wait_available

    async def observe(budget: SelectionBudget) -> None:
        budgets.append(budget)
        await wait(budget)

    monkeypatch.setattr(shared.client, "wait_available", observe)
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway.fetch.processing")
    async with running(router) as task:
        await until(task, lambda: len(clock.sleepers) == 2)
        await clock.advance_to(1)
        with pytest.raises(ExecutionFailure) as caught:
            await task
    assert caught.value.reason == "rate_limit_wait_timeout"
    assert len(budgets) == 2 and budgets[0] is not budgets[1]
    assert all(budget.remaining_seconds == 0 for budget in budgets)
    assert not clock.sleepers
    shared.adapter.complete_text_prepared.assert_not_awaited()
    timed_out = [
        getattr(record, "gateway_fields", {})
        for record in caplog.records
        if getattr(record, "gateway_event", "") == "llm_candidate_wait_timed_out"
    ]
    assert [(entry["pool_tier"], entry["model"]) for entry in timed_out] == [
        ("stage", "same"),
        ("public", "same"),
    ]
