"""Exercise Agent credential selection through real offline CLI launches."""

import asyncio
import json
import tomllib
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from pathlib import Path
from uuid import uuid4

import pytest

from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.config.resolve import resolve_config
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest
from agent_search_gateway.credentials.rate_limit import RateGate, ResolvedRatePolicy
from agent_search_gateway.errors import ExecutionFailure
from agent_search_gateway.providers.agent.runner import AntigravityRunner
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.url_normalization import normalize_url
from tests.support.agent_cli import (
    read_cli_events,
    wait_for_cli_start,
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
    commands: Path, strategy: str = "round_robin", *, rate_limits: bool = False
) -> AsyncIterator[Runtime]:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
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
        assert [gate.in_use for gate in _gates(runtime)] == [0, 0]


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
