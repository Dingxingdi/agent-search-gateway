"""Read-only Gateway socket status reporting."""

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from .contracts.instances import PUBLIC_INTERFACES, PublicInterface
from .contracts.options import OptionError, strict_json_loads
from .contracts.results import SuccessResponse
from .errors import ErrorCode, ProtocolFailure
from .models import ProviderInventory, StatusRequest
from .observability import normalize_log_reason
from .protocol import exchange_request, open_daemon_stream
from .socket_probe import (
    SOCKET_PROBE_TIMEOUT_SECONDS,
    SocketProbeResult,
    SocketState,
    connect_checked,
)

_EXCHANGE_TIMEOUT_SECONDS = 2.0
_CLOSE_TIMEOUT_SECONDS = 0.1


@dataclass(frozen=True, slots=True)
class StatusObservation:
    probe: SocketProbeResult
    providers: ProviderInventory | None
    shutting_down: bool = False


def parse_inventory(text: str) -> ProviderInventory | None:
    """Return all validated rows in wire order, or None for an invalid inventory."""
    try:
        payload = strict_json_loads(text)
    except OptionError:
        return None
    if not isinstance(payload, dict) or set(payload) != {"running", "providers"}:
        return None
    providers = payload["providers"]
    if payload["running"] is not True or not isinstance(providers, dict):
        return None
    rows = []
    for name, labels in providers.items():
        if not name.strip() or ":" in name or not isinstance(labels, list) or not labels:
            return None
        checked: list[PublicInterface] = []
        for label in labels:
            if not isinstance(label, str) or label not in PUBLIC_INTERFACES or label in checked:
                return None
            checked.append(label)
        rows.append((name, tuple(checked)))
    return tuple(rows)


async def read_status(socket_file: Path) -> StatusObservation:
    """Check liveness and request the inventory on the same connection."""
    probe, streams = await connect_checked(
        socket_file, timeout_seconds=SOCKET_PROBE_TIMEOUT_SECONDS, connector=open_daemon_stream
    )
    if streams is None:
        return StatusObservation(probe, None)
    reader, writer = streams
    try:
        async with asyncio.timeout(_EXCHANGE_TIMEOUT_SECONDS):
            response = await exchange_request(
                reader, writer, StatusRequest(), response_timeout_seconds=None
            )
    except (OSError, ProtocolFailure):
        return StatusObservation(probe, None)
    else:
        if isinstance(response, SuccessResponse):
            return StatusObservation(probe, parse_inventory(response.text))
        return StatusObservation(probe, None, response.error is ErrorCode.DAEMON_SHUTTING_DOWN)
    finally:
        with suppress(Exception):
            writer.close()
            async with asyncio.timeout(_CLOSE_TIMEOUT_SECONDS):
                await writer.wait_closed()


def _format_live_status(providers: ProviderInventory | None) -> str:
    lines = ["[ok] daemon running"]
    if providers is None:
        lines.append("[info] provider list unavailable")
    elif not providers:
        lines.append("Enabled providers: (none)")
    else:
        lines.append("Enabled providers:")
        for name, labels in providers:
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
                name = json.dumps(name, ensure_ascii=True)
            lines.append(f"  {name}  {', '.join(labels)}")
    return "\n".join(lines) + "\n"


async def run_status(
    socket_file: Path,
    *,
    stdout: TextIO,
    status_reader: Callable[[Path], Awaitable[StatusObservation]] = read_status,
) -> int:
    observation = await status_reader(socket_file)
    result = observation.probe
    if result.state is SocketState.LIVE:
        stdout.write(_format_live_status(observation.providers))
        return 0

    prefix = "fail"
    if result.state is SocketState.MISSING:
        prefix, message = "info", "daemon not running"
    elif result.state is SocketState.REFUSED:
        message = f"daemon socket is stale or refusing connections: {socket_file}"
    elif result.state is SocketState.NOT_SOCKET:
        message = f"daemon socket path is not a Unix socket: {socket_file}"
    elif result.state is SocketState.TIMEOUT:
        message = f"daemon socket did not respond in time: {socket_file}"
    elif result.state is SocketState.OS_ERROR:
        reason = normalize_log_reason(result.reason, max_chars=300) or "OS error"
        message = f"unable to inspect daemon socket: {reason}"
    else:
        raise ValueError("unsupported socket state")
    message = normalize_log_reason(message, max_chars=1000)
    stdout.write(f"[{prefix}] {message}\n")
    return 1
