from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from typing import Literal
from unittest.mock import create_autospec

import pytest

from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.contracts.execution import (
    ChatMessage,
    FetchLLMStage,
    LLMInvocation,
    PreparedLLMClient,
    ReservableLLMClient,
    StageScheduler,
)
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.credentials.pool import (
    CredentialMember,
    CredentialPool,
    CredentialReservation,
)
from agent_search_gateway.credentials.rate_limit import SelectionBudget
from agent_search_gateway.errors import (
    ConfigFailure,
    ErrorCode,
    ExecutionFailure,
    InputFailure,
    ProtocolFailure,
)
from agent_search_gateway.fetch.processing import ProcessingPool, ProcessingScheduler
from agent_search_gateway.input_limits import PreparedInput
from agent_search_gateway.llm.stages import LLMStages
from agent_search_gateway.providers.llm.pooled import PooledLLMClient
from tests.support.controlled import ControlledProvider
from tests.support.llm_stages import processing_pool, same_model_scheduler


def client(
    name: str,
    calls: list[LLMInvocation],
    gate: CapacityGate | None = None,
    *,
    hold_first: ControlledProvider | None = None,
    respond: Callable[[LLMInvocation], str] | None = None,
) -> PooledLLMClient:
    first_call = True

    async def complete(
        invocation: LLMInvocation, messages: Sequence[ChatMessage], prepared: PreparedInput
    ) -> str:
        nonlocal first_call
        calls.append(invocation)
        if first_call and hold_first is not None:
            first_call = False
            return await hold_first.run(invocation.provider)
        return respond(invocation) if respond is not None else invocation.provider

    member = create_autospec(PreparedLLMClient, instance=True)
    member.complete_text_prepared.side_effect = complete
    pool = CredentialPool[PreparedLLMClient]("llm", name, [CredentialMember(member, gate)])
    return PooledLLMClient(pool, lambda invocation, messages: PreparedInput(b"{}", 2, False))


async def execute_text(
    client: ReservableLLMClient,
    invocation: LLMInvocation,
    messages: Sequence[ChatMessage],
    prepared: PreparedInput,
    first: CredentialReservation[PreparedLLMClient],
    budget: SelectionBudget,
) -> str:
    return await client.complete_text_reserved(
        invocation, messages, prepared, first=first, budget=budget
    )


async def test_stage_pool_precedes_ready_public_pool() -> None:
    stage, public, second = [LLMInvocation(alias, "model") for alias in ("S1", "G1", "G2")]
    calls: list[LLMInvocation] = []
    clients = {i.provider: client(i.provider, calls) for i in (stage, public, second)}
    router = ProcessingScheduler(
        public_pool=processing_pool(clients, ("processor", public), ("processor", second)),
        stage_pools={"judge": processing_pool(clients, ("processor", stage))},
        request_timeout_seconds=1,
    )
    messages = [{"role": "user", "content": "x"}]
    assert await router.run_stage("judge", messages, execute_text, str.lower, input_chars=1) == "s1"
    assert calls == [stage]
    assert (
        await router.run_stage("safety", messages, execute_text, str.lower, input_chars=1) == "g1"
    )
    assert calls == [stage, public]


def pool(
    clients: Mapping[str, PooledLLMClient],
    *names: str,
    strategy: Literal["round_robin", "fill_first"] = "round_robin",
) -> ProcessingPool[InstanceKey]:
    return processing_pool(
        clients, *(("processor", LLMInvocation(name, "model")) for name in names), strategy=strategy
    )


async def stage_result(router: StageScheduler, stage: FetchLLMStage) -> str:
    return await router.run_stage(
        stage, [{"role": "user", "content": "x"}], execute_text, str.lower, input_chars=1
    )


async def test_public_round_robin_shared_by_all_stages() -> None:
    calls: list[LLMInvocation] = []
    clients = {name: client(name, calls) for name in ("G1", "G2")}
    router = ProcessingScheduler(
        public_pool=pool(clients, "G1", "G2"),
        stage_pools={},
        request_timeout_seconds=1,
    )
    stages: tuple[FetchLLMStage, ...] = ("judge", "safety", "content_clean", "focus_summary")
    assert [await stage_result(router, stage) for stage in stages] == ["g1", "g2", "g1", "g2"]


@pytest.mark.parametrize("tier", ["stage", "public"])
async def test_fill_first_allows_two_calls_on_unlimited_first_member(tier: str) -> None:
    calls: list[LLMInvocation] = []
    first = ControlledProvider()
    clients = {"A": client("A", calls, hold_first=first), "B": client("B", calls)}
    candidates = pool(clients, "A", "B", strategy="fill_first")
    router = ProcessingScheduler(
        public_pool=candidates if tier == "public" else ProcessingPool(),
        stage_pools={"judge": candidates} if tier == "stage" else {},
        request_timeout_seconds=1,
    )
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        pending = group.create_task(stage_result(router, "judge"))
        await first.entered.wait()
        try:
            assert await stage_result(router, "judge") == "a"
            assert calls == [candidates.entries[0].invocation] * 2
            assert not pending.done()
        finally:
            first.release.set()
    assert pending.result() == "a"


async def test_blocked_stage_members_yield_to_the_next_ready_member() -> None:
    calls: list[LLMInvocation] = []
    clients = {name: client(name, calls, CapacityGate(1)) for name in ("S1", "S2", "G1")}
    router = ProcessingScheduler(
        public_pool=pool(clients, "G1"),
        stage_pools={"judge": pool(clients, "S1", "S2")},
        request_timeout_seconds=1,
    )
    first = await clients["S1"].try_reserve()
    assert first is not None
    try:
        assert await stage_result(router, "judge") == "s2"
        second = await clients["S2"].try_reserve()
        assert second is not None
        try:
            assert await stage_result(router, "judge") == "g1"
        finally:
            await second.release()
    finally:
        await first.release()
    assert await stage_result(router, "judge") == "s1"


async def test_stage_default_strategy_is_independent_of_public_fill_first() -> None:
    calls: list[LLMInvocation] = []
    clients = {name: client(name, calls) for name in ("S1", "S2", "G1", "G2")}
    router = ProcessingScheduler(
        public_pool=pool(clients, "G1", "G2", strategy="fill_first"),
        stage_pools={
            "judge": pool(clients, "S1", "S2"),
            "safety": ProcessingPool(),
        },
        request_timeout_seconds=1,
    )
    stages: tuple[FetchLLMStage, ...] = ("judge", "safety", "judge", "safety")
    assert [await stage_result(router, stage) for stage in stages] == ["s1", "g1", "s2", "g1"]


async def test_public_round_robin_uses_original_indices_when_entries_are_skipped() -> None:
    calls: list[LLMInvocation] = []
    names = ("A", "B", "C", "D")
    clients = {name: client(name, calls, CapacityGate(1)) for name in names}
    router = ProcessingScheduler(
        public_pool=pool(clients, *names),
        stage_pools={"judge": pool(clients, "B")},
        request_timeout_seconds=1,
    )
    assert await stage_result(router, "safety") == "a"
    held_b = await clients["B"].try_reserve()
    assert held_b is not None
    try:
        held_c = await clients["C"].try_reserve()
        assert held_c is not None
        try:
            assert await stage_result(router, "judge") == "d"
        finally:
            await held_c.release()
        assert await stage_result(router, "safety") == "a"
        assert await stage_result(router, "judge") == "c"
    finally:
        await held_b.release()
    assert await stage_result(router, "focus_summary") == "d"
    assert await stage_result(router, "judge") == "b"


@pytest.mark.parametrize(
    ("alternate_alias", "alternate_model", "instance"),
    [
        ("ALIAS", "model", "processor"),
        ("alias", "MODEL", "alternate"),
        ("alias", "model", "alternate"),
    ],
)
async def test_stage_identity_shadows_public_even_if_capacity_returns_during_scan(
    alternate_alias: str, alternate_model: str, instance: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = LLMInvocation("alias", "model", {"temperature": 0.1})
    shadowed = LLMInvocation("alias", "model", {"temperature": 0.8})
    alternate = LLMInvocation(alternate_alias, alternate_model)
    calls: list[LLMInvocation] = []
    clients = {name: client(name, calls, CapacityGate(1)) for name in {"alias", alternate_alias}}
    router = ProcessingScheduler(
        public_pool=processing_pool(
            clients, ("processor", shadowed), (instance, alternate), strategy="fill_first"
        ),
        stage_pools={"judge": processing_pool(clients, ("processor", stage))},
        request_timeout_seconds=1,
    )
    await stage_result(router, "judge")
    reserve = clients["alias"].try_reserve
    held = await reserve()
    assert held is not None

    async def reserve_then_free_capacity() -> CredentialReservation[PreparedLLMClient] | None:
        reservation = await reserve()
        await held.release()
        return reservation

    try:
        with monkeypatch.context() as patch:
            patch.setattr(clients["alias"], "try_reserve", reserve_then_free_capacity)
            await stage_result(router, "judge")
    finally:
        await held.release()
    await stage_result(router, "safety")
    assert calls == [stage, alternate, shadowed]


@pytest.mark.parametrize("tier", ["public", "stage"])
async def test_concurrent_stages_advance_cursors_at_reservation(tier: str) -> None:
    first = ControlledProvider()
    calls: list[LLMInvocation] = []
    clients = {"A": client("A", calls, hold_first=first), "B": client("B", calls)}
    candidates = pool(clients, "A", "B")
    router = ProcessingScheduler(
        public_pool=candidates if tier == "public" else ProcessingPool(),
        stage_pools={}
        if tier == "public"
        else {"judge": candidates, "safety": pool(clients, "A", "B")},
        request_timeout_seconds=1,
    )
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        pending = group.create_task(stage_result(router, "judge"))
        await first.entered.wait()
        try:
            assert calls == [candidates.entries[0].invocation]
            assert await stage_result(router, "safety") == ("b" if tier == "public" else "a")
            assert await stage_result(router, "judge") == ("a" if tier == "public" else "b")
            assert not pending.done()
        finally:
            first.release.set()
    assert pending.result() == "a"
    assert await stage_result(router, "safety") == "b"


async def test_independent_calls_have_fresh_candidate_budgets() -> None:
    calls: list[LLMInvocation] = []
    budgets: list[SelectionBudget] = []
    clients = {"A": client("A", calls)}
    router = ProcessingScheduler(
        public_pool=pool(clients, "A"),
        stage_pools={},
        request_timeout_seconds=3,
    )

    async def execute(
        client: ReservableLLMClient,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
        prepared: PreparedInput,
        first: CredentialReservation[PreparedLLMClient],
        budget: SelectionBudget,
    ) -> str:
        assert budget.remaining_seconds == 3
        budget.charge_wait(2)
        budgets.append(budget)
        return await execute_text(client, invocation, messages, prepared, first, budget)

    for _ in range(2):
        assert await router.run_stage("judge", (), execute, str.lower, input_chars=0) == "a"
    assert budgets[0] is not budgets[1]


async def test_overlapping_probes_share_one_atomic_public_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[LLMInvocation] = []
    clients = {name: client(name, calls) for name in ("A", "B")}
    router = ProcessingScheduler(
        public_pool=pool(clients, "A", "B"),
        stage_pools={},
        request_timeout_seconds=1,
    )
    original_reserve = clients["A"].try_reserve
    entered, resume, second_started = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def delayed_probe() -> CredentialReservation[PreparedLLMClient] | None:
        if not entered.is_set():
            entered.set()
            await resume.wait()
        return await original_reserve()

    async def concurrent_call() -> str:
        second_started.set()
        return await stage_result(router, "safety")

    monkeypatch.setattr(clients["A"], "try_reserve", delayed_probe)
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        first = group.create_task(stage_result(router, "judge"))
        await entered.wait()
        second = group.create_task(concurrent_call())
        await second_started.wait()
        resume.set()
    assert (first.result(), second.result()) == ("a", "b")


async def test_candidate_failure_tries_next_identity_once() -> None:
    calls: list[LLMInvocation] = []
    gate = CapacityGate(1)

    def respond(invocation: LLMInvocation) -> str:
        if invocation.provider == "S1":
            assert len(calls) == 1
            assert gate.in_use == 1
            raise ExecutionFailure(ErrorCode.LLM_STAGE_FAILED, "stage provider exhausted")
        assert gate.in_use == 0
        return "public result"

    clients = {
        "S1": client("S1", calls, gate, respond=respond),
        "G1": client("G1", calls, respond=respond),
    }
    router = ProcessingScheduler(
        public_pool=pool(clients, "G1"),
        stage_pools={"judge": pool(clients, "S1")},
        request_timeout_seconds=1,
    )
    assert await stage_result(router, "judge") == "public result"
    assert [i.provider for i in calls] == ["S1", "G1"]


async def test_fallback_rescans_stage_priority_when_a_stage_member_becomes_ready() -> None:
    calls: list[LLMInvocation] = []
    current = ControlledProvider()
    clients = {
        "S1": client("S1", calls, CapacityGate(1)),
        "S2": client("S2", calls, hold_first=current),
        "G1": client("G1", calls),
    }
    router = ProcessingScheduler(
        public_pool=pool(clients, "G1"),
        stage_pools={"judge": pool(clients, "S1", "S2")},
        request_timeout_seconds=1,
    )

    def validate(raw: str) -> str:
        if raw == "S2":
            raise ExecutionFailure(ErrorCode.LLM_STAGE_FAILED, "invalid stage output")
        return raw

    held = await clients["S1"].try_reserve()
    assert held is not None
    try:
        async with asyncio.timeout(2), asyncio.TaskGroup() as group:
            pending = group.create_task(
                router.run_stage("judge", (), execute_text, validate, input_chars=0)
            )
            await current.entered.wait()
            await held.release()
            current.release.set()
    finally:
        await held.release()
    assert pending.result() == "S1"
    assert [i.provider for i in calls] == ["S2", "S1"]


@pytest.mark.parametrize("last_boundary", ["execute", "validate"])
async def test_last_actual_failure_preserved_and_next_request_retries_first(
    last_boundary: str,
) -> None:
    calls: list[LLMInvocation] = []
    cause = ValueError("malformed response")
    final = ProtocolFailure(
        ErrorCode.PROTOCOL_ERROR,
        "bad output",
        reason="bad_output",
        diagnostics={"category": "decode"},
    )

    def respond(invocation: LLMInvocation) -> str:
        if invocation.provider == "A":
            if len(calls) == 1:
                raise ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "upstream unavailable")
            return "recovered"
        if last_boundary == "execute":
            raise final from cause
        return "invalid"

    def validate(raw: str) -> str:
        if raw == "invalid":
            raise final from cause
        return raw

    clients = {name: client(name, calls, respond=respond) for name in ("A", "B")}
    router = ProcessingScheduler(
        public_pool=pool(clients, "A", "B", strategy="fill_first"),
        stage_pools={},
        request_timeout_seconds=1,
    )
    with pytest.raises(ExecutionFailure) as caught:
        await router.run_stage("judge", (), execute_text, validate, input_chars=0)
    assert caught.value is final
    assert caught.value.__cause__ is cause
    assert await router.run_stage("judge", (), execute_text, validate, input_chars=0) == "recovered"
    assert [i.provider for i in calls] == ["A", "B", "A"]


@pytest.mark.parametrize("stage", ["content_clean", "focus_summary"])
@pytest.mark.parametrize("primary, expected", [("  clean  ", ["A"]), (" \n ", ["A", "B"])])
async def test_text_stage_normalizes_first_valid_response(
    stage: FetchLLMStage, primary: str, expected: list[str]
) -> None:
    calls: list[LLMInvocation] = []
    clients = {
        "A": client("A", calls, respond=lambda _: primary),
        "B": client("B", calls, respond=lambda _: " clean\t"),
    }
    router = ProcessingScheduler(
        public_pool=pool(clients, "A", "B", strategy="fill_first"),
        stage_pools={},
        request_timeout_seconds=1,
    )
    result = await router.run_stage(
        stage, (), execute_text, lambda raw: LLMStages._require_non_empty(raw, stage), input_chars=0
    )
    assert result == "clean"
    assert [i.provider for i in calls] == expected


async def test_failed_stage_model_keeps_shadow_and_allows_another_model_of_same_alias() -> None:
    stage = LLMInvocation("A", "m1", {"temperature": 0.1})
    shadowed = LLMInvocation("A", "m1", {"temperature": 0.8})
    alternate = LLMInvocation("A", "m2")
    calls: list[LLMInvocation] = []

    def respond(invocation: LLMInvocation) -> str:
        if invocation == stage:
            raise ExecutionFailure(ErrorCode.LLM_STAGE_FAILED, "model failed")
        return invocation.model

    clients = {"A": client("A", calls, CapacityGate(1), respond=respond)}
    router = ProcessingScheduler(
        public_pool=processing_pool(
            clients, ("processor", shadowed), ("alternate", alternate), strategy="fill_first"
        ),
        stage_pools={"judge": processing_pool(clients, ("processor", stage))},
        request_timeout_seconds=1,
    )
    assert await stage_result(router, "judge") == "m2"
    assert await stage_result(router, "safety") == "m1"
    assert calls == [stage, alternate, shadowed]


async def test_local_preflight_stops_after_upstream_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[LLMInvocation] = []
    gate = CapacityGate(1)
    local_failure = ExecutionFailure(ErrorCode.LLM_STAGE_FAILED, "input_budget_unfit")

    def upstream_failure(invocation: LLMInvocation) -> str:
        raise ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "upstream unavailable")

    def preflight(invocation: LLMInvocation, messages: Sequence[ChatMessage]) -> PreparedInput:
        assert gate.in_use == 1
        raise local_failure

    clients = {
        "A": client("A", calls, respond=upstream_failure),
        "B": client("B", calls, gate),
        "C": client("C", calls),
    }
    monkeypatch.setattr(clients["B"], "prepare_request", preflight)
    router = ProcessingScheduler(
        public_pool=pool(clients, "A", "B", "C"), stage_pools={}, request_timeout_seconds=1
    )
    with pytest.raises(ExecutionFailure) as caught:
        await stage_result(router, "safety")
    assert caught.value is local_failure
    assert gate.in_use == 0
    assert [i.provider for i in calls] == ["A"]


@pytest.mark.parametrize("boundary", ["execute", "validate"])
@pytest.mark.parametrize(
    "failure",
    [
        ConfigFailure(ErrorCode.CONFIG_ERROR, "configuration"),
        InputFailure(ErrorCode.BAD_REQUEST, "input"),
        RuntimeError("internal error"),
        TypeError("unexpected type"),
        asyncio.CancelledError(),
    ],
)
async def test_non_execution_failure_propagates_without_switching(
    boundary: str, failure: BaseException
) -> None:
    calls: list[LLMInvocation] = []
    gate = CapacityGate(1)

    def respond(invocation: LLMInvocation) -> str:
        if boundary == "execute":
            raise failure
        return "raw"

    def validate(raw: str) -> str:
        raise failure

    clients = {"A": client("A", calls, gate, respond=respond), "B": client("B", calls)}
    router = ProcessingScheduler(
        public_pool=pool(clients, "A", "B"),
        stage_pools={},
        request_timeout_seconds=1,
    )
    with pytest.raises(type(failure)) as caught:
        await router.run_stage("judge", (), execute_text, validate, input_chars=0)
    assert caught.value is failure
    assert [i.provider for i in calls] == ["A"]
    assert gate.in_use == 0


@pytest.mark.parametrize("stage", ["judge", "safety", "content_clean", "focus_summary"])
@pytest.mark.parametrize("strategy", ["round_robin", "fill_first"])
@pytest.mark.parametrize("member_count", [1, 2])
async def test_stage_and_shared_pool_skip_only_the_same_instance(
    stage: FetchLLMStage, strategy: str, member_count: int
) -> None:
    first = LLMInvocation("local", "same", {"temperature": 0.1}, options_supplied=True)
    second = LLMInvocation("local", "same", {"temperature": 0.8}, options_supplied=True)
    attempts: list[tuple[LLMInvocation, Sequence[ChatMessage]]] = []

    async def complete(
        invocation: LLMInvocation, messages: Sequence[ChatMessage], prepared: PreparedInput
    ) -> str:
        attempts.append((invocation, messages))
        if invocation == first:
            raise ExecutionFailure(ErrorCode.LLM_STAGE_FAILED, "members exhausted")
        return "result"

    members = [create_autospec(PreparedLLMClient, instance=True) for _ in range(member_count)]
    for member in members:
        member.complete_text_prepared.side_effect = complete
    shared = CredentialPool[PreparedLLMClient](
        "llm", "local", [CredentialMember(member) for member in members]
    )
    pooled = PooledLLMClient(shared, lambda invocation, messages: PreparedInput(b"{}", 2, False))
    router = same_model_scheduler(pooled, stage, strategy)
    messages = [{"role": "user", "content": "same input"}]
    result = await router.run_stage(stage, messages, execute_text, str.lower, input_chars=10)
    assert result == "result"
    assert attempts == [(first, messages)] * member_count + [(second, messages)]
    assert all(member.complete_text_prepared.await_count >= 1 for member in members)


async def test_processing_defaults_are_owned_by_one_stage_call() -> None:
    calls: list[LLMInvocation] = []
    router = same_model_scheduler(client("local", calls), "judge", "fill_first")
    assert await stage_result(router, "judge") == "local"
    options = calls[0].extra_body
    assert isinstance(options, dict)
    options["temperature"] = 9
    assert await stage_result(router, "judge") == "local"
    assert calls[1].extra_body == {"temperature": 0.1}
