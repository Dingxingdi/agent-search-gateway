import asyncio
from pathlib import Path

import pytest

from agent_search_gateway.contracts.requests import (
    Request,
    SearchEntry,
    SearchRequest,
    ShutdownRequest,
    URLFetchRequest,
)
from agent_search_gateway.contracts.results import SuccessResponse
from agent_search_gateway.daemon.protocol import (
    _MAX_RESPONSE_FRAME_BYTES,
    encode_request,
    encode_response,
    send_request,
)
from agent_search_gateway.errors import DaemonUnavailable, ErrorCode, ProtocolFailure

_BUSINESS_REQUESTS: tuple[Request, ...] = (
    SearchRequest(keywords=("q",), providers={"main": (SearchEntry(instance="fast"),)}),
    SearchRequest(keywords=("q",), providers={"main": (SearchEntry(instance="papers"),)}),
    URLFetchRequest("https://example.test"),
    SearchRequest(question="q", providers={"main": (SearchEntry(),)}),
    SearchRequest(question="q", providers={"main": (SearchEntry(instance="deep"),)}),
)


async def _run_server(path: Path, response: bytes, received: list[bytes]) -> asyncio.AbstractServer:
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        received.append(await reader.readline())
        writer.write(response)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    return await asyncio.start_unix_server(handler, path=path)


async def test_socket_client_sends_one_line_and_accepts_first_complete_response(
    tmp_path: Path,
) -> None:
    socket_path = tmp_path / "daemon.sock"
    received: list[bytes] = []
    server = await _run_server(
        socket_path,
        b'{"ok":true,"text":"done"}\n{"ok":true,"text":"ignored"}\n',
        received,
    )
    try:
        response = await send_request(socket_path, SearchRequest(keywords=("hello",)))
    finally:
        server.close()
        await server.wait_closed()

    assert response == SuccessResponse("done")
    assert received == [b'{"type":"search","keywords":["hello"]}\n']


@pytest.mark.parametrize("delta", [-1, 0])
async def test_socket_client_accepts_response_at_or_below_limit_before_newline(
    tmp_path: Path,
    delta: int,
) -> None:
    socket_path = tmp_path / "large.sock"
    received: list[bytes] = []
    text = "x" * (_MAX_RESPONSE_FRAME_BYTES + delta - len(b'{"ok":true,"text":""}'))
    server = await _run_server(socket_path, encode_response(SuccessResponse(text)), received)
    try:
        response = await send_request(socket_path, SearchRequest(keywords=("hello",)))
    finally:
        server.close()
        await server.wait_closed()

    assert response == SuccessResponse(text)


@pytest.mark.parametrize(
    "search_request", [SearchRequest(keywords=("hello",)), SearchRequest(question="hello")]
)
async def test_socket_client_rejects_oversized_responses(
    tmp_path: Path, search_request: Request
) -> None:
    oversized_path = tmp_path / "oversized.sock"
    received: list[bytes] = []
    size = _MAX_RESPONSE_FRAME_BYTES + 1 - len(b'{"ok":true,"text":""}')
    oversized_response = encode_response(SuccessResponse("x" * size))
    server = await _run_server(oversized_path, oversized_response, received)
    try:
        with pytest.raises(ProtocolFailure, match="too large"):
            await send_request(oversized_path, search_request)
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.parametrize("search_request", _BUSINESS_REQUESTS)
async def test_socket_client_explicit_timeout_closes_writer(
    tmp_path: Path, search_request: Request
) -> None:
    path = tmp_path / "timeout.sock"
    disconnected = asyncio.Event()
    received: list[bytes] = []
    handlers: list[asyncio.Task[None]] = []

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        handlers.append(task)
        try:
            received.append(await reader.readline())
            received.append(await reader.read())
        finally:
            writer.close()
            await writer.wait_closed()
            disconnected.set()

    server = await asyncio.start_unix_server(handler, path=path)
    try:
        with pytest.raises(ProtocolFailure, match="Timed out") as caught:
            await send_request(path, search_request, response_timeout_seconds=0.01)
        await asyncio.wait_for(disconnected.wait(), timeout=1.0)
    finally:
        server.close()
        await server.wait_closed()
        for task in handlers:
            task.cancel()
        await asyncio.gather(*handlers, return_exceptions=True)

    assert caught.value.code is ErrorCode.PROTOCOL_ERROR
    assert received == [encode_request(search_request), b""]


@pytest.mark.parametrize(
    "response",
    [
        b"not-json\n",
        b'{"ok":true,"text":"missing-newline"}',
        b'{"ok":true}\n',
        b'{"ok":"true","text":"wrong"}\n',
        b'{"ok":false,"error":"bad_request"}\n',
        b'{"ok":false,"error":"unknown","message":"x"}\n',
    ],
)
@pytest.mark.parametrize("business", [SearchRequest(keywords=("hello",)), URLFetchRequest("url")])
async def test_socket_client_rejects_malformed_response(
    tmp_path: Path, response: bytes, business: Request
) -> None:
    socket_path = tmp_path / "daemon.sock"
    received: list[bytes] = []
    server = await _run_server(socket_path, response, received)
    try:
        with pytest.raises(ProtocolFailure) as caught:
            await send_request(socket_path, business)
    finally:
        server.close()
        await server.wait_closed()

    assert received == [encode_request(business)]
    assert caught.value.code is ErrorCode.PROTOCOL_ERROR


async def test_socket_client_distinguishes_missing_daemon(tmp_path: Path) -> None:
    with pytest.raises(DaemonUnavailable):
        await send_request(tmp_path / "missing.sock", SearchRequest(keywords=("hello",)))


@pytest.mark.parametrize("kind", ["agent", "llm", "keyword", "paper", "fetch", "shutdown"])
@pytest.mark.parametrize(
    ("pass_override", "override"), [(False, None), (True, None), (True, 0.01), (True, 42.0)]
)
async def test_socket_client_defaults_to_unbounded_wait_and_honors_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    pass_override: bool,
    override: float | None,
) -> None:
    from collections.abc import Awaitable

    requests: dict[str, Request] = {
        "agent": SearchRequest(question="q", providers={"main": (SearchEntry(instance="deep"),)}),
        "llm": SearchRequest(question="q", providers={"main": (SearchEntry(instance="deep"),)}),
        "keyword": SearchRequest(
            keywords=("q",), providers={"main": (SearchEntry(instance="fast"),)}
        ),
        "paper": SearchRequest(
            keywords=("q",), providers={"main": (SearchEntry(instance="papers"),)}
        ),
        "fetch": URLFetchRequest("https://example.test"),
        "shutdown": ShutdownRequest(),
    }
    seen: list[float | None] = []
    real_wait_for = asyncio.wait_for

    async def recording_wait_for(awaitable: Awaitable[bytes], timeout: float | None) -> bytes:
        seen.append(timeout)
        # Check deadline selection without a 10 ms socket round-trip requirement.
        # The stalled-response test above covers real timeout behavior.
        return await real_wait_for(awaitable, timeout=5.0)

    monkeypatch.setattr(asyncio, "wait_for", recording_wait_for)
    path = tmp_path / "timeout.sock"
    server = await _run_server(path, encode_response(SuccessResponse("ok")), [])
    try:
        if pass_override:
            response = await send_request(path, requests[kind], response_timeout_seconds=override)
        else:
            response = await send_request(path, requests[kind])
        assert response == SuccessResponse("ok")
    finally:
        server.close()
        await server.wait_closed()
    assert seen == [override]


@pytest.mark.parametrize("search_request", _BUSINESS_REQUESTS)
@pytest.mark.parametrize("response", [b"", b'{"ok":true,"text":"unfinished"}'])
async def test_socket_client_reports_eof_without_waiting_for_a_deadline(
    tmp_path: Path, search_request: Request, response: bytes
) -> None:
    path = tmp_path / "eof.sock"
    received: list[bytes] = []
    server = await _run_server(path, response, received)
    try:
        with pytest.raises(ProtocolFailure, match="Daemon response ended before newline") as caught:
            await asyncio.wait_for(send_request(path, search_request), timeout=1.0)
    finally:
        server.close()
        await server.wait_closed()

    assert caught.value.code is ErrorCode.PROTOCOL_ERROR
    assert received == [encode_request(search_request)]


@pytest.mark.parametrize("search_request", _BUSINESS_REQUESTS)
async def test_socket_client_cancellation_closes_writer(
    tmp_path: Path, search_request: Request
) -> None:
    path = tmp_path / "cancel.sock"
    entered, disconnected = asyncio.Event(), asyncio.Event()
    received: list[bytes] = []
    handlers: list[asyncio.Task[None]] = []

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        handler_task = asyncio.current_task()
        assert handler_task is not None
        handlers.append(handler_task)
        try:
            received.append(await reader.readline())
            entered.set()
            received.append(await reader.read())
        finally:
            writer.close()
            await writer.wait_closed()
            disconnected.set()

    server = await asyncio.start_unix_server(handler, path=path)
    task = asyncio.create_task(send_request(path, search_request))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        # A response-less connection stays pending while the loop remains responsive.
        await asyncio.sleep(0)
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(disconnected.wait(), timeout=1.0)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        server.close()
        await server.wait_closed()
        for handler_task in handlers:
            handler_task.cancel()
        await asyncio.gather(*handlers, return_exceptions=True)

    assert received == [encode_request(search_request), b""]
