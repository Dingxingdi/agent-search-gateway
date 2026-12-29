import asyncio
import fcntl
import socket
import threading
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

from agent_search_gateway.academic.cached_resolver import CachedOAResolver
from agent_search_gateway.contracts.inventory import PublicInventory
from agent_search_gateway.contracts.requests import (
    SearchEntry,
    SearchRequest,
    ShutdownRequest,
    StatusRequest,
    URLFetchRequest,
)
from agent_search_gateway.contracts.results import ErrorResponse, SuccessResponse
from agent_search_gateway.daemon.protocol import encode_request, parse_response_frame, send_request
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.errors import ConfigFailure, ErrorCode, ProtocolFailure
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.runtime.privacy import OptionPrivacy
from agent_search_gateway.search.selection import SelectionIndex
from agent_search_gateway.storage.paths import RuntimePaths
from tests.runtime.conftest import configured_capacity, openalex_response
from tests.runtime.test_academic_runtime_assembly import build_oa_runtime


class _SlowSearch:
    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.calls = 0
        self.finished = asyncio.Event()

    async def search(self, request: SearchRequest, *, request_id: str) -> str:
        self.calls += 1
        self.entered.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        self.finished.set()
        return "done"


class _Fetch:
    async def url_fetch(self, request: URLFetchRequest) -> str:
        return request.url


class _Runtime:
    public_providers: PublicInventory = ()
    option_privacy = OptionPrivacy(SelectionIndex.from_view({}), frozenset(), False)

    def __init__(self) -> None:
        self.search_orchestrator = _SlowSearch()
        self.fetch_orchestrator = _Fetch()
        self.close_calls = 0

    async def aclose(self) -> None:
        self.close_calls += 1


async def _wait_until_shutting_down(daemon: ForegroundDaemon) -> None:
    while not daemon.shutting_down:
        await asyncio.sleep(0)


async def test_shutdown_rejects_new_work_waits_or_cancels_active_requests_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths(
        config_file=tmp_path / "g.toml",
        socket_file=tmp_path / "g.sock",
        results_dir=tmp_path / "g-results",
    )
    runtime = _Runtime()
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
    daemon_task = asyncio.create_task(daemon.start())
    await daemon.ready.wait()

    slow = asyncio.create_task(send_request(paths.socket_file, SearchRequest(("slow",))))
    await runtime.search_orchestrator.entered.wait()
    shutdown_one = asyncio.create_task(send_request(paths.socket_file, ShutdownRequest()))
    await _wait_until_shutting_down(daemon)

    rejected = await send_request(
        paths.socket_file,
        SearchRequest(question="new", providers={"unknown": (SearchEntry(instance="web"),)}),
    )
    assert rejected == ErrorResponse(
        ErrorCode.DAEMON_SHUTTING_DOWN,
        "Daemon is shutting down",
    )
    # Ensure both requests reach the listener before the drain can close it.
    second_started = asyncio.Event()
    begin_shutdown = daemon._begin_shutdown

    async def observe_second_shutdown() -> asyncio.Task[None]:
        task = await begin_shutdown()
        second_started.set()
        return task

    monkeypatch.setattr(daemon, "_begin_shutdown", observe_second_shutdown)
    shutdown_two = asyncio.create_task(send_request(paths.socket_file, ShutdownRequest()))
    await asyncio.wait_for(second_started.wait(), timeout=2)
    runtime.search_orchestrator.release.set()

    assert await slow == SuccessResponse("done")
    assert await shutdown_one == SuccessResponse("Daemon stopped.")
    assert await shutdown_two == SuccessResponse("Daemon stopped.")
    await daemon_task
    assert not runtime.search_orchestrator.cancelled.is_set()
    assert runtime.close_calls == 1
    assert not paths.socket_file.exists()


async def test_status_during_busy_workflow_and_shutdown_on_same_socket(tmp_path: Path) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    runtime = _Runtime()
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
    task = asyncio.create_task(daemon.start())
    async with asyncio.timeout(3):
        await daemon.ready.wait()
        slow = asyncio.create_task(send_request(paths.socket_file, SearchRequest(("slow",))))
        reader, writer = await asyncio.open_unix_connection(paths.socket_file)
        try:
            await runtime.search_orchestrator.entered.wait()
            active = daemon._active_workflows.copy()
            assert len(active) == 1
            writer.write(encode_request(StatusRequest()))
            await writer.drain()
            assert parse_response_frame(await reader.readline()) == SuccessResponse(
                '{"running":true,"providers":{}}'
            )
            assert not daemon.shutting_down
            stop = asyncio.create_task(send_request(paths.socket_file, ShutdownRequest()))
            await _wait_until_shutting_down(daemon)
            writer.write(encode_request(StatusRequest()))
            await writer.drain()
            assert parse_response_frame(await reader.readline()) == ErrorResponse(
                ErrorCode.DAEMON_SHUTTING_DOWN, "Daemon is shutting down"
            )
            assert daemon._active_workflows == active
            assert runtime.search_orchestrator.calls == 1
            runtime.search_orchestrator.release.set()
            assert await slow == SuccessResponse("done")
            assert await stop == SuccessResponse("Daemon stopped.")
        finally:
            runtime.search_orchestrator.release.set()
            writer.close()
            await writer.wait_closed()
            await daemon.stop_for_test()
            await task


async def test_status_blocked_drain_does_not_block_shutdown(tmp_path: Path) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    daemon = ForegroundDaemon(paths, runtime_factory=_Runtime)
    task = asyncio.create_task(daemon.start())
    draining = asyncio.Event()
    release = asyncio.Event()

    async def blocked_drain() -> None:
        draining.set()
        await release.wait()

    reader = asyncio.StreamReader()
    reader.feed_data(encode_request(StatusRequest()))
    reader.feed_eof()
    writer = MagicMock(spec=asyncio.StreamWriter)
    writer.drain.side_effect = blocked_drain
    await daemon.ready.wait()
    connection = asyncio.create_task(daemon._handle_connection(reader, writer))
    try:
        async with asyncio.timeout(2):
            await draining.wait()
            assert not daemon._active_workflows
            assert await send_request(paths.socket_file, ShutdownRequest()) == SuccessResponse(
                "Daemon stopped."
            )
            assert not connection.done()
    finally:
        release.set()
        await connection
        await daemon.stop_for_test()
        await task


async def test_shutdown_drains_request_without_waiting_for_persistent_socket(
    tmp_path: Path,
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    runtime = _Runtime()
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
    task = asyncio.create_task(daemon.start())
    async with asyncio.timeout(3):
        await daemon.ready.wait()
        reader, writer = await asyncio.open_unix_connection(paths.socket_file)
        try:
            writer.write(encode_request(SearchRequest(question="one")))
            await writer.drain()
            await runtime.search_orchestrator.entered.wait()
            stop = asyncio.create_task(send_request(paths.socket_file, ShutdownRequest()))
            await _wait_until_shutting_down(daemon)
            runtime.search_orchestrator.release.set()
            assert parse_response_frame(await reader.readline()) == SuccessResponse("done")
            assert await stop == SuccessResponse("Daemon stopped.")
        finally:
            writer.close()
            await writer.wait_closed()
            await daemon.stop_for_test()
            await task
    assert runtime.close_calls == 1


async def test_disconnect_does_not_cancel_or_replay_search(tmp_path: Path) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    runtime = _Runtime()
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
    task = asyncio.create_task(daemon.start())
    search = runtime.search_orchestrator
    try:
        async with asyncio.timeout(3):
            await daemon.ready.wait()
            _, writer = await asyncio.open_unix_connection(paths.socket_file)
            writer.write(encode_request(SearchRequest(question="once")))
            await writer.drain()
            await search.entered.wait()
            writer.close()
            await writer.wait_closed()
            search.release.set()
            await search.finished.wait()
    finally:
        search.release.set()
        await daemon.stop_for_test()
        await task
    assert search.calls == 1 and not search.cancelled.is_set()
    assert not daemon._active_workflows and not daemon._request_ids._active
    assert runtime.close_calls == 1


async def test_shutdown_timeout_cancels_active_requests_and_cleans_up(
    tmp_path: Path,
) -> None:
    timeout_paths = RuntimePaths(
        config_file=tmp_path / "t.toml",
        socket_file=tmp_path / "t.sock",
        results_dir=tmp_path / "t-results",
    )
    timeout_runtime = _Runtime()
    waiter_calls: list[float] = []

    async def timeout_waiter(
        tasks: tuple[asyncio.Task[object], ...],
        timeout: float,
    ) -> None:
        assert tasks
        waiter_calls.append(timeout)
        raise TimeoutError

    timeout_daemon = ForegroundDaemon(
        timeout_paths,
        runtime_factory=lambda: timeout_runtime,
        shutdown_waiter=timeout_waiter,
    )
    timeout_task = asyncio.create_task(timeout_daemon.start())
    await timeout_daemon.ready.wait()
    cancelled_client = asyncio.create_task(
        send_request(
            timeout_paths.socket_file,
            SearchRequest(
                ("slow",), providers={"p": (SearchEntry(extra_body={}, instance="web"),)}
            ),
        )
    )
    await timeout_runtime.search_orchestrator.entered.wait()
    timeout_shutdown = asyncio.create_task(
        send_request(timeout_paths.socket_file, ShutdownRequest())
    )

    assert await timeout_shutdown == SuccessResponse("Daemon stopped.")
    cancelled_result = await asyncio.gather(cancelled_client, return_exceptions=True)
    assert isinstance(cancelled_result[0], ProtocolFailure)
    await timeout_task
    assert waiter_calls == [10.0]
    assert timeout_runtime.search_orchestrator.cancelled.is_set()
    assert not timeout_daemon._active_workflows
    assert not timeout_daemon._request_ids._active
    assert timeout_runtime.close_calls == 1
    assert not timeout_paths.socket_file.exists()


async def test_shutdown_joins_oa_children_before_runtime_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths(
        config_file=tmp_path / "g.toml",
        socket_file=tmp_path / "g.sock",
        results_dir=tmp_path / "results",
    )
    entered = asyncio.Event()
    children: set[asyncio.Task[object]] = set()

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/works":
            return openalex_response("one", "two")
        child = asyncio.current_task()
        assert child is not None
        children.add(child)
        if len(children) == 2:
            entered.set()
        await asyncio.Event().wait()
        raise AssertionError("shutdown should have cancelled the lookup")

    runtime = await build_oa_runtime(
        paths, httpx.MockTransport(respond), credentials=[{"max_concurrency": 2}]
    )
    resolver = runtime.bindings.resolver
    assert isinstance(resolver, CachedOAResolver)
    capacity = configured_capacity(resolver)
    clients = list(runtime.bindings.resources._clients.values())
    inflight = resolver._inflight
    close = runtime.aclose
    snapshots: list[tuple[int, int, int, bool]] = []

    released: list[bool] = []

    async def observe_close(self: Runtime) -> None:
        assert self is runtime
        released.append(
            not daemon._active_workflows
            and not daemon._request_ids._active
            and not runtime.store._locks._entries
        )
        # The daemon catches close errors. Check this snapshot after shutdown.
        snapshots.append(
            (
                sum(task.cancelled() for task in children),
                capacity.in_use,
                len(inflight),
                any(client.is_closed for client in clients),
            )
        )
        await close()

    async def expire_grace(tasks: tuple[asyncio.Task[object], ...], timeout: float) -> None:
        raise TimeoutError

    monkeypatch.setattr(Runtime, "aclose", observe_close)
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime, shutdown_waiter=expire_grace)
    async with asyncio.timeout(5):
        daemon_task = asyncio.create_task(daemon.start())
        await daemon.ready.wait()
        search = asyncio.create_task(
            send_request(
                paths.socket_file,
                SearchRequest(
                    ("papers",), providers={"openalex": (SearchEntry(instance="works"),)}
                ),
            )
        )
        try:
            await entered.wait()
            assert capacity.in_use == len(inflight) == 2
        finally:
            response = await send_request(paths.socket_file, ShutdownRequest())
            results = await asyncio.gather(search, return_exceptions=True)
            await daemon_task
    assert response == SuccessResponse("Daemon stopped.")
    assert isinstance(results[0], ProtocolFailure)
    assert released == [True]
    assert snapshots == [(2, 0, 0, False)]
    assert clients and all(client.is_closed for client in clients)
    assert not paths.socket_file.exists()


@pytest.mark.parametrize("unlink_failure", [False, True])
async def test_shutdown_never_exposes_a_refused_socket_before_unlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unlink_failure: bool
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    daemon = ForegroundDaemon(paths, runtime_factory=_Runtime)
    await daemon._initialize()
    server = daemon._server
    assert isinstance(server, asyncio.Server)
    unlink = Path.unlink
    probes: list[int] = []

    def observe_unlink(path: Path, missing_ok: bool = False) -> None:
        if path == paths.socket_file:
            # A simultaneous startup probe must still see a live socket at this point.
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(1)
                probes.append(probe.connect_ex(str(path)))
            if unlink_failure:
                raise PermissionError("private-unlink")
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", observe_unlink)
    await asyncio.wait_for(daemon.stop_for_test(), timeout=3)
    assert probes == [0]
    assert not server.is_serving() and not server.sockets
    assert paths.socket_file.exists() is unlink_failure


async def test_concurrent_start_cannot_remove_socket_between_bind_and_listen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    first = ForegroundDaemon(paths, runtime_factory=_Runtime)
    second = ForegroundDaemon(paths, runtime_factory=_Runtime)
    loop = asyncio.get_running_loop()
    bound = asyncio.Event()
    resume = threading.Event()
    bind = socket.socket.bind

    def pause_after_bind(listener: socket.socket, address: str) -> None:
        bind(listener, address)
        if address == str(paths.socket_file) and not bound.is_set():
            loop.call_soon_threadsafe(bound.set)
            assert resume.wait(timeout=5)

    async def run_first() -> None:
        try:
            await first._initialize()
            status = await send_request(paths.socket_file, StatusRequest())
            assert isinstance(status, SuccessResponse)
        finally:
            await first.stop_for_test()

    monkeypatch.setattr(socket.socket, "bind", pause_after_bind)
    async with asyncio.timeout(8):
        worker = asyncio.create_task(asyncio.to_thread(asyncio.run, run_first()))
        try:
            await bound.wait()
            original = paths.socket_file.lstat()
            with pytest.raises(ConfigFailure):
                await second._initialize()
            assert original.st_ino == paths.socket_file.lstat().st_ino
            assert second._runtime is None
        finally:
            resume.set()
            try:
                await worker
            finally:
                await second.stop_for_test()
    assert set(paths.socket_file.parent.iterdir()) == {paths.results_dir}


@pytest.mark.parametrize("kind", ["contended", "nonempty", "symlink", "hardlink"])
async def test_start_leaves_busy_or_unsafe_socket_lock_untouched(tmp_path: Path, kind: str) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    lock = paths.socket_file.with_name(".daemon.sock.lock")
    lock.parent.mkdir(parents=True)
    target = tmp_path / "private"
    target.touch(mode=0o600)
    if kind == "symlink":
        lock.symlink_to(target)
    elif kind == "hardlink":
        lock.hardlink_to(target)
    else:
        lock.touch(mode=0o600)
    if kind == "nonempty":
        lock.write_text("private")
    daemon = ForegroundDaemon(paths, runtime_factory=_Runtime)
    with lock.open("rb") as holder:
        if kind == "contended":
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with pytest.raises(ConfigFailure, match="Unable to inspect daemon socket"):
                await daemon._initialize()
        finally:
            await daemon.stop_for_test()
    assert lock.is_symlink() is (kind == "symlink")
    assert lock.read_bytes() == (b"private" if kind == "nonempty" else b"")
    assert target.read_bytes() == b"" and not paths.socket_file.exists()


async def test_cancelled_socket_probe_preserves_replaced_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    lock = paths.socket_file.with_name(".daemon.sock.lock")
    daemon = ForegroundDaemon(paths, runtime_factory=_Runtime)

    async def interrupt() -> None:
        assert lock.exists()
        lock.unlink()
        lock.write_text("replacement")
        raise asyncio.CancelledError("stop probing")

    monkeypatch.setattr(daemon, "_prepare_socket_path", interrupt)
    with pytest.raises(asyncio.CancelledError, match="stop probing"):
        await daemon.start()
    assert lock.read_text() == "replacement"
    assert not daemon.ready.is_set() and daemon._runtime is None


@pytest.mark.parametrize("replacement", [False, True])
@pytest.mark.parametrize("close_error", [RuntimeError, asyncio.CancelledError])
async def test_cancelled_bind_cleanup_preserves_the_original_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    replacement: bool,
    close_error: type[BaseException],
) -> None:
    paths = RuntimePaths.from_home(tmp_path)

    class FailingRuntime(_Runtime):
        async def aclose(self) -> None:
            await super().aclose()
            raise close_error("private-runtime")

    runtime = FailingRuntime()
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
    with socket.socket(socket.AF_UNIX) as competitor:

        async def interrupt(*args: object, sock: socket.socket, **kwargs: object) -> None:
            if replacement:
                paths.socket_file.unlink()
                competitor.bind(str(paths.socket_file))
                competitor.listen()
            close = socket.socket.close

            def fail_close(listener: socket.socket) -> None:
                close(listener)
                if listener is sock:
                    raise OSError("private-listener")

            monkeypatch.setattr(socket.socket, "close", fail_close)
            raise asyncio.CancelledError("stop binding")

        monkeypatch.setattr(asyncio, "start_unix_server", interrupt)
        with pytest.raises(asyncio.CancelledError, match="stop binding"):
            await asyncio.create_task(daemon.start())
        assert paths.socket_file.is_socket() is replacement
        assert not paths.socket_file.with_name(".daemon.sock.lock").exists()
    assert runtime.close_calls == 1
    assert not daemon.ready.is_set()
    assert daemon._runtime is None and daemon._server is None
    assert "private-" not in caplog.text
    assert {getattr(r, "gateway_event", None) for r in caplog.records} >= {
        "daemon_socket_close_failed",
        "daemon_runtime_close_failed",
    }
