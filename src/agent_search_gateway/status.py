"""Read-only Gateway socket status reporting."""

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TextIO

from .observability import normalize_log_reason
from .socket_probe import SocketProbeResult, SocketState, probe_unix_socket


async def run_status(
    socket_file: Path,
    *,
    stdout: TextIO,
    socket_probe: Callable[[Path], Awaitable[SocketProbeResult]] = probe_unix_socket,
) -> int:
    result = await socket_probe(socket_file)
    if result.state is SocketState.LIVE:
        prefix, message, exit_code = "ok", "daemon running", 0
    elif result.state is SocketState.MISSING:
        prefix, message, exit_code = "info", "daemon not running", 1
    elif result.state is SocketState.REFUSED:
        prefix = "fail"
        message = f"daemon socket is stale or refusing connections: {socket_file}"
        exit_code = 1
    elif result.state is SocketState.NOT_SOCKET:
        prefix = "fail"
        message = f"daemon socket path is not a Unix socket: {socket_file}"
        exit_code = 1
    elif result.state is SocketState.TIMEOUT:
        prefix = "fail"
        message = f"daemon socket did not respond in time: {socket_file}"
        exit_code = 1
    elif result.state is SocketState.OS_ERROR:
        prefix = "fail"
        reason = normalize_log_reason(result.reason, max_chars=300) or "OS error"
        message = f"unable to inspect daemon socket: {reason}"
        exit_code = 1
    else:
        raise ValueError("unsupported socket state")
    message = normalize_log_reason(message, max_chars=1000)
    stdout.write(f"[{prefix}] {message}\n")
    return exit_code
