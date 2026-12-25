"""Bounded, unauthenticated health checks for open-webSearch."""

import asyncio
import json
from urllib.parse import urlsplit

import httpx

from .report import DoctorCheck, DoctorStatus

_OPEN_WEBSEARCH_HEALTH_TIMEOUT = 2.0
_MAX_HEALTH_BODY_BYTES = 64 * 1024


def _open_websearch_health_url(raw_api_url: object) -> httpx.URL | None:
    if not isinstance(raw_api_url, str) or not raw_api_url.strip():
        return None
    # urlsplit silently removes some control characters before parsing the authority.
    if any(ord(char) < 32 or ord(char) == 127 for char in raw_api_url):
        return None
    try:
        base = urlsplit(raw_api_url.strip())
        if (
            base.scheme not in {"http", "https"}
            or not base.hostname
            or any(char.isspace() for char in base.netloc)
            or base.username is not None
        ):
            return None
        # Accessing .port checks its syntax and range.
        _ = base.port
        target = base._replace(path=base.path.rstrip("/") + "/health", query="", fragment="")
        return httpx.URL(target.geturl())
    except (ValueError, httpx.InvalidURL):
        return None


async def _check_health_status(response: httpx.Response) -> None:
    # Inspect the status before HTTPX decodes the body or parses a redirect Location.
    if response.status_code != 200:
        raise httpx.HTTPStatusError("unhealthy status", request=response.request, response=response)


async def _healthy_daemon_response(response: httpx.Response) -> bool:
    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(body) + len(chunk) > _MAX_HEALTH_BODY_BYTES:
            return False
        body.extend(chunk)
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return False
    if not isinstance(payload, dict) or payload.get("status") != "ok":
        return False
    data = payload.get("data")
    return isinstance(data, dict) and data.get("daemon") == "running"


async def _probe_open_websearch_health(raw_api_url: object) -> DoctorCheck:
    url = _open_websearch_health_url(raw_api_url)
    if url is None:
        return DoctorCheck(
            DoctorStatus.FAIL, "open-webSearch daemon unhealthy (invalid_health_url)"
        )
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _OPEN_WEBSEARCH_HEALTH_TIMEOUT
    try:
        async with (
            asyncio.timeout_at(deadline),
            httpx.AsyncClient(
                follow_redirects=False,
                trust_env=False,
                timeout=_OPEN_WEBSEARCH_HEALTH_TIMEOUT,
                event_hooks={"response": [_check_health_status]},
            ) as client,
            client.stream("GET", url) as response,
        ):
            healthy = await _healthy_daemon_response(response)
        # Synchronous JSON decoding can cross the deadline before the loop dispatches cancellation.
        if loop.time() >= deadline:
            raise TimeoutError
    except (TimeoutError, httpx.TimeoutException):
        return DoctorCheck(DoctorStatus.FAIL, "open-webSearch daemon unhealthy (timeout)")
    except httpx.TransportError:
        return DoctorCheck(DoctorStatus.FAIL, "open-webSearch daemon unhealthy (connection_failed)")
    except httpx.HTTPStatusError as exc:
        return DoctorCheck(
            DoctorStatus.FAIL, f"open-webSearch daemon unhealthy ({exc.response.status_code})"
        )
    except httpx.DecodingError:
        healthy = False
    if healthy:
        return DoctorCheck(DoctorStatus.OK, "open-webSearch daemon healthy")
    return DoctorCheck(
        DoctorStatus.FAIL, "open-webSearch daemon unhealthy (invalid_health_response)"
    )
