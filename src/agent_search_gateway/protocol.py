"""Newline-delimited JSON socket protocol."""

import asyncio
import json
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import TypeAlias

from .contracts.options import OptionError, strict_json_loads, validate_options_map
from .contracts.results import ErrorResponse, Response, SuccessResponse
from .errors import DaemonUnavailable, ErrorCode, InputFailure, ProtocolFailure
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

_MAX_REQUEST_FRAME_BYTES = 1 << 20
_MAX_RESPONSE_FRAME_BYTES = 8 << 20


def _bad_request(message: str) -> ErrorResponse:
    return ErrorResponse(ErrorCode.BAD_REQUEST, message)


def _parse_fetch(payload: Mapping[str, object]) -> URLFetchRequest:
    if not {"type", "url", "focus"} <= set(payload) <= {"type", "url", "focus", "options"}:
        raise ValueError("request fields do not match schema")
    url = payload["url"]
    focus = payload["focus"]
    if not isinstance(url, str):
        raise ValueError("url must be a string")
    if focus is not None and not isinstance(focus, str):
        raise ValueError("focus must be a string or null")
    options = validate_options_map(payload["options"]) if "options" in payload else {}
    return URLFetchRequest(url, focus, options=options)


def _decode_json(frame: bytes, kind: str) -> object:
    try:
        return strict_json_loads(frame.decode("utf-8"))
    except (UnicodeDecodeError, OptionError):
        # Decoder exceptions can retain the entire private frame.
        pass
    raise _protocol_error(f"{kind} must be valid UTF-8 JSON")


def decode_request_frame(frame: bytes) -> DecodedRequest:
    try:
        payload = _decode_json(frame, "Request")
    except ProtocolFailure as exc:
        return _bad_request(exc.message)
    if not isinstance(payload, dict):
        return _bad_request("Request must be a JSON object")
    request_type = payload.get("type")
    if not isinstance(request_type, str):
        return _bad_request("Request type must be a string")
    if request_type == "search":
        del payload["type"]
        try:
            return parse_search_request(payload)
        except InputFailure as exc:
            return ErrorResponse(exc.code, exc.message)
    if request_type == "fetch":
        try:
            return _parse_fetch(payload)
        except ValueError:
            return _bad_request("Request fields do not match schema")
    if request_type in ("shutdown", "status"):
        if set(payload) != {"type"}:
            return _bad_request("Request fields do not match schema")
        return ShutdownRequest() if request_type == "shutdown" else StatusRequest()
    return _bad_request("Unknown request type")


class NDJSONDecoder:
    def __init__(self) -> None:
        self._buffer = bytearray()
        self._discarding_oversized_frame = False

    def feed(self, data: bytes) -> list[DecodedRequest]:
        decoded: list[DecodedRequest] = []
        remaining = data
        while remaining:
            if self._discarding_oversized_frame:
                boundary = remaining.find(b"\n")
                if boundary < 0:
                    return decoded
                self._discarding_oversized_frame = False
                remaining = remaining[boundary + 1 :]
                continue

            boundary = remaining.find(b"\n")
            if boundary < 0:
                capacity = _MAX_REQUEST_FRAME_BYTES - len(self._buffer)
                if len(remaining) > capacity:
                    self._buffer.clear()
                    self._discarding_oversized_frame = True
                    decoded.append(_bad_request("Request frame is too large"))
                    return decoded
                self._buffer.extend(remaining)
                return decoded

            if len(self._buffer) + boundary > _MAX_REQUEST_FRAME_BYTES:
                self._buffer.clear()
                decoded.append(_bad_request("Request frame is too large"))
                remaining = remaining[boundary + 1 :]
                continue

            self._buffer.extend(remaining[:boundary])
            frame = bytes(self._buffer)
            self._buffer.clear()
            decoded.append(decode_request_frame(frame))
            remaining = remaining[boundary + 1 :]
        return decoded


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


def _response_payload(response: Response) -> dict[str, object]:
    if isinstance(response, SuccessResponse):
        return {"ok": True, "text": response.text}
    return {"ok": False, "error": response.error.value, "message": response.message}


def _encode(payload: Mapping[str, object]) -> bytes:
    text = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return text.encode("utf-8") + b"\n"


def encode_request(request: Request) -> bytes:
    return _encode(_request_payload(request))


def encode_response(response: Response) -> bytes:
    return _encode(_response_payload(response))


def encode_status_response(response: Response) -> bytes:
    frame = encode_response(response)
    if len(frame) - 1 > _MAX_RESPONSE_FRAME_BYTES:
        return encode_response(
            ErrorResponse(ErrorCode.PROTOCOL_ERROR, "Status response frame is too large")
        )
    return frame


def parse_response_frame(frame: bytes) -> Response:
    payload = _decode_json(frame, "Response")
    if not isinstance(payload, dict) or not isinstance(payload.get("ok"), bool):
        raise _protocol_error("Response must contain boolean ok")
    if payload["ok"] is True:
        if set(payload) != {"ok", "text"} or not isinstance(payload.get("text"), str):
            raise _protocol_error("Success response fields do not match schema")
        return SuccessResponse(payload["text"])
    if set(payload) != {"ok", "error", "message"}:
        raise _protocol_error("Error response fields do not match schema")
    error = payload.get("error")
    message = payload.get("message")
    if not isinstance(error, str) or not isinstance(message, str):
        raise _protocol_error("Error response fields have invalid types")
    try:
        code = ErrorCode(error)
    except ValueError:
        pass
    else:
        return ErrorResponse(code, message)
    raise _protocol_error("Error response contains unknown error code")


def _protocol_error(message: str) -> ProtocolFailure:
    return ProtocolFailure(ErrorCode.PROTOCOL_ERROR, message)


async def open_daemon_stream(*, path: Path) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    return await asyncio.open_unix_connection(path=path, limit=_MAX_RESPONSE_FRAME_BYTES)


async def exchange_request(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    request: Request,
    *,
    response_timeout_seconds: float | None,
) -> Response:
    writer.write(encode_request(request))
    await writer.drain()
    try:
        line = await asyncio.wait_for(reader.readline(), timeout=response_timeout_seconds)
    except TimeoutError as exc:
        raise _protocol_error("Timed out waiting for daemon response") from exc
    except ValueError as exc:
        raise _protocol_error("Daemon response frame is too large") from exc
    if not line or not line.endswith(b"\n"):
        raise _protocol_error("Daemon response ended before newline")
    return parse_response_frame(line[:-1])


async def send_request(
    socket_path: Path,
    request: Request,
    *,
    response_timeout_seconds: float | None = None,
) -> Response:
    try:
        reader, writer = await open_daemon_stream(path=socket_path)
    except (FileNotFoundError, ConnectionRefusedError) as exc:
        raise DaemonUnavailable(str(socket_path)) from exc

    try:
        return await exchange_request(
            reader, writer, request, response_timeout_seconds=response_timeout_seconds
        )
    finally:
        writer.close()
        with suppress(ConnectionError, BrokenPipeError):
            await writer.wait_closed()
