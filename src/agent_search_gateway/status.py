"""Read-only Gateway socket status reporting."""

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from .contracts.instances import PUBLIC_INTERFACES, PublicInterface
from .contracts.options import OptionError, strict_json_loads
from .contracts.results import SuccessResponse
from .daemon.socket_probe import SocketProbeResult, SocketState
from .daemon.status import _query_status
from .errors import ErrorCode
from .models import ProviderInventory
from .observability import normalize_log_reason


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
    probe, response = await _query_status(socket_file)
    if isinstance(response, SuccessResponse):
        return StatusObservation(probe, parse_inventory(response.text))
    shutting_down = response is not None and response.error is ErrorCode.DAEMON_SHUTTING_DOWN
    return StatusObservation(probe, None, shutting_down)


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
