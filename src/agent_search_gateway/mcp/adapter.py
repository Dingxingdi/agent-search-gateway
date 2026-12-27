"""Typed adapter between MCP tools and the gateway socket client."""

import asyncio
import json
import logging
import os
import stat
from collections.abc import Awaitable, Callable, Mapping
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import TypeAlias

from ..contracts.inventory import encode_inventory
from ..contracts.requests import Request, parse_fetch_request, parse_search_request
from ..contracts.results import ErrorResponse, Response, SuccessResponse
from ..daemon.protocol import send_request
from ..daemon.socket_probe import SocketState
from ..daemon.status import read_status
from ..errors import DaemonUnavailable, ErrorCode, GatewayError, InputFailure
from ..observability.request_ids import result_filename
from ..storage.paths import RuntimePaths
from ..url_normalization import normalize_url

_LOGGER = logging.getLogger(__name__)

SocketClient: TypeAlias = Callable[[Path, Request], Awaitable[Response]]


class AdapterFailure(Exception):
    def __init__(self, code: ErrorCode | None, safe_message: str) -> None:
        super().__init__(safe_message)
        self.code = code
        self.safe_message = safe_message


_SAFE_MESSAGES = {
    ErrorCode.BAD_REQUEST: "Invalid request. Check the supplied selectors and options.",
    ErrorCode.EMPTY_QUERY: "Provide keywords or a question",
    ErrorCode.INVALID_URL: "URL must be a valid HTTP or HTTPS URL",
    ErrorCode.URL_NOT_ADMITTED: "Search must admit the URL before fetching it.",
    ErrorCode.NO_SEARCH_PROVIDERS: "No search providers for this request.",
    ErrorCode.NO_URL_FETCH_PROVIDERS: "No Fetch providers for this request.",
    ErrorCode.ALL_PROVIDERS_FAILED: "All relevant providers failed. Consult the daemon logs.",
    ErrorCode.LLM_STAGE_FAILED: "The LLM stage failed. Consult the daemon logs.",
    ErrorCode.PROTOCOL_ERROR: "Invalid daemon response. Consult the daemon logs.",
    ErrorCode.CONFIG_ERROR: "Gateway configuration error. Check the daemon configuration.",
    ErrorCode.DAEMON_SHUTTING_DOWN: "The daemon is shutting down.",
}


def _gateway_failure(code: ErrorCode) -> AdapterFailure:
    return AdapterFailure(code, _SAFE_MESSAGES[code])


_OMITTED = object()


def _normalized_url(url: str) -> str:
    try:
        return normalize_url(url)
    except InputFailure as exc:
        failure = _gateway_failure(exc.code)
    raise failure


def _read_result(results_dir: Path, path_text: str) -> str:
    try:
        candidate = Path(path_text)
        if not candidate.is_absolute() or ".." in candidate.parts or "\x00" in path_text:
            raise ValueError
        root = results_dir.resolve(strict=True)
        request_id = candidate.stem.partition("-")[2]
        # pathlib normalizes a trailing slash or "/."; the wire name must identify a file.
        name = os.path.basename(path_text)
        if name != result_filename(request_id):
            raise ValueError
        if candidate.parent.resolve(strict=True) != root:
            raise ValueError
        with ExitStack() as descriptors:
            root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
            descriptors.callback(os.close, root_fd)
            before = os.lstat(name, dir_fd=root_fd)
            if not stat.S_ISREG(before.st_mode):
                raise ValueError
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
            result_fd = os.open(name, flags, dir_fd=root_fd)
            descriptors.callback(os.close, result_fd)
            opened = os.fstat(result_fd)
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened):
                raise ValueError
            data = bytearray()
            while chunk := os.read(result_fd, 64 * 1024):
                data.extend(chunk)
        return data.decode("utf-8")
    except (OSError, ValueError, RuntimeError):
        pass
    # Raising inside the handler would retain paths or partial result data in __context__.
    raise AdapterFailure(None, "Search result unavailable or invalid")


def _status_text(state: SocketState, shutting_down: bool, payload: str | None) -> str:
    if state is SocketState.MISSING:
        return json.dumps({"running": False, "providers": {}})
    if state is not SocketState.LIVE:
        raise AdapterFailure(None, "Unable to determine gateway status. Check the local daemon.")
    if shutting_down:
        raise _gateway_failure(ErrorCode.DAEMON_SHUTTING_DOWN)
    if payload is None:
        raise AdapterFailure(
            None,
            "Provider list unavailable. "
            "Check that CLI, MCP server and daemon versions match. "
            "Check which Agent instances are enabled before restarting the daemon.",
        )
    return payload


async def _execute(operation: Awaitable[Response], results_dir: Path | None = None) -> str:
    try:
        response = await operation
        if isinstance(response, ErrorResponse):
            raise _gateway_failure(response.error)
        if not isinstance(response, SuccessResponse):
            raise _gateway_failure(ErrorCode.PROTOCOL_ERROR)
        if results_dir is None:
            return response.text
        return await asyncio.to_thread(_read_result, results_dir, response.text)
    except AdapterFailure:
        raise
    except GatewayError as exc:
        failure = _gateway_failure(exc.code)
    except DaemonUnavailable:
        failure = AdapterFailure(None, "Daemon unavailable. Run agent-search-gateway start.")
    except OSError:
        failure = AdapterFailure(None, "Communication with the daemon failed.")
    except Exception:
        _LOGGER.error("Unexpected gateway adapter failure")
        failure = AdapterFailure(
            None, "Unexpected gateway failure. Check the MCP server diagnostics."
        )
    raise failure


class GatewayAdapter:
    def __init__(self, paths: RuntimePaths, client: SocketClient = send_request) -> None:
        self._paths = paths
        self._client = client

    async def status(self) -> str:
        observation = await read_status(self._paths.socket_file)
        providers = observation.providers
        payload = encode_inventory(providers) if providers is not None else None
        return _status_text(observation.probe.state, observation.shutting_down, payload)

    async def search(self, fields: Mapping[str, object]) -> str:
        try:
            request = parse_search_request(fields)
        except InputFailure as exc:
            if exc.code is not ErrorCode.EMPTY_QUERY:
                raise
        else:
            return await _execute(
                self._client(self._paths.socket_file, request), self._paths.results_dir
            )
        raise _gateway_failure(ErrorCode.EMPTY_QUERY)

    async def fetch(self, url: str, focus: str | None = None, *, options: object = _OMITTED) -> str:
        fields: dict[str, object] = {"url": url, "focus": (focus or "").strip() or None}
        if options is not _OMITTED:
            fields["options"] = options
        request = parse_fetch_request(fields)
        normalized = replace(request, url=_normalized_url(request.url))
        return await _execute(self._client(self._paths.socket_file, normalized))
