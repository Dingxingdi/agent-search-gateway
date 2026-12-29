import asyncio
import socket
from pathlib import Path

import pytest

from agent_search_gateway.config import resolve_config
from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest, ShutdownRequest
from agent_search_gateway.contracts.results import ErrorResponse, SuccessResponse
from agent_search_gateway.daemon.protocol import send_request
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.errors import ErrorCode, ProtocolFailure
from agent_search_gateway.providers.agent import antigravity_cli as adapter
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from tests.providers.agent.test_antigravity_lifecycle import (
    assert_clean,
    assert_pipes_drained,
    hanging_cli,
    track_processes,
)
from tests.runtime.test_agent_runtime_assembly import _web_runner, agent_config
from tests.support.agent_cli import (
    force_cleanup,
    read_cli_events,
    wait_for_cli_start,
    wait_for_json,
    write_recording_cli,
)
from tests.support.instance_config import runtime_environment as _environment
from tests.support.instance_gateway import CountingAsyncClient as _CountingAsyncClient
from tests.support.search_markdown import web_markdown


async def _runtime_with_backup(tmp_path: Path, command: Path) -> tuple[RuntimePaths, Runtime]:
    backup = write_recording_cli(tmp_path, "B", {"": web_markdown()}, ())
    data = agent_config(str(command))
    providers = data["providers"]
    assert isinstance(providers, dict)
    providers["antigravity"]["credentials"].append({"command": str(backup), "max_concurrency": 1})
    paths = RuntimePaths(tmp_path / "config.toml", tmp_path / "daemon.sock", tmp_path / "results")
    runtime = await Runtime.build(
        resolve_config(data, builtin_definitions(), _environment()),
        paths,
        http_client_factory=_CountingAsyncClient,
    )
    return paths, runtime


async def test_agent_shutdown_awaits_process_group_cleanup_before_stopping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(adapter, "_TERMINATE_GRACE_SECONDS", 0.05)
    command, ready = hanging_cli(tmp_path, ignore_term=True)
    paths, runtime = await _runtime_with_backup(tmp_path, command)
    first, second = _web_runner(runtime)._pool._members
    assert first.capacity is not None and second.capacity is not None
    processes = track_processes(monkeypatch)
    close_calls = 0
    original_close = runtime.aclose

    async def counted_close(self: Runtime) -> None:
        nonlocal close_calls
        try:
            assert self is runtime and first.capacity is not None
            assert_clean(state, first.capacity)
            assert_pipes_drained(processes)
            close_calls += 1
        finally:
            await original_close()

    monkeypatch.setattr(Runtime, "aclose", counted_close)

    waiting, expire = asyncio.Event(), asyncio.Event()

    async def waiter(tasks: tuple[asyncio.Task[object], ...], timeout: float) -> None:
        assert timeout == 10.0 and len(tasks) == 1
        waiting.set()
        await expire.wait()
        raise TimeoutError

    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime, shutdown_waiter=waiter)
    state: dict[str, object] = {}
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        daemon_task = group.create_task(daemon.start())
        await daemon.ready.wait()
        active = asyncio.create_task(
            send_request(
                paths.socket_file,
                SearchRequest(
                    question="q", providers={"antigravity": (SearchEntry(instance="web"),)}
                ),
            )
        )
        try:
            async with asyncio.timeout(2):
                state = await wait_for_json(ready)
                stop = group.create_task(send_request(paths.socket_file, ShutdownRequest()))
                await waiting.wait()
                assert await send_request(
                    paths.socket_file, SearchRequest(question="new")
                ) == ErrorResponse(
                    ErrorCode.DAEMON_SHUTTING_DOWN,
                    "Daemon is shutting down",
                )
                expire.set()
                assert await stop == SuccessResponse("Daemon stopped.")
                with pytest.raises(ProtocolFailure, match="ended before newline"):
                    await active
                await daemon_task
            assert_clean(state, first.capacity)
            assert not read_cli_events(tmp_path) and second.capacity.max_observed_in_use == 0
            assert not daemon._connections and not daemon._active_workflows
            assert_pipes_drained(processes)
            assert close_calls == 1
            assert not paths.socket_file.exists()
            assert not list(paths.results_dir.glob("*.jsonl"))
        finally:
            expire.set()
            if state:
                force_cleanup(state)
            active.cancel()
            await asyncio.gather(active, return_exceptions=True)


async def test_client_disconnect_allows_drain_and_preserves_replacement_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    command = write_recording_cli(tmp_path, "A", {}, ())
    (tmp_path / "hold-A").touch()
    (tmp_path / "fail-A").touch()
    paths, runtime = await _runtime_with_backup(tmp_path, command)
    processes = track_processes(monkeypatch)
    draining = asyncio.Event()

    async def waiter(tasks: tuple[asyncio.Task[object], ...], timeout: float) -> None:
        assert len(tasks) == 1
        draining.set()
        _, pending = await asyncio.wait(tasks, timeout=timeout)
        if pending:
            raise TimeoutError

    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime, shutdown_waiter=waiter)
    request = SearchRequest(question="q", providers={"antigravity": (SearchEntry("web"),)})
    async with asyncio.timeout(6), asyncio.TaskGroup() as group:
        daemon_task = group.create_task(daemon.start())
        await daemon.ready.wait()
        client = group.create_task(send_request(paths.socket_file, request))
        started = await wait_for_cli_start(tmp_path, 1)
        try:
            client.cancel()
            with pytest.raises(asyncio.CancelledError):
                await client
            stop = group.create_task(send_request(paths.socket_file, ShutdownRequest()))
            await draining.wait()
            assert not stop.done() and processes[0].returncode is None
            # The shutdown connection is open. Give a different listener the old pathname.
            with socket.socket(socket.AF_UNIX) as replacement:
                path = tmp_path / "replacement.sock"
                replacement.bind(str(path))
                replacement.listen()
                identity = path.stat()
                path.replace(paths.socket_file)
                (tmp_path / str(started.pid)).touch()
                assert await stop == SuccessResponse("Daemon stopped.")
                await daemon_task
                remaining = paths.socket_file.stat()
                assert (remaining.st_dev, remaining.st_ino) == (identity.st_dev, identity.st_ino)
                paths.socket_file.unlink()
        finally:
            (tmp_path / str(started.pid)).touch()

    assert not daemon._connections and not daemon._active_workflows
    assert [event.command for event in read_cli_events(tmp_path) if event.kind == "start"] == [
        "A",
        "B",
    ]
    assert [process.returncode for process in processes] == [1, 0]
    for process in processes:
        assert_pipes_drained([process])
    assert len(list(paths.results_dir.glob("*.jsonl"))) == 1
