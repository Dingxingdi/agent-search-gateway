"""Newline-delimited JSON socket protocol."""

import asyncio
import json
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Generic, TypeAlias, TypeVar

from ..contracts.options import OptionError, strict_json_loads
from ..contracts.requests import (
    Request,
    SearchRequest,
    ShutdownRequest,
    StatusRequest,
    URLFetchRequest,
    fetch_request_fields,
    parse_fetch_request,
    parse_search_request,
    search_request_fields,
)
from ..contracts.results import ErrorResponse, Response, SuccessResponse
from ..errors import DaemonUnavailable, ErrorCode, InputFailure, ProtocolFailure

_Search = TypeVar("_Search")
_Fetch = TypeVar("_Fetch")
_Decoded = TypeVar("_Decoded")
DecodedRequest: TypeAlias = Request | ErrorResponse

_MAX_REQUEST_FRAME_BYTES = 1 << 20
_MAX_RESPONSE_FRAME_BYTES = 8 << 20


def _bad_request(message: str) -> ErrorResponse:
    return ErrorResponse(ErrorCode.BAD_REQUEST, message)


def _frame_size(frame: bytes) -> int:
    """Count only the bytes before the optional final NDJSON delimiter."""
    return len(frame) - int(frame.endswith(b"\n"))


def _decode_json(frame: bytes, kind: str) -> object:
    try:
        return strict_json_loads(frame.decode("utf-8"))
    except (UnicodeDecodeError, OptionError):
        # Decoder exceptions can retain the entire private frame.
        pass
    raise _protocol_error(f"{kind} must be valid UTF-8 JSON")


def _decode_request_frame(
    frame: bytes,
    search: Callable[[dict[str, object]], _Search],
    fetch: Callable[[dict[str, object]], _Fetch],
) -> _Search | _Fetch | ShutdownRequest | StatusRequest | ErrorResponse:
    if _frame_size(frame) > _MAX_REQUEST_FRAME_BYTES:
        return _bad_request("Request frame is too large")
    try:
        payload = _decode_json(frame, "Request")
    except ProtocolFailure as exc:
        return _bad_request(exc.message)
    if not isinstance(payload, dict):
        return _bad_request("Request must be a JSON object")
    request_type = payload.get("type")
    if not isinstance(request_type, str):
        return _bad_request("Request type must be a string")
    if request_type in ("search", "fetch"):
        del payload["type"]
        try:
            return search(payload) if request_type == "search" else fetch(payload)
        except InputFailure as exc:
            return ErrorResponse(exc.code, exc.message)
    if request_type in ("shutdown", "status"):
        if set(payload) != {"type"}:
            return _bad_request("Request fields do not match schema")
        return ShutdownRequest() if request_type == "shutdown" else StatusRequest()
    return _bad_request("Unknown request type")


def decode_request_frame(frame: bytes) -> DecodedRequest:
    return _decode_request_frame(frame, parse_search_request, parse_fetch_request)


class _FrameDecoder(Generic[_Decoded]):
    def __init__(self, decode: Callable[[bytes], _Decoded]) -> None:
        self._decode = decode
        self._buffer = bytearray()
        self._discarding_oversized_frame = False

    def feed(self, data: bytes) -> list[_Decoded | ErrorResponse]:
        decoded: list[_Decoded | ErrorResponse] = []
        start = 0
        while start < len(data):
            boundary = data.find(b"\n", start)
            end = len(data) if boundary < 0 else boundary
            if self._discarding_oversized_frame:
                self._discarding_oversized_frame = boundary < 0
            elif len(self._buffer) + end - start > _MAX_REQUEST_FRAME_BYTES:
                self._buffer.clear()
                self._discarding_oversized_frame = boundary < 0
                decoded.append(_bad_request("Request frame is too large"))
            else:
                self._buffer.extend(data[start:end])
                if boundary >= 0:
                    decoded.append(self._decode(bytes(self._buffer)))
                    self._buffer.clear()
            start = end + 1
        return decoded


class NDJSONDecoder(_FrameDecoder[DecodedRequest]):
    def __init__(self) -> None:
        super().__init__(decode_request_frame)


def _request_payload(request: Request) -> dict[str, object]:
    if isinstance(request, ShutdownRequest):
        return {"type": "shutdown"}
    if isinstance(request, StatusRequest):
        return {"type": "status"}
    if isinstance(request, URLFetchRequest):
        return {"type": "fetch", **fetch_request_fields(request)}
    if isinstance(request, SearchRequest):
        return {"type": "search", **search_request_fields(request)}
    raise TypeError("Unsupported request type")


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
    if _frame_size(frame) > _MAX_RESPONSE_FRAME_BYTES:
        return encode_response(
            ErrorResponse(ErrorCode.PROTOCOL_ERROR, "Status response frame is too large")
        )
    return frame


def parse_response_frame(frame: bytes) -> Response:
    if _frame_size(frame) > _MAX_RESPONSE_FRAME_BYTES:
        raise _protocol_error("Daemon response frame is too large")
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


async def _exchange_frame(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    frame: bytes,
    *,
    response_timeout_seconds: float | None,
) -> Response:
    writer.write(frame)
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


async def exchange_request(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    request: Request,
    *,
    response_timeout_seconds: float | None,
) -> Response:
    return await _exchange_frame(
        reader, writer, encode_request(request), response_timeout_seconds=response_timeout_seconds
    )


async def _send_frame(
    socket_path: Path,
    frame: bytes,
    *,
    response_timeout_seconds: float | None = None,
) -> Response:
    try:
        reader, writer = await open_daemon_stream(path=socket_path)
    except (FileNotFoundError, ConnectionRefusedError) as exc:
        raise DaemonUnavailable(str(socket_path)) from exc

    try:
        return await _exchange_frame(
            reader, writer, frame, response_timeout_seconds=response_timeout_seconds
        )
    finally:
        writer.close()
        with suppress(ConnectionError, BrokenPipeError):
            await writer.wait_closed()


async def send_request(
    socket_path: Path,
    request: Request,
    *,
    response_timeout_seconds: float | None = None,
) -> Response:
    return await _send_frame(
        socket_path, encode_request(request), response_timeout_seconds=response_timeout_seconds
    )
