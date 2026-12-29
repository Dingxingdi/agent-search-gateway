"""Real POSIX process lifetime tests; no credentials or network."""

import asyncio
import logging
import os
import signal
from contextlib import suppress
from functools import partial
from io import StringIO
from pathlib import Path
from typing import Any

import pytest

from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.credentials.rate_limit import (
    RateGate,
    ResolvedRatePolicy,
    ResolvedRateWindow,
)
from agent_search_gateway.errors import ErrorCode, ExecutionFailure
from agent_search_gateway.observability import agent_model_context, configure_debug_logging
from agent_search_gateway.providers.agent import antigravity_cli as adapter
from agent_search_gateway.providers.agent.runner import AgentLaunch, AntigravityRunner
from tests.support.agent_cli import force_cleanup, process_is_alive, wait_for_json, write_fake_cli
from tests.support.controlled import ManualClock


async def test_agent_rejects_unsafe_model_before_capacity_or_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("unsafe model reached subprocess launch")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    gate = CapacityGate(1)
    with pytest.raises(ExecutionFailure) as caught:
        await adapter.run_antigravity(
            " --PRIVATE",
            [],
            provider_name="agy",
            command="unused",
            timeout_seconds=1,
            pass_env=(),
            quota=gate,
        )
    assert "PRIVATE" not in repr(caught.value)
    assert gate.max_observed_in_use == 0


async def test_private_agent_success_preserves_only_application_output(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    command = write_fake_cli(
        tmp_path, 'print(json.dumps({"status": "SUCCESS", "response": sys.argv[-1]}))'
    )
    caplog.set_level(logging.DEBUG, logger=adapter.__name__)
    with agent_model_context(supplied=True):
        result = await adapter.run_antigravity(
            "PRIVATE_MODEL",
            [],
            provider_name="agy",
            command=str(command),
            timeout_seconds=1,
            pass_env=(),
            quota=None,
        )
    assert result == "PRIVATE_MODEL"
    records = [record for record in caplog.records if record.name == adapter.__name__]
    assert "PRIVATE_MODEL" not in repr([record.__dict__ for record in records])
    [diagnostic] = records
    assert getattr(diagnostic, "gateway_event", None) == "agent_process_diagnostic"
    fields = getattr(diagnostic, "gateway_fields", {})
    assert fields["reason"] == "success" and fields["exit_code"] == 0


@pytest.mark.parametrize("reason", ["spawn_failure", "invalid_json", "terminal_status_failure"])
async def test_private_agent_failures_exclude_payload_and_exception_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    marker = "PRIVATE_MODEL"
    command = write_fake_cli(
        tmp_path,
        """
        model = sys.argv[-1]
        print(json.dumps({"status": model, "error": {"message": model}}))
        """
        if reason == "terminal_status_failure"
        else "print(sys.argv[-1])",
    )

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("private invocation prepared a preview")

    async def fail_spawn(*args: str, **kwargs: object) -> None:
        raise OSError(args[-1])

    monkeypatch.setattr(adapter, "make_input_preview_projector", forbidden)
    monkeypatch.setattr(adapter, "log_upstream_body_preview", forbidden)
    if reason == "spawn_failure":
        monkeypatch.setattr(asyncio, "create_subprocess_exec", fail_spawn)
    with agent_model_context(supplied=True), pytest.raises(ExecutionFailure) as caught:
        await adapter.run_antigravity(
            marker,
            [],
            provider_name="agy",
            command=str(command),
            timeout_seconds=1,
            pass_env=(),
            quota=CapacityGate(1),
        )
    failure = caught.value
    assert failure.reason == reason
    assert failure.__cause__ is failure.__context__ is None
    assert marker not in repr(failure) + repr(vars(failure))
    if reason == "terminal_status_failure":
        assert failure.diagnostics["category"] == "provider_response"
        assert failure.diagnostics["exit_code"] == 0


@pytest.mark.parametrize("limit", [None, 1])
async def test_agent_without_limits_starts_independent_invocations(
    monkeypatch: pytest.MonkeyPatch, limit: int | None
) -> None:
    gate = CapacityGate(limit) if limit is not None else None
    started = {"a": asyncio.Event(), "b": asyncio.Event()}
    release = asyncio.Event()

    async def spawn(*argv: str, **kwargs: object) -> asyncio.subprocess.Process:
        started[argv[-1]].set()
        await release.wait()
        raise FileNotFoundError

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    run = partial(
        adapter.run_antigravity,
        provider_name="alias",
        command="fake",
        timeout_seconds=10,
        pass_env=(),
        quota=gate,
    )
    tasks = [asyncio.create_task(run("a", [])), asyncio.create_task(run("b", []))]
    try:
        async with asyncio.timeout(2):
            await started["a"].wait()
            if gate is None:
                await started["b"].wait()
            else:
                assert gate.in_use == 1 and not started["b"].is_set()
    finally:
        release.set()
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
    assert all(
        isinstance(exc, ExecutionFailure) and exc.reason == "spawn_failure" for exc in outcomes
    )
    assert started["b"].is_set()
    if gate is not None:
        assert gate.in_use == 0


@pytest.mark.parametrize(
    ("policy", "expected"),
    [
        (ResolvedRatePolicy(windows=(ResolvedRateWindow(2, 10),)), [0, 0, 10]),
        (ResolvedRatePolicy(min_interval_seconds=3), [0, 3, 6]),
    ],
)
async def test_agent_rate_counts_invocation_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: ResolvedRatePolicy, expected: list[int]
) -> None:
    clock = ManualClock()

    async def advance(seconds: float) -> None:
        await clock.advance_to(clock.now + seconds)

    rate = RateGate(policy, monotonic=clock.monotonic, sleep=advance)
    starts: list[float] = []
    original = asyncio.create_subprocess_exec

    async def spawn(*argv: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        starts.append(clock.now)
        return await original(*argv, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    command = write_fake_cli(tmp_path, 'print(json.dumps({"status":"SUCCESS","response":"ok"}))')
    run = partial(
        adapter.run_antigravity,
        provider_name="alias",
        command=str(command),
        timeout_seconds=1,
        pass_env=(),
        quota=None,
        acquire_rate_permit=partial(rate.permit, timeout_seconds=10),
    )
    with pytest.raises(ExecutionFailure) as rejected:
        await run(None, [{"role": "user", "content": "bad\0argument"}])
    assert rejected.value.reason == "input_budget_unfit"
    assert rate.next_available_in_seconds() == 0 and not starts
    for model in ("a", "b", "a"):
        assert await run(model, []) == "ok"
    assert starts == expected


async def test_busy_event_loop_preserves_spacing_between_concurrent_cli_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock()
    starts: list[float] = []

    async def advance(seconds: float) -> None:
        clock.now += seconds

    def busy_callback() -> None:
        clock.now += 0.75

    async def spawn(*argv: str, **kwargs: object) -> asyncio.subprocess.Process:
        starts.append(clock.now)
        raise FileNotFoundError

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    rate = RateGate(
        ResolvedRatePolicy(min_interval_seconds=0.5), monotonic=clock.monotonic, sleep=advance
    )
    run = partial(
        adapter.run_antigravity,
        provider_name="alias",
        command="fake",
        timeout_seconds=1,
        pass_env=(),
        quota=None,
        acquire_rate_permit=partial(rate.permit, timeout_seconds=10),
    )
    first = asyncio.create_task(run("a", []))
    asyncio.get_running_loop().call_soon(busy_callback)
    second = asyncio.create_task(run("b", []))
    outcomes = await asyncio.gather(first, second, return_exceptions=True)

    assert all(
        isinstance(exc, ExecutionFailure) and exc.reason == "spawn_failure" for exc in outcomes
    )
    assert starts == [0.75, 1.25]


async def test_agent_rate_wait_timeout_releases_capacity_without_spawn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock()
    capacity = CapacityGate(1)

    async def advance(seconds: float) -> None:
        assert capacity.in_use == 1
        await clock.advance_to(clock.now + seconds)

    rate = RateGate(
        ResolvedRatePolicy(min_interval_seconds=10), monotonic=clock.monotonic, sleep=advance
    )
    await rate.permit(timeout_seconds=1)

    async def forbidden(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        pytest.fail("rate wait expired before spawn")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    with pytest.raises(ExecutionFailure) as caught:
        await adapter.run_antigravity(
            None,
            [],
            provider_name="alias",
            command="fake",
            timeout_seconds=20,
            pass_env=(),
            quota=capacity,
            acquire_rate_permit=partial(rate.permit, timeout_seconds=2),
        )
    assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    assert caught.value.reason == "rate_limit_wait_timeout"
    assert clock.now == 2 and capacity.in_use == 0
    assert rate.next_available_in_seconds() == 8


async def test_cancel_when_agent_rate_wait_wakes_keeps_the_permit_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock()
    asleep = asyncio.Event()
    wake: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    async def sleep(seconds: float) -> None:
        asleep.set()
        await wake

    async def forbidden(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        pytest.fail("cancelled rate wait must not launch the CLI")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    rate = RateGate(
        ResolvedRatePolicy(min_interval_seconds=1), monotonic=clock.monotonic, sleep=sleep
    )
    await rate.permit(timeout_seconds=0)
    task = asyncio.create_task(
        adapter.run_antigravity(
            None,
            [],
            provider_name="alias",
            command="fake",
            timeout_seconds=1,
            pass_env=(),
            quota=None,
            acquire_rate_permit=partial(rate.permit, timeout_seconds=5),
        )
    )
    await asleep.wait()
    clock.now = 1
    wake.set_result(None)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert rate.next_available_in_seconds() == 0


async def test_repeated_cancellation_during_agent_rate_wait_releases_capacity() -> None:
    waiting = asyncio.Event()

    async def sleep(seconds: float) -> None:
        waiting.set()
        await asyncio.Event().wait()

    capacity = CapacityGate(1)
    rate = RateGate(ResolvedRatePolicy(min_interval_seconds=10), sleep=sleep)
    await rate.permit(timeout_seconds=10)
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        task = group.create_task(
            adapter.run_antigravity(
                None,
                [],
                provider_name="alias",
                command="unused",
                timeout_seconds=10,
                pass_env=(),
                quota=capacity,
                acquire_rate_permit=partial(rate.permit, timeout_seconds=10),
            )
        )
        await waiting.wait()
        # Force the second cancellation to land while the real lease is being returned.
        async with capacity._condition:
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
        with pytest.raises(asyncio.CancelledError):
            await task
    assert capacity.in_use == 0


def track_processes(monkeypatch: pytest.MonkeyPatch) -> list[asyncio.subprocess.Process]:
    processes: list[asyncio.subprocess.Process] = []
    spawn = asyncio.create_subprocess_exec

    async def observe(*argv: str, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await spawn(*argv, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", observe)
    return processes


def assert_pipes_drained(processes: list[asyncio.subprocess.Process]) -> None:
    (process,) = processes
    assert process.returncode is not None
    assert process.stdout is not None and process.stdout.at_eof()
    assert process.stderr is not None and process.stderr.at_eof()


async def test_uncertain_cleanup_stops_fallback_after_terminal_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = write_fake_cli(tmp_path, "sys.exit(7)", name="first")
    second = write_fake_cli(tmp_path, "sys.exit(8)", name="second")
    gate = CapacityGate(1)
    pool = CredentialPool(
        "agent", "agy", [CredentialMember(first, gate), CredentialMember(second, gate)]
    )
    processes = track_processes(monkeypatch)
    cleanup = adapter._cleanup_process
    confirmed = False

    async def uncertain_cleanup(*args: Any) -> str:
        nonlocal confirmed
        confirmed = await cleanup(*args) is None
        return "execution_failure"

    monkeypatch.setattr(adapter, "_cleanup_process", uncertain_cleanup)

    async def launch(command: Path) -> str:
        return await adapter.run_antigravity(
            None,
            [],
            provider_name="agy",
            command=str(command),
            timeout_seconds=2,
            pass_env=(),
            quota=None,
        )

    with pytest.raises(adapter.AgentCleanupError) as caught:
        await pool.invoke(launch)
    assert [process.returncode for process in processes] == [7]
    assert confirmed
    assert_pipes_drained(processes)
    assert gate.in_use == 0
    assert not isinstance(caught.value, ExecutionFailure)
    assert caught.value.failure.reason == "nonzero_exit"
    assert caught.value.failure.diagnostics["exit_code"] == 7


def hanging_cli(
    directory: Path,
    *,
    ignore_term: bool = False,
    leader_exit: bool = False,
    hold_pipes: bool = True,
    detached_child: bool = False,
    terminal: str | None = None,
    model_reply: tuple[str, str] | None = None,
) -> tuple[Path, Path]:
    ready = directory / "ready.json"
    child_ready = directory / "child-ready"
    child_code = (
        "import os, signal, time; from pathlib import Path; "
        + ("signal.signal(signal.SIGTERM, signal.SIG_IGN); " if ignore_term else "")
        + f"Path({str(child_ready)!r}).write_text('ready'); time.sleep(60)"
    )
    streams = "" if hold_pipes else ", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL"
    command = write_fake_cli(
        directory,
        f"""
        reply = {model_reply!r}
        if reply and sys.argv[7:] == ["--model", reply[0]]:
            print(json.dumps({{"status": "SUCCESS", "response": reply[1]}}))
            sys.exit(0)
        child = subprocess.Popen(
            [sys.executable, "-c", {child_code!r}], start_new_session={detached_child!r}{streams})
        while not Path({str(child_ready)!r}).exists():
            time.sleep(0.005)
        state = {{"pid": os.getpid(), "children": [child.pid], "cwd": os.getcwd()}}
        target = Path({str(ready)!r})
        pending = target.with_suffix(".tmp")
        pending.write_text(json.dumps(state))
        if {ignore_term!r}:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        pending.replace(target)
        if {terminal!r} is not None:
            print({terminal!r}, flush=True)
        if {terminal!r} == "nonzero":
            print(json.dumps(sys.argv))
            print(os.environ.get("AGENT_TEST_ENV"), file=sys.stderr)
        if {leader_exit!r}:
            sys.exit(1 if {terminal!r} == "nonzero" else 0)
        time.sleep(60)
    """,
    )
    return command, ready


def assert_clean(state: dict[str, object], gate: CapacityGate) -> None:
    pid, children, directory = state["pid"], state["children"], state["cwd"]
    assert isinstance(pid, int) and isinstance(children, list) and isinstance(directory, str)
    assert not process_is_alive(pid)
    assert all(not process_is_alive(child) for child in children)
    with pytest.raises(ChildProcessError):
        os.waitpid(pid, os.WNOHANG)
    assert not Path(directory).exists()
    assert gate.in_use == 0


async def test_cancellation_cleans_grandchildren_in_the_owned_process_group(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(adapter, "_TERMINATE_GRACE_SECONDS", 0.05)
    family = tmp_path / "family.json"
    ready = tmp_path / "ready.json"
    grandchild_code = (
        "import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(60)"
    )
    child = write_fake_cli(
        tmp_path,
        f"""
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        grandchild = subprocess.Popen([sys.executable, "-c", {grandchild_code!r}])
        target = Path({str(family)!r})
        pending = target.with_suffix(".tmp")
        pending.write_text(json.dumps([os.getpid(), grandchild.pid]))
        pending.replace(target)
        time.sleep(60)
    """,
        name="child",
    )
    command = write_fake_cli(
        tmp_path,
        f"""
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        child = subprocess.Popen([{str(child)!r}])
        while not Path({str(family)!r}).exists():
            time.sleep(0.005)
        children = json.loads(Path({str(family)!r}).read_text())
        Path({str(ready)!r}).write_text(json.dumps(
            {{"pid": os.getpid(), "children": children, "cwd": os.getcwd()}}))
        time.sleep(60)
    """,
    )
    gate = CapacityGate(1)
    task = asyncio.create_task(
        adapter.run_antigravity(
            None,
            [],
            provider_name="agy",
            command=str(command),
            timeout_seconds=10,
            pass_env=(),
            quota=gate,
        )
    )
    state = await wait_for_json(ready)
    try:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        children = state["children"]
        assert isinstance(children, list) and len(children) == 2
        assert_clean(state, gate)
    finally:
        force_cleanup(state)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize(
    "payload",
    [
        '{"status":"SUCCESS","response":"safe-before-timeout"}',
        '{"token":"PRIVATE fragment unfinished',
        '{"cookie":"PRIVATE fragment unfinished',
    ],
)
async def test_agent_timeout_previews_captured_stdout_after_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payload: str,
) -> None:
    monkeypatch.setattr(adapter, "_HARD_TIMEOUT_MARGIN_SECONDS", 0.05)
    monkeypatch.setattr(adapter, "_TERMINATE_GRACE_SECONDS", 0.05)
    command, ready = hanging_cli(tmp_path, terminal=payload)
    gate = CapacityGate(1)
    stream = StringIO()
    session = configure_debug_logging(tmp_path / "debug.log", stderr=stream)
    try:
        with pytest.raises(ExecutionFailure) as caught:
            await adapter.run_antigravity(
                None,
                [],
                provider_name="agy",
                command=str(command),
                timeout_seconds=0.3,
                pass_env=(),
                quota=gate,
            )
        state = await wait_for_json(ready)
        try:
            assert caught.value.reason == "timeout"
            assert_clean(state, gate)
            previews = [
                line
                for line in stream.getvalue().splitlines()
                if "event=upstream_body_preview" in line
            ]
            assert len(previews) == 1
            if "PRIVATE" in payload:
                assert "response_body_preview=null" in previews[0]
                assert "PRIVATE" not in stream.getvalue() + (tmp_path / "debug.log").read_text()
            else:
                assert "safe-before-timeout" in previews[0]
            assert f"response_body_bytes={len(payload.encode()) + 1}" in previews[0]
            assert "response_preview_truncated=true" in previews[0]
        finally:
            force_cleanup(state)
    finally:
        session.close()


async def test_stdout_limit_preview_counts_all_observed_bytes_but_only_shows_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = b'{"status":"SUCCESS","response":"captured text"}'
    output = captured + b"outside capture"
    monkeypatch.setattr(adapter, "_STDOUT_LIMIT_BYTES", len(captured))
    command = write_fake_cli(tmp_path, f"sys.stdout.buffer.write({output!r})")
    stream = StringIO()
    session = configure_debug_logging(tmp_path / "stdout.log", stderr=stream)
    try:
        with pytest.raises(ExecutionFailure) as caught:
            await adapter.run_antigravity(
                None,
                [],
                provider_name="agy",
                command=str(command),
                timeout_seconds=2,
                pass_env=(),
                quota=CapacityGate(1),
            )
    finally:
        session.close()
    assert caught.value.reason == "output_limit"
    observed = caught.value.diagnostics["stdout_bytes"]
    assert observed == len(output)
    [preview] = [
        line for line in stream.getvalue().splitlines() if "event=upstream_body_preview" in line
    ]
    assert f"response_body_bytes={observed} " in preview
    assert "captured text" in preview
    assert "outside capture" not in preview
    assert "response_preview_truncated=true" in preview


async def test_agent_stdout_arriving_during_cleanup_stays_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(adapter, "_STDERR_LIMIT_BYTES", 8)
    envelope = '{"status":"SUCCESS","response":"late stdout"}'
    command = write_fake_cli(
        tmp_path,
        f"""
        def on_term(*_args):
            print({envelope!r}, flush=True)
            sys.exit(0)
        signal.signal(signal.SIGTERM, on_term)
        sys.stderr.write("PRIVATE_STDERR")
        sys.stderr.flush()
        time.sleep(60)
        """,
    )
    stream = StringIO()
    session = configure_debug_logging(tmp_path / "late.log", stderr=stream)
    try:
        with pytest.raises(ExecutionFailure) as caught:
            await adapter.run_antigravity(
                None,
                [],
                provider_name="agy",
                command=str(command),
                timeout_seconds=2,
                pass_env=(),
                quota=CapacityGate(1),
            )
    finally:
        session.close()
    assert caught.value.reason == "output_limit"
    [preview] = [
        line for line in stream.getvalue().splitlines() if "event=upstream_body_preview" in line
    ]
    assert "late stdout" in preview
    assert f"response_body_bytes={len(envelope.encode()) + 1}" in preview
    assert "response_preview_truncated=true" in preview
    assert "PRIVATE_STDERR" not in stream.getvalue()


@pytest.mark.parametrize("ignore_term", [False, True])
async def test_timeout_terminates_process_group_before_releasing_quota(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ignore_term: bool,
) -> None:
    monkeypatch.setattr(adapter, "_HARD_TIMEOUT_MARGIN_SECONDS", 0.05, raising=False)
    monkeypatch.setattr(adapter, "_TERMINATE_GRACE_SECONDS", 0.05, raising=False)
    command, ready = hanging_cli(tmp_path, ignore_term=ignore_term)
    processes = track_processes(monkeypatch)
    gate = CapacityGate(1)
    task = asyncio.create_task(
        adapter.run_antigravity(
            None,
            [],
            provider_name="agy",
            command=str(command),
            timeout_seconds=0.3,
            pass_env=(),
            quota=gate,
        )
    )
    state = await wait_for_json(ready)
    try:
        with pytest.raises(ExecutionFailure) as caught:
            await asyncio.wait_for(task, 2)
        assert caught.value.reason == "timeout"
        assert_clean(state, gate)
        assert_pipes_drained(processes)
        async with gate.lease():
            assert gate.in_use == 1
    finally:
        force_cleanup(state)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("cancel_twice", [False, True])
async def test_cancellation_previews_captured_stdout_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cancel_twice: bool,
) -> None:
    monkeypatch.setattr(adapter, "_TERMINATE_GRACE_SECONDS", 0.10)
    envelope = '{"status":"SUCCESS","response":"public before cancel"}'
    observed = asyncio.Event()
    original_read = asyncio.StreamReader.read

    async def observe_read(reader: asyncio.StreamReader, n: int = -1) -> bytes:
        chunk = await original_read(reader, n)
        if envelope.encode() in chunk:
            observed.set()
        return chunk

    monkeypatch.setattr(asyncio.StreamReader, "read", observe_read)
    ready = tmp_path / "ready.json"
    command = write_fake_cli(
        tmp_path,
        f"""
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        print({envelope!r}, flush=True)
        target = Path({str(ready)!r})
        pending = target.with_suffix(".tmp")
        pending.write_text(json.dumps({{"pid": os.getpid(), "children": [], "cwd": os.getcwd()}}))
        pending.replace(target)
        time.sleep(60)
        """,
    )
    gate = CapacityGate(1)
    stream = StringIO()
    session = configure_debug_logging(tmp_path / "cancel.log", stderr=stream)
    task = asyncio.create_task(
        adapter.run_antigravity(
            None,
            [],
            provider_name="agy",
            command=str(command),
            timeout_seconds=5,
            pass_env=(),
            quota=gate,
        )
    )
    try:
        state = await wait_for_json(ready)
        try:
            await asyncio.wait_for(observed.wait(), 2)
            task.cancel("first")
            if cancel_twice:
                await asyncio.sleep(0.02)
                assert "upstream_body_preview" not in stream.getvalue()
                task.cancel("second")
            with pytest.raises(asyncio.CancelledError):
                await task
            assert_clean(state, gate)
            [preview] = [
                line
                for line in stream.getvalue().splitlines()
                if "event=upstream_body_preview" in line
            ]
            assert "public before cancel" in preview
            assert f"response_body_bytes={len(envelope.encode()) + 1}" in preview
            assert "response_preview_truncated=true" in preview
        finally:
            force_cleanup(state)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        session.close()


@pytest.mark.parametrize("cleanup_raises", [False, True])
async def test_cancellation_and_second_cancel_wait_for_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    cleanup_raises: bool,
) -> None:
    monkeypatch.setattr(adapter, "_TERMINATE_GRACE_SECONDS", 0.1, raising=False)
    caplog.set_level(logging.DEBUG, logger=adapter.__name__)
    command, ready = hanging_cli(tmp_path, ignore_term=True)
    cleanup = adapter._cleanup_process
    cleaning = asyncio.Event()
    cleaned = False

    async def finish(*args: Any) -> None:
        nonlocal cleaned
        cleaning.set()
        cleaned = await cleanup(*args) is None
        if cleanup_raises:
            raise RuntimeError("CLEANUP_SENTINEL")

    monkeypatch.setattr(adapter, "_cleanup_process", finish)
    gate = CapacityGate(1)
    task = asyncio.create_task(
        adapter.run_antigravity(
            None,
            [],
            provider_name="agy",
            command=str(command),
            timeout_seconds=10,
            pass_env=(),
            quota=gate,
        )
    )
    state = await wait_for_json(ready)
    try:
        task.cancel("first")
        await asyncio.wait_for(cleaning.wait(), 1)
        assert gate.in_use == 1
        assert not any(
            getattr(record, "gateway_event", None) == "agent_process_diagnostic"
            for record in caplog.records
        )
        task.cancel("second")
        with pytest.raises(asyncio.CancelledError) as caught:
            await asyncio.wait_for(task, 2)
        assert caught.value.args == ("first",)
        assert cleaned
        assert_clean(state, gate)
        assert sum(
            getattr(record, "gateway_event", None) == "agent_cleanup_failed"
            for record in caplog.records
        ) == int(cleanup_raises)
        events = [
            record
            for record in caplog.records
            if getattr(record, "gateway_event", None) == "agent_process_diagnostic"
        ]
        assert len(events) == 1
        fields = getattr(events[0], "gateway_fields", {})
        assert fields["reason"] == fields["category"] == "cancelled"
        assert fields["provider"] == "agy" and fields["stage"] == "agent_process"
        assert fields["exit_code"] == -signal.SIGKILL
        assert fields["stdout_bytes"] == fields["stderr_bytes"] == 0
        assert "upstream_status" not in fields
        assert not hasattr(caught.value, "diagnostics")
        [preview] = [
            r
            for r in caplog.records
            if getattr(r, "gateway_event", None) == "upstream_body_preview"
        ]
        preview_fields = getattr(preview, "gateway_fields", {})
        assert preview_fields["response_body_preview"] is None
        assert preview_fields["response_body_bytes"] == 0
        assert preview_fields["response_preview_truncated"] is False
    finally:
        force_cleanup(state)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_cleanup_preserves_first_cancellation_after_repeated_requests() -> None:
    release = asyncio.Event()

    async def cleanup_work() -> str | None:
        await release.wait()
        return None

    cleanup = asyncio.create_task(cleanup_work())
    caller = asyncio.create_task(adapter._finish_cleanup(cleanup))
    await asyncio.sleep(0)
    caller.cancel("first-cancellation")
    await asyncio.sleep(0)
    caller.cancel("second-cancellation")
    await asyncio.sleep(0)

    assert not caller.done()
    assert not cleanup.done()
    release.set()
    with pytest.raises(asyncio.CancelledError) as caught:
        await asyncio.wait_for(caller, 1)

    assert caught.value.args == ("first-cancellation",)
    assert cleanup.done() and cleanup.result() is None


async def test_leader_exit_with_inherited_pipe_is_bounded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(adapter, "_HARD_TIMEOUT_MARGIN_SECONDS", 0.05, raising=False)
    monkeypatch.setattr(adapter, "_TERMINATE_GRACE_SECONDS", 0.05, raising=False)
    command, ready = hanging_cli(tmp_path, ignore_term=True, leader_exit=True)
    gate = CapacityGate(1)
    task = asyncio.create_task(
        adapter.run_antigravity(
            None,
            [],
            provider_name="agy",
            command=str(command),
            timeout_seconds=0.3,
            pass_env=(),
            quota=gate,
        )
    )
    state = await wait_for_json(ready)
    try:
        with pytest.raises(ExecutionFailure) as caught:
            await asyncio.wait_for(task, 2)
        assert caught.value.reason == "timeout"
        assert_clean(state, gate)
    finally:
        force_cleanup(state)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize(
    ("terminal", "reason"),
    [
        ('{"status":"SUCCESS","response":"ok"}', None),
        ('{"status":"ERROR","response":"private-payload"}', "terminal_status_failure"),
        ("bad-json", "invalid_json"),
        ("nonzero", "nonzero_exit"),
    ],
)
async def test_terminal_exit_cleans_remaining_descendants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    terminal: str,
    reason: str | None,
) -> None:
    monkeypatch.setattr(adapter, "_TERMINATE_GRACE_SECONDS", 0.05, raising=False)
    command, ready = hanging_cli(
        tmp_path,
        ignore_term=True,
        leader_exit=True,
        hold_pipes=False,
        terminal=terminal,
    )
    monkeypatch.setenv("AGENT_TEST_ENV", "PRIVATE_ENV")
    processes = track_processes(monkeypatch)
    gate = CapacityGate(1)
    task = asyncio.create_task(
        adapter.run_antigravity(
            "PRIVATE_MODEL",
            [{"role": "user", "content": "PRIVATE_QUERY"}],
            provider_name="agy",
            command=str(command),
            timeout_seconds=1,
            pass_env=("AGENT_TEST_ENV",),
            quota=gate,
        )
    )
    state = await wait_for_json(ready)
    try:
        if reason is None:
            assert await asyncio.wait_for(task, 2) == "ok"
        else:
            with pytest.raises(ExecutionFailure) as caught:
                await asyncio.wait_for(task, 2)
            assert caught.value.reason == reason
            failure = caught.value
            assert failure.__context__ is None and failure.__cause__ is None
            details = str(failure) + repr(failure) + repr(vars(failure))
            for marker in ("private-payload", "PRIVATE_", "--output-format", str(command)):
                assert marker not in details
        assert_pipes_drained(processes)
        # This orphan has no inherited pipes. killpg returns before SIGKILL is
        # necessarily delivered, and waitpid can only acknowledge the leader.
        children = state["children"]
        assert isinstance(children, list) and len(children) == 1
        async with asyncio.timeout(1):
            while process_is_alive(children[0]):
                await asyncio.sleep(0.005)
        assert_clean(state, gate)
    finally:
        force_cleanup(state)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("deny_group_probe", [False, True])
async def test_cancel_while_spawn_is_returning_keeps_process_handle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deny_group_probe: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(adapter, "_TERMINATE_GRACE_SECONDS", 0.05, raising=False)
    command, ready = hanging_cli(tmp_path, ignore_term=deny_group_probe)
    caplog.set_level(logging.DEBUG, logger=adapter.__name__)
    original = asyncio.create_subprocess_exec
    created, release = asyncio.Event(), asyncio.Event()

    async def held_spawn(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await original(*args, **kwargs)
        created.set()
        await release.wait()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", held_spawn)
    gate = CapacityGate(1)
    task = asyncio.create_task(
        adapter.run_antigravity(
            None,
            [],
            provider_name="agy",
            command=str(command),
            timeout_seconds=1,
            pass_env=(),
            quota=gate,
        )
    )
    state = await wait_for_json(ready)
    signals: list[int] = []
    original_killpg = os.killpg

    def denied_probe(pid: int, sig: int) -> None:
        if pid == state["pid"]:
            signals.append(sig)
            if sig == 0:
                raise PermissionError("process-group probe denied")
        original_killpg(pid, sig)

    if deny_group_probe:
        monkeypatch.setattr(os, "killpg", denied_probe)
    try:
        await created.wait()
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        assert_clean(state, gate)
        events = [
            record
            for record in caplog.records
            if getattr(record, "gateway_event", None) == "agent_process_diagnostic"
        ]
        assert len(events) == 1
        fields = getattr(events[0], "gateway_fields", {})
        assert fields["reason"] == "cancelled"
        assert fields.get("exit_code") == (-signal.SIGKILL if deny_group_probe else -signal.SIGTERM)
        assert "upstream_status" not in fields
        [preview] = [
            r
            for r in caplog.records
            if getattr(r, "gateway_event", None) == "upstream_body_preview"
        ]
        assert getattr(preview, "gateway_fields", {})["response_body_bytes"] == 0
        if deny_group_probe:
            assert 0 in signals
            assert signal.SIGTERM in signals
            assert signal.SIGKILL in signals
    finally:
        release.set()
        force_cleanup(state)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_cancel_queued_invocation_never_spawns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger=adapter.__name__)

    async def forbidden(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        pytest.fail("A cancelled quota waiter must not spawn")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    gate = CapacityGate(1)
    async with gate.lease():
        task = asyncio.create_task(
            adapter.run_antigravity(
                None,
                [],
                provider_name="agy",
                command="unused",
                timeout_seconds=1,
                pass_env=(),
                quota=gate,
            )
        )
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert gate.in_use == 1
    assert gate.in_use == 0
    assert not any(
        getattr(r, "gateway_event", None) == "upstream_body_preview" for r in caplog.records
    )


@pytest.mark.parametrize("exists", [False, True])
async def test_spawn_failure_is_safe_and_releases_capacity(tmp_path: Path, exists: bool) -> None:
    command = tmp_path / "private-executable"
    if exists:
        command.write_text("not executable")
    gate = CapacityGate(1)
    with pytest.raises(ExecutionFailure) as caught:
        await adapter.run_antigravity(
            None,
            [],
            provider_name="agy",
            command=str(command),
            timeout_seconds=1,
            pass_env=(),
            quota=gate,
        )
    assert caught.value.reason == "spawn_failure"
    assert str(command) not in str(caught.value)
    assert gate.in_use == 0


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
async def test_stdout_over_limit_fails_and_reaps_child(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stream: str,
) -> None:
    monkeypatch.setattr(adapter, "_HARD_TIMEOUT_MARGIN_SECONDS", 0.05)
    monkeypatch.setattr(adapter, "_TERMINATE_GRACE_SECONDS", 0.05)
    ready = tmp_path / "ready.json"
    command = write_fake_cli(
        tmp_path,
        f"""
        target = Path({str(ready)!r})
        pending = target.with_suffix(".tmp")
        pending.write_text(json.dumps({{"pid": os.getpid(), "children": [], "cwd": os.getcwd()}}))
        pending.replace(target)
        if {stream!r} == "stdout":
            print(json.dumps({{"status": "SUCCESS", "response": "partial"}}), flush=True)
        output = sys.stdout.buffer if {stream!r} == "stdout" else sys.stderr.buffer
        while True:
            output.write(b"x" * 65536)
            output.flush()
    """,
    )
    gate = CapacityGate(1)
    task = asyncio.create_task(
        adapter.run_antigravity(
            None,
            [],
            provider_name="agy",
            command=str(command),
            timeout_seconds=0.5,
            pass_env=(),
            quota=gate,
        )
    )
    state = await wait_for_json(ready)
    try:
        with pytest.raises(ExecutionFailure) as caught:
            await asyncio.wait_for(task, 3)
        assert caught.value.reason == "output_limit"
        assert_clean(state, gate)
    finally:
        force_cleanup(state)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize("excess", [0, 1])
async def test_output_limits_count_bytes_and_include_exact_boundary(
    tmp_path: Path,
    stream: str,
    excess: int,
) -> None:
    command = write_fake_cli(
        tmp_path,
        f"""
        payload = json.dumps({{"status": "SUCCESS", "response": "é"}}, ensure_ascii=False).encode()
        if {stream!r} == "stderr":
            sys.stderr.buffer.write(b"x" * (256 * 1024 + {excess}))
            sys.stderr.buffer.flush()
        else:
            payload += b" " * (4 * 1024 * 1024 + {excess} - len(payload))
        sys.stdout.buffer.write(payload)
        sys.stdout.buffer.flush()
    """,
    )
    operation = adapter.run_antigravity(
        None,
        [],
        provider_name="agy",
        command=str(command),
        timeout_seconds=2,
        pass_env=(),
        quota=CapacityGate(1),
    )
    async with asyncio.timeout(4):
        if excess:
            with pytest.raises(ExecutionFailure) as caught:
                await operation
            assert caught.value.reason == "output_limit"
        else:
            assert await operation == "é"


async def test_interleaved_pipes_are_drained_without_deadlock(tmp_path: Path) -> None:
    command = write_fake_cli(
        tmp_path,
        """
        payload = json.dumps({"status": "SUCCESS", "response": "done"}).encode()
        for _ in range(64):
            sys.stderr.buffer.write(b"x" * 4096)
            sys.stderr.buffer.flush()
            sys.stdout.buffer.write(b" " * 4096)
            sys.stdout.buffer.flush()
        sys.stdout.buffer.write(payload)
    """,
    )
    async with asyncio.timeout(4):
        assert (
            await adapter.run_antigravity(
                None,
                [],
                provider_name="agy",
                command=str(command),
                timeout_seconds=2,
                pass_env=(),
                quota=CapacityGate(1),
            )
            == "done"
        )


@pytest.mark.parametrize("outcome", ["cancel", "timeout"])
async def test_detached_descendant_cannot_hold_cleanup_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    monkeypatch.setattr(adapter, "_HARD_TIMEOUT_MARGIN_SECONDS", 0.05)
    monkeypatch.setattr(adapter, "_TERMINATE_GRACE_SECONDS", 0.05)
    monkeypatch.setattr(adapter, "_DRAIN_TIMEOUT_SECONDS", 0.05, raising=False)
    monkeypatch.setattr(adapter, "_REAP_TIMEOUT_SECONDS", 0.05, raising=False)
    command, ready = hanging_cli(tmp_path, detached_child=True)
    gate = CapacityGate(1)
    task = asyncio.create_task(
        adapter.run_antigravity(
            None,
            [],
            provider_name="agy",
            command=str(command),
            timeout_seconds=0.3 if outcome == "timeout" else 5,
            pass_env=(),
            quota=gate,
        )
    )
    state = await wait_for_json(ready)
    pid, children, directory = state["pid"], state["children"], state["cwd"]
    assert isinstance(pid, int) and isinstance(children, list) and isinstance(directory, str)
    try:
        if outcome == "cancel":
            task.cancel()
        # wait_for would cancel and then await this very cleanup, hiding a hang.
        done, _ = await asyncio.wait({task}, timeout=1.5)
        assert task in done, "detached pipe holder kept cleanup pending"
        if outcome == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(adapter.AgentCleanupError) as caught:
                await task
            assert caught.value.failure.reason == "timeout"
        assert not process_is_alive(pid)
        with pytest.raises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)
        assert all(process_is_alive(child) for child in children)
        assert not Path(directory).exists()
        assert gate.in_use == 0
    finally:
        # Escaped descendants are outside the adapter's owned process group.
        for child in children:
            with suppress(ProcessLookupError):
                os.killpg(child, signal.SIGKILL)
        force_cleanup(state)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize(
    ("outcome", "deny_pid_kill"),
    [
        ("cancel", False),
        ("cancel", True),
        ("timeout", False),
        ("success", False),
        ("failure", False),
    ],
)
async def test_signal_errors_keep_cleanup_bounded_and_preserve_outcome(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    outcome: str,
    deny_pid_kill: bool,
) -> None:
    monkeypatch.setattr(adapter, "_HARD_TIMEOUT_MARGIN_SECONDS", 0.05)
    monkeypatch.setattr(adapter, "_TERMINATE_GRACE_SECONDS", 0.05)
    monkeypatch.setattr(adapter, "_DRAIN_TIMEOUT_SECONDS", 0.05, raising=False)
    monkeypatch.setattr(adapter, "_REAP_TIMEOUT_SECONDS", 0.05, raising=False)
    caplog.set_level(logging.DEBUG, logger=adapter.__name__)
    terminal = outcome in {"success", "failure"}
    command, ready = hanging_cli(
        tmp_path,
        ignore_term=True,
        leader_exit=terminal,
        hold_pipes=not terminal,
        terminal=(
            '{"status":"SUCCESS","response":"ok"}'
            if outcome == "success"
            else '{"status":"ERROR","response":"private-payload"}'
        ),
    )
    original_spawn = asyncio.create_subprocess_exec
    original_read = adapter._read_stream
    original_killpg, original_kill = os.killpg, os.kill
    processes: list[asyncio.subprocess.Process] = []
    readers_finished: list[asyncio.StreamReader] = []
    signals: list[int] = []
    state: dict[str, object] = {}

    async def capture_spawn(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await original_spawn(*args, **kwargs)
        processes.append(process)
        return process

    async def capture_read(
        stream: asyncio.StreamReader,
        *,
        capture: bytearray | None,
        limit: int,
        counter: adapter._ByteCount,
    ) -> None:
        try:
            await original_read(stream, capture=capture, limit=limit, counter=counter)
        finally:
            readers_finished.append(stream)

    def denied_group_signal(pid: int, sig: int) -> None:
        signals.append(sig)
        raise PermissionError("private-os-error")

    def denied_leader_kill(pid: int, sig: int) -> None:
        if deny_pid_kill and pid == state.get("pid") and sig == signal.SIGKILL:
            raise PermissionError("private-os-error")
        original_kill(pid, sig)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture_spawn)
    monkeypatch.setattr(adapter, "_read_stream", capture_read)
    monkeypatch.setattr(os, "killpg", denied_group_signal)
    monkeypatch.setattr(os, "kill", denied_leader_kill)
    gate = CapacityGate(1)
    task = asyncio.create_task(
        adapter.run_antigravity(
            None,
            [],
            provider_name="agy",
            command=str(command),
            timeout_seconds=0.3 if outcome == "timeout" else 5,
            pass_env=(),
            quota=gate,
        )
    )
    state = await wait_for_json(ready)
    pid, directory = state["pid"], state["cwd"]
    assert isinstance(pid, int) and isinstance(directory, str)
    try:
        if outcome == "cancel":
            task.cancel()
        done, _ = await asyncio.wait({task}, timeout=1.5)
        assert task in done, "signalling failure left cleanup pending"
        if outcome == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(adapter.AgentCleanupError) as caught:
                await task
            expected = {
                "timeout": "timeout",
                "success": "execution_failure",
                "failure": "terminal_status_failure",
            }[outcome]
            assert caught.value.failure.reason == expected
            assert "private" not in str(caught.value)
        assert {0, signal.SIGTERM, signal.SIGKILL} <= set(signals)
        assert len(readers_finished) == 2
        process = processes[0]
        assert process.stdout is not None and process.stdout.at_eof()
        assert process.stderr is not None and process.stderr.at_eof()
        assert process_is_alive(pid) is deny_pid_kill
        assert gate.in_use == 0
        assert not Path(directory).exists()
        failures = [
            record
            for record in caplog.records
            if getattr(record, "gateway_event", None) == "agent_cleanup_failed"
        ]
        assert len(failures) == 1
        assert getattr(failures[0], "gateway_fields", {})["reason"] == "execution_failure"
        assert not failures[0].exc_info
        assert "private" not in repr(failures[0].__dict__)
    finally:
        with suppress(ProcessLookupError):
            original_killpg(pid, signal.SIGKILL)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        for process in processes:
            await asyncio.wait_for(process.wait(), 1)


@pytest.mark.parametrize("partial", ["", '{"pid":'])
async def test_wait_for_json_retries_incomplete_ready_file(tmp_path: Path, partial: str) -> None:
    ready = tmp_path / "ready.json"
    ready.write_text(partial)
    asyncio.get_running_loop().call_soon(ready.write_text, '{"pid": 42}')
    assert await wait_for_json(ready) == {"pid": 42}


@pytest.mark.parametrize("missing", [False, True])
async def test_wait_for_json_reports_persistent_error_at_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: bool
) -> None:
    import json

    ready = tmp_path / "ready.json"
    if not missing:
        ready.write_text("{")
    loop = asyncio.get_running_loop()
    real_time = loop.time
    clock = ManualClock()
    monkeypatch.setattr(loop, "time", lambda: real_time() + clock.now)
    loop.call_soon(setattr, clock, "now", 3.1)
    with pytest.raises(TimeoutError if missing else json.JSONDecodeError):
        await wait_for_json(ready)
    assert clock.now == 3.1


async def test_wait_for_json_rejects_non_object(tmp_path: Path) -> None:
    ready = tmp_path / "ready.json"
    ready.write_text("[]")
    with pytest.raises(AssertionError):
        await wait_for_json(ready)


@pytest.mark.parametrize("timeout_seconds", [3600, 7200])
@pytest.mark.parametrize("outcome", ["success", "timeout"])
async def test_long_configured_budget_controls_real_process_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    timeout_seconds: int,
    outcome: str,
) -> None:
    ready, release = tmp_path / "ready.json", tmp_path / "release"
    command = write_fake_cli(
        tmp_path,
        f"""
        Path({str(ready)!r}).write_text(json.dumps({{
            "pid": os.getpid(), "children": [], "cwd": os.getcwd(), "argv": sys.argv[1:],
        }}))
        while not Path({str(release)!r}).exists():
            time.sleep(0.005)
        print(json.dumps({{"status": "SUCCESS", "response": "done"}}))
        """,
    )
    loop = asyncio.get_running_loop()
    real_time = loop.time
    clock_offset = 0.0
    gate = CapacityGate(1)
    state: dict[str, object] = {}
    with monkeypatch.context() as clock_patch:
        clock_patch.setattr(loop, "time", lambda: real_time() + clock_offset)
        async with gate.lease():
            task = asyncio.create_task(
                adapter.run_antigravity(
                    None,
                    [],
                    provider_name="long-budget",
                    command=str(command),
                    timeout_seconds=timeout_seconds,
                    pass_env=(),
                    quota=gate,
                )
            )
            await asyncio.sleep(0)
            # Quota waiting may exceed the entire configured process budget.
            clock_offset += timeout_seconds * 2
            await asyncio.sleep(0)
            assert not ready.exists() and not task.done()
        try:
            state = await wait_for_json(ready)
            argv = state["argv"]
            assert isinstance(argv, list)
            assert argv[argv.index("--print-timeout") + 1] == f"{timeout_seconds}s"
            clock_offset += timeout_seconds + 4
            await asyncio.sleep(0.02)
            assert not task.done(), "configured +5 deadline fired too early"
            if outcome == "success":
                release.touch()
            else:
                clock_offset += 2
            done, _ = await asyncio.wait({task}, timeout=2)
            assert task in done, "configured +5 deadline did not supervise the process"
            if outcome == "success":
                assert await task == "done"
            else:
                with pytest.raises(ExecutionFailure) as caught:
                    await task
                assert caught.value.reason == "timeout"
            assert_clean(state, gate)
        finally:
            force_cleanup(state)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_stderr_reader_counts_bytes_without_retaining_content() -> None:
    stream = asyncio.StreamReader()
    stream.feed_data(b"STDERR_SENTINEL" * 100)
    stream.feed_eof()
    counter = adapter._ByteCount()
    await adapter._read_stream(stream, capture=None, limit=4096, counter=counter)
    assert counter.observed == len(b"STDERR_SENTINEL" * 100)


@pytest.mark.parametrize("stage", ["spawn", "running", "timeout", "uncertain"])
async def test_pool_waits_for_the_owned_group_and_pipes_before_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, stage: str
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(adapter, "_TERMINATE_GRACE_SECONDS", 0.05)
    caplog.set_level(logging.DEBUG, logger=adapter.__name__)
    command, ready = hanging_cli(tmp_path, ignore_term=True)
    backup = write_fake_cli(tmp_path, """print('{"status":"SUCCESS","response":"B"}')""", name="B")
    first, second = CapacityGate(1), CapacityGate(1)
    members = []
    for path, capacity in ((command, first), (backup, second)):
        rate = RateGate(ResolvedRatePolicy())
        members.append(CredentialMember(AgentLaunch(str(path), 10, (), rate), capacity, rate))
    runner = AntigravityRunner(
        CredentialPool("agent", "agy", members), request_timeout_seconds=5, prompt_max_bytes=4096
    )
    processes = track_processes(monkeypatch)
    create, timeout_at = asyncio.create_subprocess_exec, asyncio.timeout_at
    entered, release = asyncio.Event(), asyncio.Event()
    deadlines: list[asyncio.Timeout] = []
    state: dict[str, object] = {}

    async def observe(path: str, *args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        if path == str(backup):
            assert_clean(state, first)
            assert_pipes_drained(processes)
        process = await create(path, *args, **kwargs)
        if stage == "spawn":
            entered.set()
            await release.wait()
        return process

    wait = asyncio.subprocess.Process.wait

    async def observe_wait(process: asyncio.subprocess.Process) -> int:
        entered.set()
        return await wait(process)

    def deadline(when: float) -> asyncio.Timeout:
        timer = timeout_at(when)
        deadlines.append(timer)
        return timer

    killpg = os.killpg

    def deny_term(pid: int, sig: int) -> None:
        if pid == state["pid"] and sig == signal.SIGTERM:
            raise PermissionError("private-os-failure")
        killpg(pid, sig)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", observe)
    baseline = asyncio.all_tasks()
    async with asyncio.timeout(6):
        monkeypatch.setattr(asyncio, "timeout_at", deadline)
        monkeypatch.setattr(asyncio.subprocess.Process, "wait", observe_wait)
        task = asyncio.create_task(runner(None, []))
        try:
            state = await wait_for_json(ready)
            await entered.wait()
            assert first.in_use == 1 and second.in_use == 0
            if stage in {"spawn", "running"}:
                task.cancel(stage)
                await asyncio.sleep(0)
                assert not task.done() and first.in_use == 1
                release.set()
                with pytest.raises(asyncio.CancelledError, match=stage):
                    await task
            else:
                # Expire A only once both it and its pipe-holding child are running.
                if stage == "uncertain":
                    monkeypatch.setattr(os, "killpg", deny_term)
                deadlines[0].reschedule(asyncio.get_running_loop().time())
                if stage == "uncertain":
                    with pytest.raises(ExecutionFailure) as error:
                        await task
                    assert error.value.reason == "timeout"
                    assert "private-os-failure" not in str(error.value)
                    assert any(
                        getattr(record, "gateway_event", None) == "agent_cleanup_failed"
                        for record in caplog.records
                    )
                else:
                    assert await task == "B"
            assert len(processes) == (2 if stage == "timeout" else 1)
            assert processes[0].returncode == -signal.SIGKILL
            for process in processes:
                assert_pipes_drained([process])
            assert_clean(state, first)
            assert second.in_use == 0 and asyncio.all_tasks() == baseline
        finally:
            release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            force_cleanup(state)
