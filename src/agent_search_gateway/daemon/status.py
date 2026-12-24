"""Obtain one complete public inventory on a checked Unix connection."""

import asyncio
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from ..contracts.inventory import PublicInventory, parse_inventory
from ..contracts.requests import StatusRequest
from ..contracts.results import Response, SuccessResponse
from ..errors import ErrorCode, ProtocolFailure
from .protocol import exchange_request, open_daemon_stream
from .socket_probe import (
    SOCKET_PROBE_TIMEOUT_SECONDS,
    SocketProbeResult,
    connect_checked,
)

_EXCHANGE_TIMEOUT_SECONDS = 2.0
_CLOSE_TIMEOUT_SECONDS = 0.1


@dataclass(frozen=True, slots=True)
class StatusObservation:
    probe: SocketProbeResult
    providers: PublicInventory | None
    shutting_down: bool = False


async def _query_status(socket_file: Path) -> tuple[SocketProbeResult, Response | None]:
    """Check liveness and request the inventory on the same connection."""
    probe, streams = await connect_checked(
        socket_file, timeout_seconds=SOCKET_PROBE_TIMEOUT_SECONDS, connector=open_daemon_stream
    )
    if streams is None:
        return probe, None
    reader, writer = streams
    try:
        async with asyncio.timeout(_EXCHANGE_TIMEOUT_SECONDS):
            response = await exchange_request(
                reader, writer, StatusRequest(), response_timeout_seconds=None
            )
    except (OSError, ProtocolFailure):
        return probe, None
    else:
        return probe, response
    finally:
        with suppress(Exception):
            writer.close()
            async with asyncio.timeout(_CLOSE_TIMEOUT_SECONDS):
                await writer.wait_closed()


async def read_status(socket_file: Path) -> StatusObservation:
    probe, response = await _query_status(socket_file)
    if isinstance(response, SuccessResponse):
        return StatusObservation(probe, parse_inventory(response.text))
    shutting_down = response is not None and response.error is ErrorCode.DAEMON_SHUTTING_DOWN
    return StatusObservation(probe, None, shutting_down)
