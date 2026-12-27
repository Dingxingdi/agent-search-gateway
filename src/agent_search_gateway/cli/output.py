"""Render CLI responses and read-only daemon observations."""

import json
from pathlib import Path
from typing import TextIO

from ..contracts.inventory import PublicInventory
from ..daemon.socket_probe import SocketProbeResult, SocketState
from ..observability import normalize_log_reason


def write_text(stream: TextIO, text: str) -> None:
    stream.write(text)
    if not text.endswith("\n"):
        stream.write("\n")


def live_status(providers: PublicInventory | None) -> str:
    lines = ["[ok] daemon running"]
    if providers is None:
        lines.append("[info] provider list unavailable")
        lines.append(
            "Check that CLI, MCP server and daemon versions match. "
            "Check which Agent instances are enabled before restarting the daemon."
        )
    elif not providers:
        lines.append("Enabled public instances: (none)")
    else:
        lines.append("Enabled public instances:")
        for provider in providers:
            for row in provider.instances:
                label = (
                    f"  provider={json.dumps(provider.name)} type={provider.kind} "
                    f"instance={json.dumps(row.name)} interface={row.interface}"
                )
                if row.protocol is not None:
                    label += f" protocol={json.dumps(row.protocol)}"
                if row.endpoint is not None:
                    label += f" endpoint={json.dumps(row.endpoint)}"
                if row.model is not None:
                    label += f" model={json.dumps(row.model)}"
                lines.append(label)
    if providers is not None:
        lines.append(
            "Read-only snapshot. Restart after configuration changes. "
            "This list does not indicate health or remaining quota."
        )
    return "\n".join(lines) + "\n"


def offline_status(result: SocketProbeResult, socket_file: Path) -> str:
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
    if not message.isprintable():
        escaped = "".join(c if c.isprintable() else ascii(c)[1:-1] for c in message)
        message = normalize_log_reason(escaped, max_chars=1000)
    return f"[{prefix}] {message}\n"
