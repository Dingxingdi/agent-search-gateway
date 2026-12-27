import asyncio
import socket
import stat
from collections.abc import Iterator
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from agent_search_gateway.cli.commands import run_status
from agent_search_gateway.contracts.results import SuccessResponse
from agent_search_gateway.daemon.protocol import encode_response
from agent_search_gateway.storage.paths import RuntimePaths


@pytest.fixture
def socket_directory() -> Iterator[Path]:
    with TemporaryDirectory(dir="/tmp", prefix="asg-status-") as directory:
        yield Path(directory)


async def test_status_missing_does_not_create_runtime_artifacts(socket_directory: Path) -> None:
    paths = RuntimePaths(
        socket_directory / "config.toml",
        socket_directory / "runtime" / "s.sock",
        socket_directory / "results",
    )
    stdout = StringIO()

    exit_code = await run_status(paths.socket_file, stdout=stdout)

    assert exit_code == 1
    assert stdout.getvalue() == "[info] daemon not running\n"
    for path in (
        paths.socket_file,
        paths.socket_file.parent,
        paths.results_dir,
        paths.logs_dir,
        paths.debug_log_file,
    ):
        assert not path.exists()


def _entry_identity(path: Path) -> tuple[int, int, int]:
    entry = path.lstat()
    return entry.st_dev, entry.st_ino, stat.S_IFMT(entry.st_mode)


async def test_status_live_prints_all_public_rows(
    socket_directory: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    socket_file = socket_directory / "s.sock"
    stdout = StringIO()
    connections = 0
    received: list[bytes] = []
    handled = asyncio.Event()
    handler_tasks: list[asyncio.Task[None]] = []

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections
        connections += 1
        task = asyncio.current_task()
        assert task is not None
        handler_tasks.append(task)
        try:
            received.append(await reader.readline())
            if received[-1]:
                payload = (
                    '{"running":true,"providers":{"tavily":{"type":"native","instances":'
                    '{"fast":{"interface":"web","endpoint":"search"},'
                    '"basic":{"interface":"fetch","endpoint":"extract"}}},'
                    '"dblp":{"type":"native","instances":'
                    '{"papers":{"interface":"academic","endpoint":"search_publ"}}}}}'
                )
                writer.write(encode_response(SuccessResponse(payload)))
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            handled.set()

    server = await asyncio.start_unix_server(handler, path=socket_file)
    try:
        identity = _entry_identity(socket_file)

        exit_code = await run_status(socket_file, stdout=stdout)
        await asyncio.wait_for(handled.wait(), timeout=1.0)

        assert stdout.getvalue() == (
            "[ok] daemon running\nEnabled public instances:\n"
            '  provider="tavily" type=native instance="fast" interface=web endpoint="search"\n'
            '  provider="tavily" type=native instance="basic" interface=fetch endpoint="extract"\n'
            '  provider="dblp" type=native instance="papers" '
            'interface=academic endpoint="search_publ"\n'
            "Read-only snapshot. Restart after configuration changes. "
            "This list does not indicate health or remaining quota.\n"
        )
        assert exit_code == 0
        assert capsys.readouterr().err == ""
        assert connections == 1
        assert received == [b'{"type":"status"}\n']
        assert identity[2] == stat.S_IFSOCK
        assert _entry_identity(socket_file) == identity
        assert server.is_serving()
    finally:
        server.close()
        for task in handler_tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*handler_tasks, return_exceptions=True)
        await server.wait_closed()
        socket_file.unlink(missing_ok=True)


async def test_status_stale_socket_preserves_entry(socket_directory: Path) -> None:
    socket_file = socket_directory / "s.sock"
    stdout = StringIO()
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        stale.bind(str(socket_file))
        stale.close()
        identity = _entry_identity(socket_file)

        exit_code = await run_status(socket_file, stdout=stdout)

        assert exit_code == 1
        assert stdout.getvalue() == (
            f"[fail] daemon socket is stale or refusing connections: {socket_file}\n"
        )
        assert identity[2] == stat.S_IFSOCK
        assert _entry_identity(socket_file) == identity
    finally:
        stale.close()
        socket_file.unlink(missing_ok=True)


@pytest.mark.parametrize(
    ("entry_type", "expected_type"),
    [("file", stat.S_IFREG), ("directory", stat.S_IFDIR), ("symlink", stat.S_IFLNK)],
)
async def test_status_invalid_path_preserves_entry(
    socket_directory: Path, entry_type: str, expected_type: int
) -> None:
    socket_file = socket_directory / "s.sock"
    target = socket_directory / "t.sock"
    sentinel = socket_file / "sentinel"
    stdout = StringIO()
    server: asyncio.AbstractServer | None = None
    target_identity: tuple[int, int, int] | None = None
    sentinel_identity: tuple[int, int, int] | None = None
    link_target: Path | None = None
    connections = 0
    handler_tasks: list[asyncio.Task[None]] = []

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections
        connections += 1
        task = asyncio.current_task()
        assert task is not None
        handler_tasks.append(task)
        try:
            await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()

    try:
        if entry_type == "file":
            socket_file.write_bytes(b"not a socket\x00preserved")
        elif entry_type == "directory":
            socket_file.mkdir()
            sentinel.write_bytes(b"preserved sentinel\n")
            sentinel_identity = _entry_identity(sentinel)
        else:
            server = await asyncio.start_unix_server(handler, path=target)
            target_identity = _entry_identity(target)
            socket_file.symlink_to(target.name)
            link_target = socket_file.readlink()
        identity = _entry_identity(socket_file)

        exit_code = await run_status(socket_file, stdout=stdout)

        assert exit_code == 1
        assert stdout.getvalue() == (
            f"[fail] daemon socket path is not a Unix socket: {socket_file}\n"
        )
        assert identity[2] == expected_type
        assert _entry_identity(socket_file) == identity
        if entry_type == "file":
            assert socket_file.read_bytes() == b"not a socket\x00preserved"
        elif entry_type == "directory":
            assert list(socket_file.iterdir()) == [sentinel]
            assert sentinel.read_bytes() == b"preserved sentinel\n"
            assert _entry_identity(sentinel) == sentinel_identity
        else:
            assert socket_file.readlink() == link_target
            assert _entry_identity(target) == target_identity
            assert server is not None
            assert server.is_serving()
        assert connections == 0
    finally:
        if server is not None:
            server.close()
        for task in handler_tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*handler_tasks, return_exceptions=True)
        if server is not None:
            await server.wait_closed()
            target.unlink(missing_ok=True)


@pytest.mark.parametrize(
    "payload",
    [
        '{"running":true,"providers":{"private-marker":["web"]}}',
        '{"running":true,"providers":{"private-marker":{"type":"llm","instances":'
        '{"papers":{"interface":"academic","model":"old"}}}}}',
        '{"running":true,"providers":{"private-marker":{"type":"agent","instances":'
        '{"valid":{"interface":"web"},"invalid":{"interface":"processing"}}}}}',
        '{"running":true,"providers":{},"providers":{}}',
        None,
    ],
)
async def test_connected_with_invalid_or_timed_out_inventory_displays_no_rows(
    socket_directory: Path, monkeypatch: pytest.MonkeyPatch, payload: str | None
) -> None:
    from agent_search_gateway.daemon import status

    if payload is None:
        monkeypatch.setattr(status, "_EXCHANGE_TIMEOUT_SECONDS", 0.05)

    socket_file = socket_directory / "s.sock"
    request = []
    done = asyncio.Event()

    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request.append(await reader.readline())
            if payload is None:
                await reader.read()
            else:
                writer.write(encode_response(SuccessResponse(payload)))
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            done.set()

    stdout = StringIO()
    async with await asyncio.start_unix_server(respond, path=socket_file):
        assert await run_status(socket_file, stdout=stdout) == 0
        await asyncio.wait_for(done.wait(), 1)
    assert request == [b'{"type":"status"}\n']
    assert stdout.getvalue() == (
        "[ok] daemon running\n[info] provider list unavailable\n"
        "Check that CLI, MCP server and daemon versions match. "
        "Check which Agent instances are enabled before restarting the daemon.\n"
    )
