from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from agent_search_gateway.concurrency import CapacityGate, CapacityLease
from agent_search_gateway.contracts.execution import ChatMessage, LLMAdapters, LLMInvocation
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.credentials.pool import (
    CredentialMember,
    CredentialReservation,
)
from agent_search_gateway.credentials.rate_limit import (
    RateGate,
    ResolvedRatePolicy,
    SelectionBudget,
)
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ErrorCode, ExecutionFailure
from agent_search_gateway.fetch.processing import ProcessingScheduler
from agent_search_gateway.input_limits import PreparedInput
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.llm.openai_chat import OpenAIChatCompletionsClient
from agent_search_gateway.providers.llm.pooled import PooledLLMClient
from agent_search_gateway.url_normalization import normalize_url
from tests.scheduler.test_llm import client, execute_text, pool, stage_result
from tests.scheduler.test_llm_wait import Candidate, running, scheduler, until
from tests.support.controlled import ControlledProvider, ManualClock
from tests.support.http import llm_text_response
from tests.support.llm_stages import single_pair_client
from tests.support.logging import structured_test_logger
from tests.support.mixed_llm import mixed_runtime, mixed_toml
from tests.support.unified_quotas import QuotaClock


@pytest.mark.parametrize(
    ("boundary", "delay"), [("quota", 4), ("fallback", 7), ("stream", 3), ("release", 3)]
)
async def test_cancelled_pair_releases_lease_and_keeps_sibling_alive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    boundary: str,
    delay: int,
) -> None:
    clock = QuotaClock(monkeypatch)
    blocked = ControlledProvider()
    toml = mixed_toml(fetch="messages").replace(
        "max_concurrency = 1", "max_concurrency = 1\nmin_interval_seconds = 3"
    )

    class OpenStream(httpx.AsyncByteStream):
        close_calls = 0

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield await blocked.run(b"chunk")

        async def aclose(self) -> None:
            self.close_calls += 1

    stream = OpenStream()

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/responses":
            if boundary == "fallback":
                return httpx.Response(429, headers={"Retry-After": "7"})
            return httpx.Response(200, stream=stream)
        return llm_text_response(request, "## Content\nalive")

    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    baseline = asyncio.all_tasks()
    async with mixed_runtime(tmp_path, toml, respond) as (runtime, calls), asyncio.timeout(3):
        directory = runtime.bindings.directory
        processor = directory[InstanceKey("mixed", "processor")].target
        reader = directory[InstanceKey("mixed", "reader")].fetch_provider()
        assert isinstance(processor, PooledLLMClient)
        first, second = processor._pool._members
        assert first.rate and second.rate and first.capacity and second.capacity

        ready = 2 if boundary == "quota" else 0
        if boundary == "quota":
            first.rate.defer_until(4)
            second.rate.defer_until(2)

        cleanup = ControlledProvider()
        release = first.capacity._release

        async def hold_release() -> None:
            await cleanup.run(None)
            await release()

        with monkeypatch.context() as patch:
            if boundary == "release":
                patch.setattr(first.capacity, "_release", hold_release)
            if boundary == "fallback":
                patch.setattr(second.capacity, "try_lease", lambda: blocked.run(None))
            async with asyncio.TaskGroup() as group:
                task = group.create_task(runtime.fetch_orchestrator._stages.judge("page"))
                if boundary == "quota":
                    await clock.wait_until_sleeping(ready)
                else:
                    await blocked.entered.wait()
                task.cancel()
                if boundary == "release":
                    try:
                        await cleanup.entered.wait()
                        task.cancel()
                        await asyncio.sleep(0)
                        assert first.capacity.in_use == 1 and not task.done()
                    finally:
                        cleanup.release.set()
                with pytest.raises(asyncio.CancelledError):
                    await task

        assert stream.close_calls == (1 if boundary in {"stream", "release"} else 0)
        assert blocked.active == cleanup.active == 0
        assert cleanup.calls == int(boundary == "release")
        assert asyncio.all_tasks() == baseline and not clock.sleepers
        assert first.capacity.in_use == second.capacity.in_use == 0
        assert first.rate.next_available_in_seconds() == delay
        assert second.rate.next_available_in_seconds() == ready
        attempts = [
            record
            for record in caplog.records
            if getattr(record, "gateway_event", None) == "http_attempt_started"
        ]
        assert len(calls) == len(attempts) == (0 if boundary == "quota" else 1)
        if calls:
            assert (calls[0].member, calls[0].path) == ("A", "/v1/responses")

        # Exercise both physical clients through the sibling, including the interrupted one.
        for when in (ready, delay):
            await clock.advance_to(when)
            page = await reader.fetch(normalize_url("https://example.test/page"))
            assert page.raw_content == "alive"
        assert len(calls) == len(attempts) + 2
        assert [(call.member, call.path) for call in calls[-2:]] == [
            ("B", "/v1/messages"),
            ("A", "/v1/messages"),
        ]
        assert first.capacity.in_use == second.capacity.in_use == 0
    assert asyncio.all_tasks() == baseline


def primary_and_backup(
    clock: ManualClock,
) -> tuple[Candidate, Candidate, ProcessingScheduler[InstanceKey]]:
    a, b = Candidate("A", clock), Candidate("B", clock)
    return a, b, scheduler(clock, stage=(a,), public=(a, b))


def cancel_stage() -> None:
    task = asyncio.current_task()
    assert task is not None
    task.cancel()


async def test_pending_cancellation_after_validation_prevents_success_return() -> None:
    clock = ManualClock()
    a, b, router = primary_and_backup(clock)
    committed: list[str] = []

    def validate(raw: str) -> str:
        cancel_stage()
        return raw

    async def caller() -> None:
        result = await router.run_stage("judge", [], execute_text, validate, input_chars=0)
        committed.append(result)

    with pytest.raises(asyncio.CancelledError):
        await asyncio.create_task(caller())
    assert committed == []
    assert b.adapter.complete_text_prepared.await_count == 0
    assert a.capacity.in_use == 0
    assert await stage_result(router, "judge") == "a"


async def test_cancelled_reservation_handoff_releases_before_preflight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock()
    a, b, router = primary_and_backup(clock)
    reserve = a.client.try_reserve
    prepare = Mock(wraps=a.client.prepare_request)

    async def return_with_pending_cancel() -> CredentialReservation[LLMAdapters] | None:
        first = await reserve()
        assert first is not None and a.capacity.in_use == 1
        cancel_stage()
        return first

    with monkeypatch.context() as patch:
        patch.setattr(a.client, "try_reserve", return_with_pending_cancel)
        patch.setattr(a.client, "prepare_request", prepare)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.create_task(stage_result(router, "judge"))

    prepare.assert_not_called()
    a.adapter.complete_text_prepared.assert_not_awaited()
    b.adapter.complete_text_prepared.assert_not_awaited()
    assert a.capacity.in_use == 0
    assert await stage_result(router, "judge") == "a"


async def test_cancelled_preflight_releases_before_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock()
    a, b, router = primary_and_backup(clock)
    prepare = a.client.prepare_request
    execute = AsyncMock(wraps=execute_text)

    def cancel_after_preparing(
        invocation: LLMInvocation, messages: Sequence[ChatMessage]
    ) -> PreparedInput:
        prepared = prepare(invocation, messages)
        cancel_stage()
        return prepared

    with monkeypatch.context() as patch:
        patch.setattr(a.client, "prepare_request", cancel_after_preparing)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.create_task(router.run_stage("judge", [], execute, str, input_chars=0))

    execute.assert_not_awaited()
    assert a.capacity.in_use == 0
    a.adapter.complete_text_prepared.assert_not_awaited()
    b.adapter.complete_text_prepared.assert_not_awaited()
    assert await stage_result(router, "judge") == "a"


@pytest.mark.parametrize("boundary", ["execute", "validate"])
async def test_cancelled_candidate_failure_prevents_next_selection(
    boundary: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[LLMInvocation] = []
    a, b = client("A", calls), client("B", calls)
    logger, stream = structured_test_logger("tests.llm.pending-failure-cancel")
    clients = {"A": a, "B": b}
    router = ProcessingScheduler(
        stage_pools={"judge": pool(clients, "A")},
        public_pool=pool(clients, "B"),
        request_timeout_seconds=1,
        logger=logger,
    )
    failure = ExecutionFailure(ErrorCode.LLM_STAGE_FAILED, "candidate failed")
    probe_b = AsyncMock(wraps=b.try_reserve)
    monkeypatch.setattr(b, "try_reserve", probe_b)

    def fail(raw: str) -> str:
        cancel_stage()
        raise failure

    # No internal yield from execute or release can deliver a pending cancellation here.
    async def execute(*args: object) -> str:
        return fail("A") if boundary == "execute" else "A"

    with pytest.raises(asyncio.CancelledError):
        await asyncio.create_task(router.run_stage("judge", [], execute, fail, input_chars=0))
    logged = stream.getvalue()
    assert logged.count("event=llm_stage_cancelled") == 1
    assert "event=llm_invocation_failed" not in logged and "event=llm_stage_failed" not in logged
    probe_b.assert_not_awaited()
    assert calls == []
    assert await stage_result(router, "judge") == "a"


@pytest.mark.parametrize(
    "boundary", ["execution", "validation", "preflight", "cancelled", "success"]
)
async def test_failed_cleanup_stops_fallback_and_preserves_primary(
    boundary: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock = ManualClock()
    a, b, router = primary_and_backup(clock)
    primary: BaseException = (
        asyncio.CancelledError("stage cancelled")
        if boundary == "cancelled"
        else ExecutionFailure(ErrorCode.LLM_STAGE_FAILED, "primary")
    )
    cleanup = RuntimeError("secret-cleanup-detail")
    probe_b = AsyncMock(wraps=b.client.try_reserve)
    monkeypatch.setattr(b.client, "try_reserve", probe_b)
    release = a.capacity._release

    async def release_then_fail() -> None:
        await release()
        raise cleanup

    async def execute(*args: object) -> str:
        if boundary in {"execution", "cancelled"}:
            raise primary
        return "valid"

    def validate(raw: str) -> str:
        if boundary == "validation":
            raise primary
        return raw

    with monkeypatch.context() as patch:
        patch.setattr(a.capacity, "_release", release_then_fail)
        if boundary == "preflight":
            patch.setattr(a.client, "prepare_request", Mock(side_effect=primary))
        expected = cleanup if boundary == "success" else primary
        with pytest.raises(type(expected)) as caught:
            await router.run_stage("judge", [], execute, validate, input_chars=0)
    assert caught.value is expected
    probe_b.assert_not_awaited()
    assert a.capacity.in_use == 0
    assert b.adapter.complete_text_prepared.await_count == 0
    records = [
        record
        for record in caplog.records
        if getattr(record, "gateway_event", "") == "llm_cleanup_failed"
    ]
    assert len(records) == 1
    assert getattr(records[0], "gateway_fields", None) == {
        "stage": "judge",
        "provider": "A",
        "instance": "processor",
        "interface": "processing",
        "model": "model",
        "reason": "reservation_release",
    }
    assert not records[0].exc_info
    assert await stage_result(router, "judge") == "a"


async def test_cleanup_diagnostic_logger_failure_preserves_primary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock()
    a, b, router = primary_and_backup(clock)
    primary = ValueError("invalid local validator")
    release = a.capacity._release

    async def release_then_fail() -> None:
        await release()
        raise RuntimeError("failed release")

    async def execute(*args: object) -> str:
        return "raw"

    def validate(raw: str) -> str:
        raise primary

    with monkeypatch.context() as patch:
        patch.setattr(a.capacity, "_release", release_then_fail)
        patch.setattr(
            "agent_search_gateway.fetch.processing.log_event",
            Mock(side_effect=RuntimeError("logger failed")),
        )
        with pytest.raises(ValueError) as caught:
            await router.run_stage("judge", [], execute, validate, input_chars=0)

    assert caught.value is primary
    assert a.capacity.in_use == 0 and b.adapter.complete_text_prepared.await_count == 0
    assert await stage_result(router, "judge") == "a"


async def test_cancelled_observer_join_reports_cleanup_error_and_preserves_cancellation(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = ManualClock()
    a, b, router = primary_and_backup(clock)
    wait = a.client.wait_available

    async def fail_during_cleanup(budget: SelectionBudget) -> None:
        try:
            await wait(budget)
        except asyncio.CancelledError:
            raise RuntimeError("secret-observer-detail") from None

    monkeypatch.setattr(a.client, "wait_available", fail_during_cleanup)
    baseline = asyncio.all_tasks()
    async with a.capacity.lease(), b.capacity.lease(), running(router) as task:
        await until(task, lambda: len(clock.sleepers) == 2)
        task.cancel("external cancellation")
        with pytest.raises(asyncio.CancelledError, match="external cancellation"):
            await task
    assert asyncio.all_tasks() == baseline and not clock.sleepers
    assert any(
        getattr(record, "gateway_event", "") == "llm_cleanup_failed" for record in caplog.records
    )
    assert "secret-observer-detail" not in caplog.text
    a.adapter.complete_text_prepared.assert_not_awaited()
    b.adapter.complete_text_prepared.assert_not_awaited()
    assert await stage_result(router, "judge") == "a"


async def test_cancelling_selection_lock_waiter_keeps_owner_and_lock_usable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock()
    a = Candidate("A", clock)
    router = scheduler(clock, public=(a,))
    entered, proceed, contended = asyncio.Event(), asyncio.Event(), asyncio.Event()
    reserve, acquire = a.client.try_reserve, router._selection_lock.acquire

    async def paused_reserve() -> CredentialReservation[LLMAdapters] | None:
        entered.set()
        await proceed.wait()
        return await reserve()

    async def observed_acquire() -> bool:
        if router._selection_lock.locked():
            contended.set()
        return await acquire()

    monkeypatch.setattr(a.client, "try_reserve", paused_reserve)
    monkeypatch.setattr(router._selection_lock, "acquire", observed_acquire)
    async with running(router) as owner:
        try:
            await entered.wait()
            async with running(router) as waiter:
                await contended.wait()
                waiter.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await waiter
                assert not owner.done() and a.capacity.in_use == 0
        finally:
            proceed.set()
        assert await owner == "a"
    assert a.adapter.complete_text_prepared.await_count == 1
    assert await stage_result(router, "judge") == "a"


async def test_repeated_cancellation_joins_all_observer_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock()
    a, b, router = primary_and_backup(clock)
    cleaning, finish = asyncio.Event(), asyncio.Event()
    wait_gate = a.capacity.wait_until_available

    async def hold_cleanup() -> None:
        try:
            await wait_gate()
        finally:
            cleaning.set()
            await finish.wait()

    monkeypatch.setattr(a.capacity, "wait_until_available", hold_cleanup)
    baseline = asyncio.all_tasks()
    async with a.capacity.lease(), b.capacity.lease(), running(router) as task:
        await until(task, lambda: len(clock.sleepers) == 2)
        task.cancel()
        try:
            await cleaning.wait()
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert asyncio.all_tasks() == baseline and not clock.sleepers
    a.adapter.complete_text_prepared.assert_not_awaited()
    b.adapter.complete_text_prepared.assert_not_awaited()
    assert await stage_result(router, "judge") == "a"


async def test_repeated_cancellation_waits_for_first_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock()
    a, b, router = primary_and_backup(clock)
    cleaning, finish = asyncio.Event(), asyncio.Event()
    release = a.capacity._release

    async def hold_release() -> None:
        cleaning.set()
        await finish.wait()
        await release()

    prepare = Mock(side_effect=asyncio.CancelledError("preflight"))
    baseline = asyncio.all_tasks()
    with monkeypatch.context() as patch:
        release_once = AsyncMock(side_effect=hold_release)
        patch.setattr(a.capacity, "_release", release_once)
        patch.setattr(a.client, "prepare_request", prepare)
        async with running(router) as task:
            try:
                await cleaning.wait()
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()
                await asyncio.sleep(0)
                assert a.capacity.in_use == 1 and not task.done()
            finally:
                finish.set()
            with pytest.raises(asyncio.CancelledError):
                await task
    release_once.assert_awaited_once_with()
    assert asyncio.all_tasks() == baseline and a.capacity.in_use == 0
    a.adapter.complete_text_prepared.assert_not_awaited()
    b.adapter.complete_text_prepared.assert_not_awaited()
    assert await stage_result(router, "judge") == "a"


async def test_cancellation_during_failing_release_preserves_caller_cancellation(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = ManualClock()
    a, b, router = primary_and_backup(clock)
    release = a.capacity._release
    cleaning, finish = asyncio.Event(), asyncio.Event()

    async def fail_after_release() -> None:
        cleaning.set()
        await finish.wait()
        await release()
        raise RuntimeError("secret-cleanup-detail")

    async def immediate_result(*args: object) -> str:
        return "valid"

    with monkeypatch.context() as patch:
        patch.setattr(a.capacity, "_release", fail_after_release)
        async with asyncio.timeout(2), asyncio.TaskGroup() as group:
            task = group.create_task(
                router.run_stage("judge", [], immediate_result, str, input_chars=0)
            )
            try:
                await cleaning.wait()
                task.cancel("cancel during release")
                await asyncio.sleep(0)
                assert not task.done()
            finally:
                finish.set()
            with pytest.raises(asyncio.CancelledError, match="cancel during release"):
                await task

    assert a.capacity.in_use == 0 and b.adapter.complete_text_prepared.await_count == 0
    assert any(
        getattr(record, "gateway_event", "") == "llm_cleanup_failed" for record in caplog.records
    )
    assert await stage_result(router, "judge") == "a"


async def test_logger_failure_after_selection_releases_first_and_stops_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock()
    a, b, router = primary_and_backup(clock)
    failure = RuntimeError("logger failed")
    with monkeypatch.context() as patch:
        patch.setattr("agent_search_gateway.credentials.pool.log_event", Mock(side_effect=failure))
        with pytest.raises(RuntimeError) as caught:
            await stage_result(router, "judge")

    assert caught.value is failure
    assert a.capacity.in_use == 0
    a.adapter.complete_text_prepared.assert_not_awaited()
    b.adapter.complete_text_prepared.assert_not_awaited()
    assert await stage_result(router, "judge") == "a"


@pytest.mark.parametrize(
    "boundary", ["first_permit", "send", "http_backoff", "protocol_backoff", "credential_fallback"]
)
async def test_cancellation_stops_physical_attempts_and_preserves_sent_permits(
    boundary: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock()
    entered, resume = asyncio.Event(), asyncio.Event()
    hosts: list[str] = []
    gates = {host: CapacityGate(1) for host in ("a1", "a2", "b")}
    rates = {
        host: RateGate(
            ResolvedRatePolicy(min_interval_seconds=1), monotonic=clock.monotonic, sleep=clock.sleep
        )
        for host in gates
    }
    policy = RetryPolicy(2, 1, 1, 5)
    recovering = False

    pauses: list[str] = []

    async def pause(where: str) -> None:
        pauses.append(where)
        entered.set()
        await resume.wait()

    async def http_backoff(delay: float) -> None:
        await pause("http_backoff")

    async def protocol_backoff(delay: float) -> None:
        await pause("protocol_backoff")

    async def respond(request: httpx.Request) -> httpx.Response:
        host = request.url.host.split(".")[0]
        hosts.append(host)
        if recovering:
            return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
        if boundary == "send":
            await pause("send")
        if boundary == "credential_fallback":
            return httpx.Response(404)
        if boundary == "protocol_backoff":
            return httpx.Response(200, json={"choices": []})
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        clients = {}
        for alias, members in (("A", ("a1", "a2")), ("B", ("b",))):
            adapters = []
            for host in members:
                executor = HttpExecutor(
                    http,
                    policy,
                    provider_name=alias,
                    rate_gate=rates[host],
                    sleep=http_backoff,
                    monotonic=clock.monotonic,
                )
                adapter = OpenAIChatCompletionsClient(
                    name=alias,
                    api_url=f"https://{host}.example.test",
                    secret=SecretValue("fixture"),
                    executor=executor,
                    retry_policy=policy,
                    sleep=protocol_backoff,
                )
                adapters.append(adapter)
            clients[alias] = single_pair_client(
                alias,
                [
                    CredentialMember(adapter, gates[host], rates[host])
                    for adapter, host in zip(adapters, members, strict=True)
                ],
                strategy="fill_first",
            )
        router = ProcessingScheduler(
            stage_pools={"judge": pool(clients, "A")},
            public_pool=pool(clients, "B"),
            request_timeout_seconds=5,
        )
        if boundary == "credential_fallback":
            # Pause while selecting the second credential before its physical send.
            try_lease = gates["a2"].try_lease

            async def hold_fallback() -> CapacityLease | None:
                await pause("credential_fallback")
                return await try_lease()

            monkeypatch.setattr(gates["a2"], "try_lease", hold_fallback)
        if boundary == "first_permit":
            reserve = clients["A"].try_reserve

            async def win_rate_race() -> CredentialReservation[LLMAdapters] | None:
                first = await reserve()
                assert first is not None
                await rates["a1"].permit(timeout_seconds=0)
                return first

            monkeypatch.setattr(clients["A"], "try_reserve", win_rate_race)
        baseline = asyncio.all_tasks()
        async with running(router) as task:
            if boundary == "first_permit":
                await until(task, lambda: bool(clock.sleepers))
            else:
                await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert pauses == ([] if boundary == "first_permit" else [boundary])
        assert hosts == ([] if boundary == "first_permit" else ["a1"])
        assert rates["a1"].next_available_in_seconds() == 1
        assert (
            rates["a2"].next_available_in_seconds() == rates["b"].next_available_in_seconds() == 0
        )
        assert all(gate.in_use == 0 for gate in gates.values())
        assert asyncio.all_tasks() == baseline and not clock.sleepers
        monkeypatch.undo()
        recovering = True
        await clock.advance_to(1)
        assert await stage_result(router, "judge") == "ok"
        assert hosts[-1] == "a1"


async def test_observer_cleanup_failure_preserves_prior_candidate_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock()
    a, b, c = (Candidate(name, clock) for name in ("A", "B", "C"))
    router = scheduler(clock, stage=(a,), public=(b, c))
    primary = ExecutionFailure(ErrorCode.LLM_STAGE_FAILED, "candidate failed")
    a.adapter.complete_text_prepared.side_effect = primary
    wait = c.client.wait_available

    async def fail_during_cleanup(budget: SelectionBudget) -> None:
        try:
            await wait(budget)
        except asyncio.CancelledError:
            raise RuntimeError("observer cleanup failed") from None

    monkeypatch.setattr(c.client, "wait_available", fail_during_cleanup)
    baseline = asyncio.all_tasks()
    async with b.capacity.lease() as held, c.capacity.lease(), running(router) as task:
        await until(task, lambda: len(clock.sleepers) == 2)
        await held.release()
        with pytest.raises(ExecutionFailure) as caught:
            await task
    assert caught.value is primary
    assert (
        b.adapter.complete_text_prepared.await_count
        == c.adapter.complete_text_prepared.await_count
        == 0
    )
    assert asyncio.all_tasks() == baseline and not clock.sleepers
    assert all(candidate.capacity.in_use == 0 for candidate in (a, b, c))


async def test_cancelled_unsuccessful_probe_stops_before_next_reservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock()
    a, b, router = primary_and_backup(clock)
    reserve = a.client.try_reserve
    probe_b = AsyncMock(wraps=b.client.try_reserve)

    async def cancel_on_blocked_probe() -> CredentialReservation[LLMAdapters] | None:
        first = await reserve()
        assert first is None
        cancel_stage()
        return first

    with monkeypatch.context() as patch:
        patch.setattr(a.client, "try_reserve", cancel_on_blocked_probe)
        patch.setattr(b.client, "try_reserve", probe_b)
        async with a.capacity.lease():
            with pytest.raises(asyncio.CancelledError):
                await asyncio.create_task(stage_result(router, "judge"))
    probe_b.assert_not_awaited()
    assert b.capacity.max_observed_in_use == 0
    assert await stage_result(router, "judge") == "a"


async def test_peer_wakeup_preserves_observer_failure_during_credential_waiter_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock()
    a, b, router = primary_and_backup(clock)
    primary = RuntimeError("capacity observation failed")
    fail, cleaning, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
    observers: list[asyncio.Task[None]] = []
    wait = a.client.wait_available

    async def observe(budget: SelectionBudget) -> None:
        observer = asyncio.current_task()
        assert observer is not None
        observers.append(observer)
        await wait(budget)

    async def failed_capacity_wait() -> None:
        await fail.wait()
        raise primary

    async def delayed_timer_cleanup(delay: float) -> None:
        try:
            await clock.sleep(delay)
        finally:
            cleaning.set()
            await finish.wait()

    monkeypatch.setattr(a.client, "wait_available", observe)
    monkeypatch.setattr(a.capacity, "wait_until_available", failed_capacity_wait)
    monkeypatch.setattr(a.client._pool, "_sleep", delayed_timer_cleanup)
    baseline = asyncio.all_tasks()
    async with a.capacity.lease(), b.capacity.lease() as held, running(router) as task:
        try:
            await until(task, lambda: len(clock.sleepers) == 2)
            fail.set()
            await cleaning.wait()
            await held.release()
            await until(task, lambda: observers[0].cancelling() > 0)
        finally:
            finish.set()
        with pytest.raises(RuntimeError) as caught:
            await task
    assert caught.value is primary
    b.adapter.complete_text_prepared.assert_not_awaited()
    assert asyncio.all_tasks() == baseline and not clock.sleepers
