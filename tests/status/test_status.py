import asyncio
import json
from io import StringIO
from pathlib import Path
from typing import cast

import pytest

from agent_search_gateway.models import ProviderInventory
from agent_search_gateway.socket_probe import SocketProbeResult, SocketState
from agent_search_gateway.status import StatusObservation, run_status


@pytest.mark.parametrize(
    ("state", "providers", "expected_output", "expected_exit"),
    [
        (
            SocketState.LIVE,
            (("A_1-.x", ("web", "academic", "fetch")),),
            "[ok] daemon running\nEnabled providers:\n  A_1-.x  web, academic, fetch\n",
            0,
        ),
        (SocketState.LIVE, (), "[ok] daemon running\nEnabled providers: (none)\n", 0),
        (
            SocketState.LIVE,
            None,
            "[ok] daemon running\n[info] provider list unavailable\n",
            0,
        ),
        (SocketState.MISSING, None, "[info] daemon not running\n", 1),
        (
            SocketState.REFUSED,
            None,
            "[fail] daemon socket is stale or refusing connections: /tmp/gateway.sock\n",
            1,
        ),
        (
            SocketState.NOT_SOCKET,
            None,
            "[fail] daemon socket path is not a Unix socket: /tmp/gateway.sock\n",
            1,
        ),
        (
            SocketState.TIMEOUT,
            None,
            "[fail] daemon socket did not respond in time: /tmp/gateway.sock\n",
            1,
        ),
        (
            SocketState.OS_ERROR,
            None,
            "[fail] unable to inspect daemon socket: denied\n",
            1,
        ),
    ],
)
async def test_status_maps_classified_state_once(
    state: SocketState,
    providers: ProviderInventory | None,
    expected_output: str,
    expected_exit: int,
    capsys: pytest.CaptureFixture[str],
) -> None:
    socket_file = Path("/tmp/gateway.sock")
    stdout = StringIO()
    calls: list[Path] = []

    async def read(path: Path) -> StatusObservation:
        calls.append(path)
        return StatusObservation(SocketProbeResult(state, reason="denied"), providers)

    exit_code = await run_status(socket_file, stdout=stdout, status_reader=read)

    assert exit_code == expected_exit
    assert stdout.getvalue() == expected_output
    assert capsys.readouterr().err == ""
    assert calls == [socket_file]


@pytest.mark.parametrize(
    ("state", "socket_file", "reason", "expected_body"),
    [
        pytest.param(
            SocketState.OS_ERROR,
            Path("/tmp/gateway.sock"),
            " \r\ndenied\t" + "x" * 301,
            "unable to inspect daemon socket: denied " + "x" * 292 + "…",
            id="reason-whitespace-and-300-character-bound",
        ),
        pytest.param(
            SocketState.REFUSED,
            Path("/tmp/\r\nnested\t" + "x" * 1100),
            "",
            "daemon socket is stale or refusing connections: /tmp/ nested " + "x" * 938 + "…",
            id="path-whitespace-and-1000-character-body-bound",
        ),
    ],
)
async def test_status_normalizes_reason_and_path(
    state: SocketState, socket_file: Path, reason: str, expected_body: str
) -> None:
    stdout = StringIO()
    calls: list[Path] = []

    async def read(path: Path) -> StatusObservation:
        calls.append(path)
        return StatusObservation(SocketProbeResult(state, reason=reason), None)

    exit_code = await run_status(socket_file, stdout=stdout, status_reader=read)

    assert exit_code == 1
    assert stdout.getvalue() == f"[fail] {expected_body}\n"
    assert stdout.getvalue().count("\n") == 1
    assert len(stdout.getvalue().removeprefix("[fail] ").removesuffix("\n")) <= 1000
    assert calls == [socket_file]


async def test_status_empty_os_reason_uses_fallback() -> None:
    stdout = StringIO()

    async def read(_path: Path) -> StatusObservation:
        return StatusObservation(SocketProbeResult(SocketState.OS_ERROR), None)

    exit_code = await run_status(Path("/tmp/gateway.sock"), stdout=stdout, status_reader=read)

    assert exit_code == 1
    assert stdout.getvalue() == "[fail] unable to inspect daemon socket: OS error\n"


@pytest.mark.parametrize(
    ("failure_kind", "error_type"), [("state", ValueError), ("probe", RuntimeError)]
)
async def test_status_unexpected_probe_or_state_propagates(
    failure_kind: str, error_type: type[Exception]
) -> None:
    socket_file = Path("/tmp/gateway.sock")
    stdout = StringIO()
    calls: list[Path] = []
    probe_error = RuntimeError("probe failed\nsecond line")

    async def read(path: Path) -> StatusObservation:
        calls.append(path)
        if failure_kind == "probe":
            raise probe_error
        return StatusObservation(SocketProbeResult(cast(SocketState, "unsupported")), None)

    with pytest.raises(error_type) as raised:
        await run_status(socket_file, stdout=stdout, status_reader=read)

    if failure_kind == "probe":
        assert raised.value is probe_error
    assert stdout.getvalue() == ""
    assert calls == [socket_file]


async def test_status_cancellation_propagates() -> None:
    socket_file = Path("/tmp/gateway.sock")
    stdout = StringIO()
    calls: list[Path] = []
    cancellation = asyncio.CancelledError()

    async def read(path: Path) -> StatusObservation:
        calls.append(path)
        raise cancellation

    with pytest.raises(asyncio.CancelledError) as raised:
        await run_status(socket_file, stdout=stdout, status_reader=read)

    assert raised.value is cancellation
    assert stdout.getvalue() == ""
    assert calls == [socket_file]


@pytest.mark.parametrize(
    "name", [" x ", 'a"b', "x\n[ok] forged", "x\x1b[31m", "x\u202e", "论文", "长" * 1200]
)
async def test_status_unusual_alias_is_one_lossless_ascii_row(name: str) -> None:
    stdout = StringIO()

    async def read(_path: Path) -> StatusObservation:
        return StatusObservation(SocketProbeResult(SocketState.LIVE), ((name, ("web",)),))

    code = await run_status(Path("/tmp/gateway.sock"), stdout=stdout, status_reader=read)

    assert code == 0
    assert stdout.getvalue() == (
        f"[ok] daemon running\nEnabled providers:\n  {json.dumps(name, ensure_ascii=True)}  web\n"
    )
    row = stdout.getvalue().splitlines()[2]
    assert json.loads(row.removeprefix("  ").removesuffix("  web")) == name
