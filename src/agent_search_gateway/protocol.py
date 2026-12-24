"""Pre-cutover Search and Fetch fields for the original entry points."""

from collections.abc import Mapping
from pathlib import Path
from typing import TypeAlias

from .contracts.options import validate_options_map
from .contracts.results import ErrorResponse, Response
from .daemon.protocol import _decode_request_frame, _encode, _FrameDecoder, _send_frame
from .errors import ErrorCode, InputFailure
from .models import (
    Request,
    SearchEntry,
    SearchRequest,
    ShutdownRequest,
    StatusRequest,
    URLFetchRequest,
)
from .search_request import parse_search_request

DecodedRequest: TypeAlias = Request | ErrorResponse


def _parse_fetch(payload: Mapping[str, object]) -> URLFetchRequest:
    try:
        if not {"url", "focus"} <= set(payload) <= {"url", "focus", "options"}:
            raise ValueError("request fields do not match schema")
        url = payload["url"]
        focus = payload["focus"]
        if not isinstance(url, str):
            raise ValueError("url must be a string")
        if focus is not None and not isinstance(focus, str):
            raise ValueError("focus must be a string or null")
        options = validate_options_map(payload["options"]) if "options" in payload else {}
        return URLFetchRequest(url, focus, options=options)
    except ValueError:
        raise InputFailure(ErrorCode.BAD_REQUEST, "Request fields do not match schema") from None


def decode_request_frame(frame: bytes) -> DecodedRequest:
    return _decode_request_frame(frame, parse_search_request, _parse_fetch)


class NDJSONDecoder(_FrameDecoder[DecodedRequest]):
    def __init__(self) -> None:
        super().__init__(decode_request_frame)


def _entry_payload(entry: SearchEntry) -> dict[str, object]:
    payload: dict[str, object] = {}
    if entry.model is not None:
        payload["model"] = entry.model
    if entry.extra_body is not None:
        payload["extra_body"] = entry.extra_body
    if entry.interface is not None:
        payload["interface"] = entry.interface
    return payload


def _request_payload(request: Request) -> dict[str, object]:
    if isinstance(request, ShutdownRequest):
        return {"type": "shutdown"}
    if isinstance(request, StatusRequest):
        return {"type": "status"}
    if isinstance(request, URLFetchRequest):
        payload: dict[str, object] = {"type": "fetch", "url": request.url, "focus": request.focus}
        if request.options:
            payload["options"] = request.options
        return payload
    if not isinstance(request, SearchRequest):
        raise TypeError("Unsupported request type")

    payload = {"type": "search"}
    if request.keywords is not None:
        payload["keywords"] = request.keywords
    if request.question is not None:
        payload["question"] = request.question
    if request.providers is not None:
        payload["providers"] = {
            key: [_entry_payload(entry) for entry in entries]
            for key, entries in request.providers.items()
        }
    if request.include_others is not None:
        payload["include_others"] = request.include_others
    return payload


def encode_request(request: Request) -> bytes:
    return _encode(_request_payload(request))


async def send_request(
    socket_path: Path,
    request: Request,
    *,
    response_timeout_seconds: float | None = None,
) -> Response:
    return await _send_frame(
        socket_path, encode_request(request), response_timeout_seconds=response_timeout_seconds
    )
