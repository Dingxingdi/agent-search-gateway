import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import cast

import pytest

from agent_search_gateway.contracts.requests import (
    Request,
    SearchEntry,
    SearchRequest,
    StatusRequest,
    URLFetchRequest,
)
from agent_search_gateway.contracts.results import ErrorResponse, Response, SuccessResponse
from agent_search_gateway.daemon.protocol import decode_request_frame, encode_response
from agent_search_gateway.errors import (
    UNAVAILABLE_MESSAGE,
    DaemonUnavailable,
    ErrorCode,
    GatewayError,
    InputFailure,
)
from agent_search_gateway.mcp.adapter import AdapterFailure, GatewayAdapter
from agent_search_gateway.storage.paths import RuntimePaths
from tests.mcp._support import RecordingClient, unix_peer


@pytest.fixture
def paths(tmp_path: Path) -> RuntimePaths:
    return RuntimePaths.from_home(tmp_path)


@pytest.fixture
def client() -> RecordingClient:
    return RecordingClient()


@pytest.fixture
def adapter(paths: RuntimePaths, client: RecordingClient) -> GatewayAdapter:
    return GatewayAdapter(paths, client)


async def assert_request(
    operation: Awaitable[str],
    paths: RuntimePaths,
    client: RecordingClient,
    expected: Request,
) -> None:
    with suppress(asyncio.CancelledError):
        await operation
    assert client.calls == [(paths.socket_file, expected)]


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"keywords": ["  two words\t"]}, SearchRequest(keywords=("two words",))),
        ({"question": "  Keep  spacing\n"}, SearchRequest(question="  Keep  spacing\n")),
        (
            {
                "keywords": [" a ", " b "],
                "question": " p ",
                "providers": {
                    "AliasMixed": [{"instance": "web"}],
                    "P": [{"instance": "academic", "extra_body": {}}],
                    "X": [{"instance": "web"}, {"instance": " Model/Y "}],
                    "Y": [{"instance": "Model/Z"}],
                },
                "include_others": False,
            },
            SearchRequest(
                ("a", "b"),
                " p ",
                {
                    "AliasMixed": (SearchEntry(instance="web"),),
                    "P": (SearchEntry(extra_body={}, instance="academic"),),
                    "X": (SearchEntry(instance="web"), SearchEntry(" Model/Y ")),
                    "Y": (SearchEntry("Model/Z"),),
                },
                False,
            ),
        ),
    ],
)
async def test_search_request_mapping(
    adapter: GatewayAdapter,
    paths: RuntimePaths,
    client: RecordingClient,
    fields: dict[str, object],
    expected: SearchRequest,
) -> None:
    await assert_request(adapter.search(fields), paths, client, expected)


@pytest.mark.parametrize(
    "invalid",
    [None, {"P": [float("inf")]}, {"P": [float("nan")]}, {"P": {3: "private-marker"}}],
)
async def test_invalid_materialized_options_never_reach_socket(
    adapter: GatewayAdapter, client: RecordingClient, invalid: object
) -> None:
    with pytest.raises(InputFailure) as caught:
        await adapter.search({"question": "q", "providers": {"P": [{"extra_body": invalid}]}})
    assert client.calls == []
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert caught.value.code is ErrorCode.BAD_REQUEST
    assert "private-marker" not in str(caught.value)


@pytest.mark.parametrize(
    ("options", "focus"),
    [({}, None), ({"focus": None}, None), ({"focus": " \t"}, None), ({"focus": "  A B "}, "A B")],
    ids=["omitted", "null", "blank", "trimmed"],
)
async def test_url_fetch_request_mapping(
    adapter: GatewayAdapter,
    paths: RuntimePaths,
    client: RecordingClient,
    options: dict[str, str | None],
    focus: str | None,
) -> None:
    await assert_request(
        adapter.fetch("  HTTPS://EXAMPLE.Test/Path?A=B#C ", **options),
        paths,
        client,
        URLFetchRequest("https://example.test/Path?A=B#C", focus),
    )


@pytest.mark.parametrize(
    ("invoke", "code"),
    [
        pytest.param(lambda a: a.search({}), ErrorCode.EMPTY_QUERY, id="empty-query"),
        pytest.param(
            lambda a: a.fetch("https://example.test:private-input/"),
            ErrorCode.INVALID_URL,
            id="invalid-url-port",
        ),
    ],
)
async def test_input_validation(
    adapter: GatewayAdapter,
    client: RecordingClient,
    invoke: Callable[[GatewayAdapter], Awaitable[str]],
    code: ErrorCode,
) -> None:
    try:
        with pytest.raises(AdapterFailure) as caught:
            await invoke(adapter)
    finally:
        assert client.calls == []
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert caught.value.code is code
    assert caught.value.safe_message
    assert "private-input" not in caught.value.safe_message


@pytest.mark.parametrize(
    "body",
    ["  正文\r\nnext line\n", "", UNAVAILABLE_MESSAGE, "/reports/search-01234567.jsonl"],
    ids=["text", "empty", "unavailable-message", "absolute-path-text"],
)
async def test_fetch_text(paths: RuntimePaths, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    client = RecordingClient(SuccessResponse(body))
    adapter = GatewayAdapter(paths, client)

    def fail_open(*args: object, **kwargs: object) -> None:
        pytest.fail("Fetch attempted to open a file")

    with monkeypatch.context() as guard:
        for boundary in ("builtins.open", "io.open", "os.open"):
            guard.setattr(boundary, fail_open)
        assert await adapter.fetch("https://example.test/") == body

    assert client.calls == [(paths.socket_file, URLFetchRequest("https://example.test/"))]


_PRIVATE_DETAIL = "/fixture/private token=fixture-secret"
_GUIDANCE = {
    ErrorCode.BAD_REQUEST: "selectors and options",
    ErrorCode.EMPTY_QUERY: "keywords",
    ErrorCode.INVALID_URL: "url",
    ErrorCode.URL_NOT_ADMITTED: "search",
    ErrorCode.NO_SEARCH_PROVIDERS: "no search providers",
    ErrorCode.NO_URL_FETCH_PROVIDERS: "fetch",
    ErrorCode.ALL_PROVIDERS_FAILED: "provider",
    ErrorCode.LLM_STAGE_FAILED: "llm",
    ErrorCode.PROTOCOL_ERROR: "daemon",
    ErrorCode.CONFIG_ERROR: "config",
    ErrorCode.DAEMON_SHUTTING_DOWN: "shutting down",
}


@pytest.mark.parametrize("code", list(ErrorCode))
@pytest.mark.parametrize("local", [False, True], ids=["response", "typed-exception"])
async def test_gateway_error_preserves_code_and_guidance(
    paths: RuntimePaths, code: ErrorCode, local: bool, caplog: pytest.LogCaptureFixture
) -> None:
    outcome = GatewayError(code, _PRIVATE_DETAIL) if local else ErrorResponse(code, _PRIVATE_DETAIL)
    client = RecordingClient(outcome)
    with pytest.raises(AdapterFailure) as caught:
        await GatewayAdapter(paths, client).search({"keywords": ["private-query"]})

    assert client.calls == [(paths.socket_file, SearchRequest(keywords=("private-query",)))]
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert caught.value.code is code
    assert _GUIDANCE[code] in caught.value.safe_message.lower()
    for private in ("/fixture/private", "fixture-secret", "private-query"):
        assert private not in str(caught.value) + caplog.text


@pytest.mark.parametrize(
    ("outcome", "code", "guidance"),
    [
        (DaemonUnavailable(_PRIVATE_DETAIL), None, "agent-search-gateway start"),
        (PermissionError(_PRIVATE_DETAIL), None, "daemon"),
        (ConnectionResetError(_PRIVATE_DETAIL), None, "daemon"),
        (BrokenPipeError(_PRIVATE_DETAIL), None, "daemon"),
        (cast(Response, _PRIVATE_DETAIL), ErrorCode.PROTOCOL_ERROR, "daemon"),
        (RuntimeError(_PRIVATE_DETAIL), None, "gateway"),
    ],
    ids=["unavailable", "permission", "reset", "broken-pipe", "unexpected-response", "unexpected"],
)
async def test_client_error_safe_failure(
    paths: RuntimePaths,
    outcome: Exception | Response,
    code: ErrorCode | None,
    guidance: str,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    client = RecordingClient(outcome)
    with pytest.raises(AdapterFailure) as caught:
        await GatewayAdapter(paths, client).search({"question": "private-prompt"})

    assert client.calls == [(paths.socket_file, SearchRequest(question="private-prompt"))]
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert caught.value.code is code
    assert guidance in caught.value.safe_message.lower()
    out, err = capsys.readouterr()
    assert not out
    if isinstance(outcome, RuntimeError):
        assert caplog.text or err
    for private in ("/fixture/private", "fixture-secret", "private-prompt", "Traceback"):
        assert private not in str(caught.value) + caplog.text + err


@pytest.mark.parametrize(
    "case", ["malformed", "unknown-code", "oversized", "missing-newline", "eof"]
)
@pytest.mark.parametrize("expected", [URLFetchRequest("https://example.test/"), StatusRequest()])
async def test_protocol_error_from_unix_peer(
    paths: RuntimePaths, case: str, expected: URLFetchRequest | StatusRequest
) -> None:
    async with asyncio.timeout(10), unix_peer(paths) as (isolated, connections):

        async def reply() -> None:
            reader, writer = await connections.get()
            assert decode_request_frame(await reader.readline()) == expected
            if case == "oversized":
                # Valid JSON whose response exceeds the existing 8 MiB socket frame limit.
                frame = encode_response(SuccessResponse("x" * (8 << 20)))
            else:
                frame = {
                    "malformed": b"fixture-secret\n",
                    "unknown-code": b'{"ok":false,"error":"unknown","message":"fixture-secret"}\n',
                    "missing-newline": b'{"ok":true,"text":"fixture-secret"}',
                    "eof": b"",
                }[case]
            writer.write(frame)
            await writer.drain()
            writer.close()

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(reply())
            with pytest.raises(AdapterFailure) as caught:
                if isinstance(expected, StatusRequest):
                    await GatewayAdapter(isolated).status()
                else:
                    await GatewayAdapter(isolated).fetch(expected.url)
        assert caught.value.__cause__ is caught.value.__context__ is None
        if isinstance(expected, StatusRequest):
            assert caught.value.code is None
            assert caught.value.safe_message.startswith("Provider list unavailable.")
            assert "versions match" in caught.value.safe_message
            assert "before restarting the daemon" in caught.value.safe_message
        else:
            assert caught.value.code is ErrorCode.PROTOCOL_ERROR
        assert "fixture-secret" not in caught.value.safe_message
        assert connections.empty()


async def test_concurrent_calls_enter_without_serializing(paths: RuntimePaths) -> None:
    # Both requests must reach the peer before it replies to either.
    async with (
        asyncio.timeout(5),
        unix_peer(paths) as (isolated, connections),
        asyncio.TaskGroup() as tasks,
    ):
        adapter = GatewayAdapter(isolated)
        first = tasks.create_task(adapter.fetch("https://example.test/one"))
        second = tasks.create_task(adapter.fetch("https://example.test/two"))
        requests = []
        for _ in range(2):
            reader, writer = await connections.get()
            request = decode_request_frame(await reader.readline())
            assert isinstance(request, URLFetchRequest)
            requests.append((request.url, writer))
        for url, writer in requests:
            writer.write(encode_response(SuccessResponse(url)))
            await writer.drain()
        assert await first == "https://example.test/one"
        assert await second == "https://example.test/two"
        assert connections.empty()


@pytest.mark.parametrize("request_type", ["search", "status"])
async def test_cancel_waiting_closes_socket_and_next_call_succeeds(
    paths: RuntimePaths, request_type: str
) -> None:
    async with (
        asyncio.timeout(5),
        unix_peer(paths) as (isolated, connections),
        asyncio.TaskGroup() as tasks,
    ):
        adapter = GatewayAdapter(isolated)
        if request_type == "status":
            pending = tasks.create_task(adapter.status())
            expected_request: Request = StatusRequest()
        else:
            pending = tasks.create_task(adapter.search({"question": "first"}))
            expected_request = SearchRequest(question="first")
        reader, _ = await connections.get()
        assert decode_request_frame(await reader.readline()) == expected_request
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert await reader.read() == b""

        subsequent = tasks.create_task(adapter.fetch("https://example.test/next"))
        reader, writer = await connections.get()
        expected = URLFetchRequest("https://example.test/next")
        assert decode_request_frame(await reader.readline()) == expected
        writer.write(encode_response(SuccessResponse("second")))
        await writer.drain()
        assert await subsequent == "second"
        assert await reader.read() == b""
        assert connections.empty()


async def test_unexpected_error_reading_search_result(
    paths: RuntimePaths, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    paths.results_dir.mkdir(parents=True)
    result = paths.results_dir / "search-01234567.jsonl"
    result.write_text("row", encoding="utf-8")
    client = RecordingClient(SuccessResponse(str(result)))

    def fail_read(fd: int, size: int) -> bytes:
        raise ArithmeticError(_PRIVATE_DETAIL)

    with monkeypatch.context() as guard:
        guard.setattr("os.read", fail_read)
        with pytest.raises(AdapterFailure) as caught:
            await GatewayAdapter(paths, client).search({"keywords": ["private-query"]})

    assert client.calls == [(paths.socket_file, SearchRequest(keywords=("private-query",)))]
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert caught.value.code is None
    assert caplog.text
    private_details = ("/fixture/private", "fixture-secret", "private-query", str(result))
    assert "Traceback" not in caplog.text
    for private in private_details:
        assert private not in str(caught.value) + caplog.text
