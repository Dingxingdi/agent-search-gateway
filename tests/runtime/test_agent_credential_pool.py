"""Exercise Agent credential selection through real offline CLI launches."""

import asyncio
import errno
import json
import logging
import tomllib
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.config.resolve import resolve_config
from agent_search_gateway.contracts.execution import AgentInvocation
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.credentials.rate_limit import (
    RateGate,
    ResolvedRatePolicy,
    SelectionBudget,
)
from agent_search_gateway.errors import ExecutionFailure, ParserFailure
from agent_search_gateway.fetch.generated import AgentFetchProvider
from agent_search_gateway.fetch.parser import FetchUnavailable
from agent_search_gateway.providers.agent import antigravity_cli as adapter
from agent_search_gateway.providers.agent.runner import AgentLaunch, AntigravityRunner
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.url_normalization import normalize_url
from tests.providers.agent.test_antigravity_lifecycle import assert_pipes_drained
from tests.support.agent_cli import (
    read_cli_events,
    wait_for_cli_start,
    write_fake_cli,
    write_recording_cli,
)
from tests.support.controlled import ManualClock
from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML
from tests.support.instance_gateway import CountingAsyncClient
from tests.support.search_markdown import VALID_BLOCK, web_markdown

WEB = InstanceKey("antigravity", "web")
ACADEMIC = InstanceKey("antigravity", "academic")
FETCH = InstanceKey("antigravity", "fetch")


@pytest.fixture
def commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("ASG_TEST_A", "ASG_TEST_B", "ASG_TEST_EXTRA"):
        monkeypatch.setenv(name, "synthetic")
    monkeypatch.delenv("ASG_TEST_ABSENT", raising=False)
    responses = {"": web_markdown(), "papers": VALID_BLOCK, "reader": "## Content\nbody"}
    markers = ("ASG_TEST_A", "ASG_TEST_B", "ASG_TEST_EXTRA", "ASG_TEST_ABSENT")
    for name in ("A", "B"):
        write_recording_cli(tmp_path, name, responses, markers)
    return tmp_path


def _runner(runtime: Runtime) -> AntigravityRunner:
    web = runtime.bindings.search_view[WEB].target
    assert isinstance(web, AntigravityRunner)
    return web


def _gates(runtime: Runtime) -> tuple[CapacityGate, CapacityGate]:
    first, second = _runner(runtime)._pool._members
    assert first.capacity is not None and second.capacity is not None
    return first.capacity, second.capacity


@asynccontextmanager
async def _runtime(
    commands: Path,
    strategy: str = "round_robin",
    *,
    rate_limits: bool = False,
    single: bool = False,
) -> AsyncIterator[Runtime]:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    data["retry"] = {"max_attempts": 3}
    data["providers"]["antigravity"] = {
        "credential_strategy": strategy,
        "instances": [
            {"name": "web", "interface": "web"},
            {"name": "academic", "interface": "academic", "model": "papers"},
            {"name": "fetch", "interface": "fetch", "model": "reader"},
        ],
        "credentials": [
            {
                "command": str(commands / name),
                "max_concurrency": slots,
                "timeout_seconds": timeout,
                "pass_env": [f"ASG_TEST_{name}", "ASG_TEST_ABSENT"],
            }
            for name, slots, timeout in (("A", 1, 11), ("B", 2, 17))
        ],
    }
    if single:
        data["providers"]["antigravity"]["credentials"].pop()
    if rate_limits:
        first, second = data["providers"]["antigravity"]["credentials"]
        first["rate_limits"] = [{"requests": 2, "period_seconds": 10}]
        second["rate_limits"] = [{"requests": 2, "period_seconds": 20}]
        second["command"] = first["command"]
    config = resolve_config(data, builtin_definitions(), {"POST_KEY": "synthetic"})
    runtime = await Runtime.build(
        config, RuntimePaths.from_home(commands), http_client_factory=CountingAsyncClient
    )
    async with asyncio.timeout(8), aclosing(runtime):
        yield runtime
        for member in _runner(runtime)._pool._members:
            assert member.capacity is not None and member.capacity.in_use == 0


async def _call(runtime: Runtime, key: InstanceKey) -> None:
    if key == FETCH:
        source = runtime.bindings.fetch_view[key].fetch_provider()
        result = await source.fetch(normalize_url("https://example.test/page"))
        assert result.raw_content == "body"
    else:
        query = SearchRequest(question="q", providers={key.provider: (SearchEntry(key.instance),)})
        await runtime.search_orchestrator.search(query, request_id=uuid4().hex[:8])


def _check_calls(
    directory: Path, *calls: tuple[str, InstanceKey], shared_command: bool = False
) -> None:
    events = read_cli_events(directory)
    starts = [event for event in events if event.kind == "start"]
    assert [event.command for event in starts] == [
        "A" if shared_command else name for name, _ in calls
    ]
    active = {}
    for event in events:
        if event.kind == "start":
            assert event.pid > 0 and event.pid not in active
            active[event.pid] = event.command
            assert list(active.values()).count(event.command) <= {"A": 1, "B": 2}[event.command]
        else:
            assert event.kind == "end"
            assert active.pop(event.pid) == event.command
    assert not active
    for event, (name, key) in zip(starts, calls, strict=True):
        options = ["--print-timeout", "11s" if name == "A" else "17s"]
        if key != WEB:
            options.extend(["--model", "papers" if key == ACADEMIC else "reader"])
        assert event.options == options
        assert event.flags == [f"ASG_TEST_{name}"]


async def test_web_academic_and_fetch_share_one_round_robin_cursor(commands: Path) -> None:
    async with _runtime(commands) as runtime:
        web = runtime.bindings.search_view[WEB].target
        academic = runtime.bindings.search_view[ACADEMIC].target
        fetch = runtime.bindings.fetch_view[FETCH].target
        assert isinstance(web, AntigravityRunner)
        assert web is academic is fetch
        for key in (WEB, ACADEMIC, FETCH):
            await _call(runtime, key)
    _check_calls(commands, ("A", WEB), ("B", ACADEMIC), ("A", FETCH))


async def test_fill_first_returns_to_a_after_release(commands: Path) -> None:
    async with _runtime(commands, "fill_first") as runtime:
        await _call(runtime, WEB)
        await _call(runtime, ACADEMIC)
        (commands / "hold-A").touch()
        async with asyncio.TaskGroup() as group:
            held = group.create_task(_call(runtime, FETCH))
            start = await wait_for_cli_start(commands, 3)
            await _call(runtime, WEB)
            assert not held.done()
            (commands / str(start.pid)).touch()
        (commands / "hold-A").unlink()
        await _call(runtime, ACADEMIC)
    _check_calls(commands, ("A", WEB), ("A", ACADEMIC), ("A", FETCH), ("B", WEB), ("A", ACADEMIC))


async def test_round_robin_failed_reservation_preserves_cursor(commands: Path) -> None:
    async with _runtime(commands) as runtime:
        runner = _runner(runtime)
        tickets = []
        try:
            for expected in (0, 1, 1):
                ticket = await runner.try_reserve()
                assert ticket is not None
                tickets.append(ticket)
                assert ticket.index == expected
            assert await runner.try_reserve() is None
        finally:
            for ticket in tickets:
                await ticket.release()
        await _call(runtime, WEB)
    _check_calls(commands, ("A", WEB))


@pytest.mark.parametrize("released", [0, 1], ids=["A", "B"])
async def test_fourth_call_uses_first_released_slot(
    commands: Path, monkeypatch: pytest.MonkeyPatch, released: int
) -> None:
    for name in ("A", "B"):
        (commands / f"hold-{name}").touch()
    waiting: set[CapacityGate] = set()
    blocked = asyncio.Event()
    wait = CapacityGate.wait_until_available

    async def track(gate: CapacityGate) -> None:
        waiting.add(gate)
        try:
            if len(waiting) == 2:
                blocked.set()
            await wait(gate)
        finally:
            waiting.remove(gate)

    monkeypatch.setattr(CapacityGate, "wait_until_available", track)
    async with _runtime(commands) as runtime, asyncio.TaskGroup() as group:
        gates = _gates(runtime)
        starts = []
        for number, key in enumerate((WEB, ACADEMIC, FETCH), 1):
            group.create_task(_call(runtime, key))
            starts.append(await wait_for_cli_start(commands, number))
        assert [gate.in_use for gate in gates] == [1, 2]
        fourth = group.create_task(_call(runtime, WEB))
        await blocked.wait()
        assert waiting == set(gates) and not fourth.done()
        assert len(read_cli_events(commands)) == 3
        (commands / str(starts[released].pid)).touch()
        last = await wait_for_cli_start(commands, 4)
        assert last.command == ("A", "B")[released]
        assert [gate.in_use for gate in gates] == [1, 2]
        for event in [*starts, last]:
            (commands / str(event.pid)).touch()
    assert not waiting
    assert [gate.max_observed_in_use for gate in gates] == [1, 2]
    _check_calls(commands, ("A", WEB), ("B", ACADEMIC), ("B", FETCH), (("A", "B")[released], WEB))


async def test_two_instances_in_one_request_keep_separate_attempts(commands: Path) -> None:
    for marker in ("hold-A", "hold-B", "fail-A"):
        (commands / marker).touch()
    query = SearchRequest(
        question="q", providers={"antigravity": (SearchEntry("web"), SearchEntry("academic"))}
    )
    async with _runtime(commands, "fill_first") as runtime, asyncio.TaskGroup() as group:
        search = group.create_task(runtime.search_orchestrator.search(query, request_id="11111111"))
        # Both instances launch before either can finish. Process startup order is immaterial.
        initial = [await wait_for_cli_start(commands, i) for i in (1, 2)]
        assert {event.command for event in initial} == {"A", "B"}
        fail = next(event for event in initial if event.command == "A")
        (commands / str(fail.pid)).touch()
        retry = await wait_for_cli_start(commands, 3)
        assert [gate.in_use for gate in _gates(runtime)] == [0, 2]
        for event in [*initial, retry]:
            (commands / str(event.pid)).touch()
    rows = Path(search.result()).read_text().splitlines()
    assert {json.loads(row)["type"] for row in rows} == {"web", "paper"}
    retried = ACADEMIC if "--model" in fail.options else WEB
    other = WEB if retried == ACADEMIC else ACADEMIC
    calls = [(e.command, retried if e == fail else other) for e in initial]
    _check_calls(commands, *calls, ("B", retried))


async def test_equal_commands_charge_independent_rate_windows_on_launch(
    commands: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock()

    def rate(policy: ResolvedRatePolicy) -> RateGate:
        return RateGate(policy, monotonic=clock.monotonic, sleep=clock.sleep)

    monkeypatch.setattr("agent_search_gateway.runtime.resources.make_rate_gate", rate)
    async with _runtime(commands, "fill_first", rate_limits=True) as runtime:
        runner = _runner(runtime)
        first, second = runner._pool._members
        assert first.rate is not None and second.rate is not None and first.rate is not second.rate
        assert first.capacity is not second.capacity
        ticket = await runner.try_reserve()
        assert ticket is not None and ticket.index == 0
        await ticket.release()
        # Both entries point to A here. Each failed launch consumes exactly one permit.
        (commands / "fail-A").touch()
        with pytest.raises(ExecutionFailure) as failed:
            await _call(runtime, FETCH)
        assert failed.value.reason == "nonzero_exit"
        (commands / "fail-A").unlink()
        assert second.rate.next_available_in_seconds() == 0
        assert first.rate.next_available_in_seconds() == 0
        await _call(runtime, ACADEMIC)
        assert first.rate.next_available_in_seconds() == 10
        assert second.rate.next_available_in_seconds() == 0
        await _call(runtime, WEB)
        assert second.rate.next_available_in_seconds() == 20
        assert await runner.try_reserve() is None
        await clock.advance_to(10)
        await _call(runtime, FETCH)
        assert first.rate.next_available_in_seconds() == 0
        assert second.rate.next_available_in_seconds() == 10
        assert not clock.sleepers
    _check_calls(
        commands,
        ("A", FETCH),
        ("B", FETCH),
        ("A", ACADEMIC),
        ("B", WEB),
        ("A", FETCH),
        shared_command=True,
    )


def _timed_fetch(commands: Path, clock: ManualClock) -> AgentFetchProvider:
    members = []
    for name, slots, timeout in (("A", 1, 11), ("B", 2, 17)):
        rate = RateGate(
            ResolvedRatePolicy(min_interval_seconds=10),
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )
        launch = AgentLaunch(str(commands / name), timeout, (f"ASG_TEST_{name}",), rate)
        members.append(CredentialMember(launch, CapacityGate(slots), rate))
    pool = CredentialPool(
        "agent", "antigravity", members, monotonic=clock.monotonic, sleep=clock.sleep
    )
    runner = AntigravityRunner(pool, request_timeout_seconds=5, prompt_max_bytes=4096)
    return AgentFetchProvider(runner, AgentInvocation("antigravity", "reader"), key=FETCH)


async def _wake_at(clock: ManualClock, deadline: float) -> None:
    while not clock.sleepers:
        await asyncio.sleep(0)
    assert list(clock.sleepers.values()) == [deadline]
    await clock.advance_to(deadline)


async def test_lost_launch_race_keeps_the_prior_execution_failure(
    commands: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock()
    provider = _timed_fetch(commands, clock)
    runner = provider._runner
    first, second = runner._pool._members
    first.adapter.rate.defer_until(3)
    second.adapter.rate.defer_until(3)
    budget = SelectionBudget(5)
    (commands / "fail-A").touch()
    permit = second.adapter.rate.permit

    async def compete(*, timeout_seconds: float, budget: SelectionBudget) -> float:
        # A separate invocation takes B's other slot and the last permit after reservation.
        monkeypatch.setattr(second.adapter.rate, "permit", permit)
        assert first.capacity is not None and first.capacity.in_use == 0
        assert second.capacity is not None and second.capacity.in_use == 1
        assert await runner("papers", []) == VALID_BLOCK
        return await permit(timeout_seconds=timeout_seconds, budget=budget)

    monkeypatch.setattr(second.adapter.rate, "permit", compete)
    baseline = asyncio.all_tasks()
    async with asyncio.timeout(8), asyncio.TaskGroup() as group:
        group.create_task(_wake_at(clock, 3))
        await provider.wait_fetch_available(budget)
        assert budget == SelectionBudget(2, 3)
        ticket = await provider.try_reserve_fetch()
        assert ticket is not None
        group.create_task(_wake_at(clock, 5))
        with pytest.raises(ExecutionFailure) as failure:
            await provider.fetch_reserved(normalize_url("https://example.test"), ticket, budget)

    assert failure.value.reason == "nonzero_exit"
    assert budget == SelectionBudget(0, 5) and clock.now == 5
    assert second.adapter.rate.next_available_in_seconds() == 8
    assert second.capacity is not None and second.capacity.in_use == 0
    assert not clock.sleepers and asyncio.all_tasks() == baseline
    _check_calls(commands, ("A", FETCH), ("B", ACADEMIC))


@pytest.mark.parametrize("release_at", [None, 4.875, 5.0])
async def test_full_agent_pool_spends_one_wait_and_joins_both_watchers(
    commands: Path, release_at: float | None
) -> None:
    clock = ManualClock()
    provider = _timed_fetch(commands, clock)
    first, second = provider._runner._pool._members
    assert first.capacity is not None and second.capacity is not None
    baseline = asyncio.all_tasks()
    budget = SelectionBudget(5)
    async with (
        asyncio.timeout(8),
        first.capacity.lease(),
        second.capacity.lease(),
        second.capacity.lease() as held,
        asyncio.TaskGroup() as group,
    ):
        assert await provider.try_reserve_fetch() is None
        if release_at is None:
            group.create_task(_wake_at(clock, 5))
            with pytest.raises(ExecutionFailure) as failure:
                await provider.wait_fetch_available(budget)
            assert failure.value.reason == "rate_limit_wait_timeout"
            assert budget == SelectionBudget(0, 5)
            # A recheck with no time left must not arm another timer.
            with pytest.raises(ExecutionFailure) as exhausted:
                await provider.wait_fetch_available(budget)
            assert exhausted.value.reason == "rate_limit_wait_timeout"
            _check_calls(commands)
        else:
            waiting = group.create_task(provider.wait_fetch_available(budget))
            while not clock.sleepers:
                await asyncio.sleep(0)
            assert list(clock.sleepers.values()) == [5]
            await clock.advance_to(release_at)
            await held.release()
            await waiting
            ticket = await provider.try_reserve_fetch()
            assert ticket is not None
            url = normalize_url("https://example.test")
            assert (await provider.fetch_reserved(url, ticket, budget)).raw_content == "body"
            assert budget == SelectionBudget(5 - release_at, release_at)
            _check_calls(commands, ("B", FETCH))
    assert not clock.sleepers and asyncio.all_tasks() == baseline
    assert first.capacity.in_use == second.capacity.in_use == 0


async def test_each_cli_has_its_full_timeout_after_the_last_permit_wait(
    commands: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock()
    provider = _timed_fetch(commands, clock)
    first, second = provider._runner._pool._members
    ticket = await provider.try_reserve_fetch()
    assert ticket is not None
    first.adapter.rate.defer_until(5)
    budget = SelectionBudget(5)
    for marker in ("hold-A", "fail-A", "hold-B"):
        (commands / marker).touch()

    loop = asyncio.get_running_loop()
    permit, create, timeout_at = RateGate.permit, asyncio.create_subprocess_exec, asyncio.timeout_at
    permits: list[float] = []
    starts: list[float] = []
    deadlines: list[float] = []

    async def acquire(gate: RateGate, **kwargs: Any) -> float:
        waited = await permit(gate, **kwargs)
        permits.append(loop.time())
        return waited

    async def spawn(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        starts.append(loop.time())
        return await create(*args, **kwargs)

    def timeout(when: float) -> asyncio.Timeout:
        deadlines.append(when)
        return timeout_at(when)

    monkeypatch.setattr(RateGate, "permit", acquire)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(asyncio, "timeout_at", timeout)
    url = normalize_url("https://example.test")
    async with asyncio.timeout(8), asyncio.TaskGroup() as group:
        result = group.create_task(provider.fetch_reserved(url, ticket, budget))
        await _wake_at(clock, 5)
        # Each CLI outlives the entire wait allowance on the selection clock.
        for index, finish in enumerate((11, 19), 1):
            event = await wait_for_cli_start(commands, index)
            await clock.advance_to(finish)
            assert budget == SelectionBudget(0, 5) and not result.done()
            (commands / str(event.pid)).touch()

    assert result.result().raw_content == "body"
    assert budget == SelectionBudget(0, 5) and not clock.sleepers
    assert second.capacity is not None and second.capacity.in_use == 0
    _check_calls(commands, ("A", FETCH), ("B", FETCH))
    # The hard deadline is based on the instant between permit and spawn, even for B.
    for ready, start, deadline, limit in zip(permits, starts, deadlines, (16, 22), strict=True):
        assert ready + limit <= deadline <= start + limit


async def test_search_fallback_wait_excludes_failed_cli_runtime(commands: Path) -> None:
    clock = ManualClock()
    runner = _timed_fetch(commands, clock)._runner
    first, second = runner._pool._members
    first.adapter.rate.defer_until(3)
    second.adapter.rate.defer_until(30)
    (commands / "fail-A").touch()
    (commands / "hold-A").touch()

    async def drive() -> None:
        await _wake_at(clock, 3)
        event = await wait_for_cli_start(commands, 1)
        await clock.advance_to(9)
        (commands / str(event.pid)).touch()
        # The original five seconds included three of waiting, but none of A's six.
        await _wake_at(clock, 11)

    baseline = asyncio.all_tasks()
    async with asyncio.timeout(8), asyncio.TaskGroup() as group:
        group.create_task(drive())
        with pytest.raises(ExecutionFailure) as failure:
            await runner("papers", [])
    assert failure.value.reason == "nonzero_exit"
    assert first.capacity is not None and first.capacity.in_use == 0
    assert not clock.sleepers and asyncio.all_tasks() == baseline
    _check_calls(commands, ("A", ACADEMIC))


async def test_cancel_between_members_finishes_cleanup_without_starting_b(
    commands: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (commands / "fail-A").touch()
    draining, release = asyncio.Event(), asyncio.Event()
    wait = asyncio.subprocess.Process.wait
    processes: list[asyncio.subprocess.Process] = []

    async def pause_reap(process: asyncio.subprocess.Process) -> int:
        if process in processes and process.returncode == 1:
            # The CLI exited unsuccessfully. Hold the final reap during pipe cleanup.
            draining.set()
            await release.wait()
        else:
            processes.append(process)
        return await wait(process)

    monkeypatch.setattr(asyncio.subprocess.Process, "wait", pause_reap)
    async with _runtime(commands) as runtime:
        first, second = _gates(runtime)
        baseline = asyncio.all_tasks()
        async with asyncio.TaskGroup() as group:
            task = group.create_task(_runner(runtime)(None, []))
            try:
                await draining.wait()
                task.cancel("stop before fallback")
                await asyncio.sleep(0)
                assert not task.done() and first.in_use == 1 and second.in_use == 0
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError, match="stop before fallback"):
                await task
        _check_calls(commands, ("A", WEB))
        assert_pipes_drained(processes)
        assert second.max_observed_in_use == 0 and asyncio.all_tasks() == baseline


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("missing", "spawn_failure"),
        ("denied", "spawn_failure"),
        ("e2big", "argument_limit"),
        ("nonzero", "nonzero_exit"),
        ("status", "terminal_status_failure"),
        ("corrupt", "invalid_json"),
        ("blank", "empty_response"),
        ("oversize", "output_limit"),
        ("hang", "timeout"),
    ],
)
async def test_execution_failure_switches_once_and_next_request_can_reuse_a(
    commands: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fault: str,
    reason: str,
) -> None:
    caplog.set_level(logging.DEBUG, logger=adapter.__name__)
    create = asyncio.create_subprocess_exec
    attempts: list[str] = []
    processes: list[asyncio.subprocess.Process] = []
    async with _runtime(commands, "fill_first") as runtime:
        first, second = _gates(runtime)
        runner = _runner(runtime)
        entry = commands / "A"
        saved = entry.rename(commands / "original")
        if fault == "denied":
            entry.touch()  # Exists but has no execute bit.
        elif fault not in {"missing", "e2big"}:
            bodies = {
                "nonzero": "sys.exit(7)",
                "status": 'print(\'{"status":"ERROR","error":{"message":"429 Retry-After: 60"}}\')',
                "corrupt": 'print("{")',
                "blank": 'print(\'{"status":"SUCCESS","response":" "} \')',
                "oversize": 'print("x" * (256 * 1024 + 1), file=sys.stderr)',
                "hang": "time.sleep(10)",
            }
            write_fake_cli(commands, bodies[fault], name="A")

        async def observe(command: str, *args: str, **kwargs: Any) -> asyncio.subprocess.Process:
            name = Path(command).name
            attempts.append(name)
            if name == "B":
                assert first.in_use == 0 and second.in_use == 1
                if processes:
                    assert_pipes_drained(processes)
            elif fault == "e2big" and len(attempts) == 1:
                raise OSError(errno.E2BIG, "argument list too long")
            process = await create(command, *args, **kwargs)
            processes.append(process)
            return process

        if fault == "hang":
            timeout_at = asyncio.timeout_at

            def shorten_first(when: float) -> asyncio.Timeout:
                if attempts == ["A"]:
                    when = asyncio.get_running_loop().time() + 0.2
                return timeout_at(when)

            monkeypatch.setattr(asyncio, "timeout_at", shorten_first)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", observe)
        baseline = asyncio.all_tasks()
        assert await runner(None, []) == web_markdown()
        assert attempts == ["A", "B"]
        saved.replace(entry)
        assert await runner(None, []) == web_markdown()
        assert attempts == ["A", "B", "A"]
        assert asyncio.all_tasks() == baseline
        for process in processes:
            assert_pipes_drained([process])
        outcomes = [
            vars(record)["gateway_fields"]["reason"]
            for record in caplog.records
            if getattr(record, "gateway_event", None) == "agent_process_diagnostic"
        ]
        assert outcomes == [reason, "success", "success"]


@pytest.mark.parametrize("members", [("A",), ("A", "B")])
async def test_all_members_fail_once_and_next_request_starts_fresh(
    commands: Path, members: tuple[str, ...]
) -> None:
    for name in members:
        (commands / f"fail-{name}").touch()
    calls = [(name, FETCH) for name in members]
    async with _runtime(commands, single=len(members) == 1) as runtime:
        with pytest.raises(ExecutionFailure) as failed:
            await _call(runtime, FETCH)
        assert failed.value.reason == "nonzero_exit"
        _check_calls(commands, *calls)
        (commands / "fail-A").unlink()
        await _call(runtime, FETCH)
        _check_calls(commands, *calls, ("A", FETCH))


@pytest.mark.parametrize(
    ("key", "text", "error"),
    [
        (WEB, "malformed", ExecutionFailure),
        (FETCH, "malformed", ParserFailure),
        (FETCH, "## Unavailable", FetchUnavailable),
    ],
)
async def test_successful_terminal_result_ends_selection_before_business_validation(
    commands: Path, key: InstanceKey, text: str, error: type[Exception]
) -> None:
    write_recording_cli(commands, "A", {"": text, "reader": text}, ("ASG_TEST_A",))
    async with _runtime(commands) as runtime:
        with pytest.raises(error):
            await _call(runtime, key)
        _check_calls(commands, ("A", key))


@pytest.mark.parametrize("stage", ["capacity", "reserved", "permit"])
async def test_cancel_before_launch_releases_only_owned_slots_and_waiters(
    commands: Path, stage: str
) -> None:
    clock = ManualClock()
    provider = _timed_fetch(commands, clock)
    first, second = provider._runner._pool._members
    assert first.capacity is not None and second.capacity is not None
    url = normalize_url("https://example.test")
    baseline = asyncio.all_tasks()
    async with asyncio.timeout(5), AsyncExitStack() as held, asyncio.TaskGroup() as group:
        if stage == "capacity":
            for gate in (first.capacity, second.capacity, second.capacity):
                await held.enter_async_context(gate.lease())
            task = group.create_task(provider.fetch(url))
        else:
            ticket = await provider.try_reserve_fetch()
            assert ticket is not None and first.capacity.in_use == 1
            if stage == "permit":
                first.adapter.rate.defer_until(3)
            task = group.create_task(provider.fetch_reserved(url, ticket, SelectionBudget(5)))
        if stage == "reserved":
            # Let the runner take ownership and reach the pool's first cancellation point.
            await asyncio.sleep(0)
            assert not clock.sleepers
        else:
            while not clock.sleepers:
                await asyncio.sleep(0)
            assert list(clock.sleepers.values()) == [5 if stage == "capacity" else 3]
        task.cancel(stage)
        with pytest.raises(asyncio.CancelledError, match=stage):
            await task
        if stage == "capacity":
            assert first.capacity.in_use == 1 and second.capacity.in_use == 2
        assert first.adapter.rate.next_available_in_seconds() == (3 if stage == "permit" else 0)
        assert second.adapter.rate.next_available_in_seconds() == 0
    assert first.capacity.in_use == second.capacity.in_use == 0
    assert not clock.sleepers and asyncio.all_tasks() == baseline
    _check_calls(commands)
