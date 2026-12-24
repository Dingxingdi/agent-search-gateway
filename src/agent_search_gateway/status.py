"""Read-only Gateway socket status reporting."""

from dataclasses import dataclass
from pathlib import Path

from .contracts.instances import PUBLIC_INTERFACES, PublicInterface
from .contracts.options import OptionError, strict_json_loads
from .contracts.results import SuccessResponse
from .daemon.socket_probe import SocketProbeResult
from .daemon.status import _query_status
from .errors import ErrorCode
from .models import ProviderInventory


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
