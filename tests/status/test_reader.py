import asyncio
import json
import socket
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from agent_search_gateway.contracts import inventory
from agent_search_gateway.contracts.results import SuccessResponse
from agent_search_gateway.daemon import status
from agent_search_gateway.daemon.protocol import (
    _MAX_RESPONSE_FRAME_BYTES,
    encode_response,
    open_daemon_stream,
    parse_response_frame,
)
from agent_search_gateway.daemon.socket_probe import SocketProbeResult, SocketState
from agent_search_gateway.errors import ProtocolFailure

_EXPECTED = (inventory.PublicProvider("A", "agent", (inventory.PublicInstance("a", "web"),)),)
_SNAPSHOT = (
    '{"running":true,"providers":{"A":{"type":"agent","instances":{"a":{"interface":"web"}}}}}'
)
_REPLY = encode_response(SuccessResponse(_SNAPSHOT))


def _success_text(text: str) -> str:
    response = parse_response_frame(encode_response(SuccessResponse(text))[:-1])
    assert isinstance(response, SuccessResponse)
    return response.text


def test_public_status_preserves_order_and_escapes_display_text() -> None:
    text = (
        r'{"running":true,"providers":{" 未知\n名 ":{"type":"native","instances":'
        r'{" x:y\u001b":{"interface":"fetch","endpoint":"read"}}},'
        r'"z":{"type":"llm","instances":{"P":{"interface":"academic",'
        r'"protocol":"gemini","endpoint":"interactions","model":" \t模\n "}}},'
        r'"A":{"type":"agent","instances":{"w":{"interface":"web","model":"chosen"},'
        r'"W":{"interface":"web"}}}}}'
    )
    parsed = inventory.parse_inventory(_success_text(text))
    assert parsed is not None
    encoded = inventory.encode_inventory(parsed)
    payload = json.loads(encoded)
    assert payload == json.loads(text)
    assert list(payload["providers"]) == [" 未知\n名 ", "z", "A"]
    assert list(payload["providers"]["A"]["instances"]) == ["w", "W"]
    assert "\n" not in encoded and "\x1b" not in encoded
    assert inventory.parse_inventory('{"running":true,"providers":{}}') == ()


@pytest.mark.parametrize(
    "text",
    [
        "{",
        "null",
        '{"running":true}',
        '{"running":false,"providers":{}}',
        '{"running":1,"providers":{}}',
        '{"running":true,"providers":[]}',
        '{"running":true,"providers":{},"extra":true}',
        r'{"running":true,"providers":{},"provid\u0065rs":{}}',
        "[" * 2000 + "]" * 2000,
    ],
)
def test_public_status_requires_a_running_daemon_snapshot(text: str) -> None:
    assert inventory.parse_inventory(_success_text(text)) is None


@pytest.mark.parametrize(
    "bad",
    [
        '"x":["web"]',
        '"x":null',
        '"x":{"instances":{"a":{"interface":"web"}}}',
        '"x":{"type":"agent"}',
        '"x":{"type":"agent","instances":[]}',
        '"x":{"type":"agent","instances":{}}',
        '"x":{"type":"agent","instances":{"a":{"interface":"web"}},"command":"agy"}',
        '"x":{"type":"agent","type":"agent","instances":{"a":{"interface":"web"}}}',
        '"x":{"type":[],"instances":{"a":{"interface":"web"}}}',
        '"x":{"type":"other","instances":{"a":{"interface":"web"}}}',
        '" ":{"type":"agent","instances":{"a":{"interface":"web"}}}',
        '"x:y":{"type":"agent","instances":{"a":{"interface":"web"}}}',
        '"A":{"type":"agent","instances":{"other":{"interface":"fetch"}}}',
        r'"\u0041":{"type":"agent","instances":{"a":{"interface":"web"}}}',
        '"x":{"type":"agent","instances":{" ":{"interface":"web"}}}',
        '"x":{"type":"agent","instances":{"a":{"interface":"web"},"a":{"interface":"fetch"}}}',
        r'"x":{"type":"agent","instances":{"a":{"interface":"web"},"\u0061":{"interface":"web"}}}',
        '"x":{"type":"agent","instances":{"a":{"interface":"web","interface":"web"}}}',
        '"x":{"type":"agent","instances":{"a":{"interface":"web"},"b":[]}}',
        '"x":{"type":"agent","instances":{"a":{}}}',
        '"x":{"type":"agent","instances":{"a":{"interface":[]}}}',
        '"x":{"type":"agent","instances":{"a":{"interface":"WEB"}}}',
        '"x":{"type":"agent","instances":{"a":{"interface":"web","model":null}}}',
        '"x":{"type":"agent","instances":{"a":{"interface":"web","model":" "}}}',
        '"x":{"type":"agent","instances":{"a":{"interface":"web","endpoint":"run"}}}',
        '"x":{"type":"native","instances":{"a":{"interface":"resolve","endpoint":"doi"}}}',
        '"x":{"type":"native","instances":{"a":{"interface":"web"}}}',
        '"x":{"type":"native","instances":{"a":{"interface":"web","endpoint":" "}}}',
        '"x":{"type":"native","instances":{"a":{"interface":"web","endpoint":false}}}',
        '"x":{"type":"native","instances":{"a":{"interface":"web","endpoint":"e","model":"m"}}}',
        '"x":{"type":"llm","instances":{"a":{"interface":"web"}}}',
        r'"x":{"type":"llm","instances":{"a":{"interface":"web","model":"\udfff",'
        r'"protocol":"openai","endpoint":"responses"}}}',
    ],
)
def test_one_invalid_entry_discards_the_entire_public_inventory(bad: str) -> None:
    valid = '"A":{"type":"agent","instances":{"a":{"interface":"web"}}}'
    text = '{"running":true,"providers":{' + valid + "," + bad + "}}"
    assert inventory.parse_inventory(_success_text(text)) is None


@pytest.mark.parametrize(
    ("remove", "override"),
    [
        (("protocol", "endpoint"), {}),  # Pre-upgrade daemon.
        (("endpoint",), {}),
        (("model",), {}),
        (("interface",), {}),
        ((), {"protocol": "anthropic"}),
        ((), {"endpoint": "messages"}),
        ((), {"protocol": ["openai"]}),
        ((), {"endpoint": {}}),
        ((), {"endpoint": " "}),
        ((), {"model": None}),
        ((), {"model": {}}),
        ((), {"model": " "}),
        ((), {"interface": "processing"}),
        ((), {"interface": "resolve"}),
        ((), {"extra_body": {}}),
        ((), {"options": {}}),
        ((), {"api_url": "private"}),
    ],
)
def test_malformed_llm_row_discards_valid_siblings(
    remove: tuple[str, ...], override: dict[str, object]
) -> None:
    valid = {
        "interface": "fetch",
        "protocol": "openai",
        "endpoint": "responses",
        "model": "m",
    }
    broken = {key: value for key, value in valid.items() if key not in remove} | override
    provider = {"type": "llm", "instances": {"valid": valid, "broken": broken}}
    text = json.dumps({"running": True, "providers": {"shared": provider}})
    assert inventory.parse_inventory(_success_text(text)) is None


def test_legacy_llm_decoder_rejects_new_wire_fields() -> None:
    # Freeze the LLM branch of _parse_instance at 19d01878 without a Git dependency.
    def legacy_llm(row: dict[str, object]) -> tuple[str, str] | None:
        if row.keys() != {"interface", "model"}:
            return None
        interface, model = row["interface"], row["model"]
        if not isinstance(interface, str) or interface not in ("web", "academic", "fetch"):
            return None
        if not isinstance(model, str) or not model.strip():
            return None
        return interface, model

    row = inventory.PublicInstance(
        name="a", interface="web", protocol="openai", endpoint="responses", model="m"
    )
    text = inventory.encode_inventory((inventory.PublicProvider("P", "llm", (row,)),))
    fields = json.loads(_success_text(text))["providers"]["P"]["instances"]["a"]
    assert legacy_llm({"interface": "web", "model": "m"}) == ("web", "m")
    assert legacy_llm(fields) is None


@pytest.mark.parametrize(
    ("kind", "row"),
    [
        (
            "native",
            inventory.PublicInstance(
                name="a", interface="web", endpoint="search", protocol="openai"
            ),
        ),
        ("llm", inventory.PublicInstance(name="a", interface="web", model="m")),
        ("agent", inventory.PublicInstance(name="a", interface="web", protocol="openai")),
    ],
)
def test_encoder_enforces_the_same_kind_specific_fields(
    kind: inventory.PublicKind, row: inventory.PublicInstance
) -> None:
    with pytest.raises(ValueError, match="invalid public instance"):
        inventory.encode_inventory((inventory.PublicProvider("A", kind, (row,)),))


def test_encoder_rejects_duplicate_provider_names() -> None:
    with pytest.raises(ValueError, match="duplicate public provider"):
        inventory.encode_inventory(_EXPECTED + _EXPECTED)


def test_encoder_rejects_duplicate_instance_names() -> None:
    (provider,) = _EXPECTED
    duplicate = inventory.PublicProvider("A", "agent", provider.instances * 2)
    with pytest.raises(ValueError, match="duplicate public instance"):
        inventory.encode_inventory((duplicate,))


def test_status_rejects_one_bad_row_after_a_valid_row() -> None:
    good = _SNAPSHOT
    bad = good[:-2] + ',"Bad":{"type":"agent","instances":{"a":{"interface":"resolve"}}}}}'
    assert inventory.parse_inventory(_success_text(good)) == _EXPECTED
    assert inventory.parse_inventory(_success_text(bad)) is None


@pytest.mark.parametrize(
    "frame",
    [
        b'{"ok":true,"ok":true,"text":"{}"}',
        rb'{"ok":true,"text":"{}","te\u0078t":"{}"}',
        b'{"ok":true,"text":"{}","extra":null}',
        b'{"ok":1,"text":"{}"}',
        b'{"ok":true,"text":{}}',
        rb'{"ok":true,"text":"\ud800"}',
        b'{"ok":true,"text":"\xff"}',
    ],
)
def test_invalid_status_envelope_fails_before_inventory_parsing(frame: bytes) -> None:
    with pytest.raises(ProtocolFailure) as caught:
        parse_response_frame(frame)
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    "text",
    [
        "{",
        "[]",
        '{"running":true}',
        '{"providers":{}}',
        '{"running":true,"running":true,"providers":{}}',
        r'{"running":true,"providers":{},"provid\u0065rs":{}}',
        '{"running":true,"providers":{},"extra":null}',
        '{"running":false,"providers":{}}',
        '{"running":1,"providers":{}}',
        '{"running":true,"providers":[]}',
        '{"running":true,"providers":{"A":["web"],"A":["academic"]}}',
        r'{"running":true,"providers":{"A":["web"],"\u0041":["academic"]}}',
        '{"running":true,"providers":{"":["web"]}}',
        r'{"running":true,"providers":{" \t":["web"]}}',
        '{"running":true,"providers":{"A:B":["web"]}}',
        r'{"running":true,"providers":{"\ud800":["web"]}}',
        r'{"running":true,"providers":{"A":["\udfff"]}}',
        '{"running":true,"providers":{"A":"web"}}',
        '{"running":true,"providers":{"A":{}}}',
        '{"running":true,"providers":{"A":[]}}',
        '{"running":true,"providers":{"A":["web","web"]}}',
        '{"running":true,"providers":{"A":["WEB"]}}',
        '{"running":true,"providers":{"A":[{}]}}',
        '{"running":true,"providers":{"A":[["web"]]}}',
        '{"running":true,"providers":{"A":[null]}}',
        '{"running":true,"providers":{"A":[1e999]}}',
        "[" * 2000 + "]" * 2000,
    ],
    ids=[
        "syntax",
        "array",
        "missing-providers",
        "missing-running",
        "duplicate-running",
        "escaped-duplicate-providers",
        "extra",
        "false",
        "numeric",
        "providers-array",
        "duplicate-name",
        "escaped-duplicate-name",
        "empty-name",
        "blank-name",
        "colon",
        "invalid-name",
        "invalid-label",
        "string",
        "object",
        "empty",
        "duplicate-label",
        "case",
        "nested-object",
        "nested-list",
        "null",
        "nonfinite",
        "too-deep",
    ],
)
def test_status_rejects_invalid_inventory(text: str) -> None:
    assert inventory.parse_inventory(_success_text(text)) is None


def test_status_preserves_exact_names_and_wire_order() -> None:
    text = (
        r'{"providers":{"Z":{"type":"agent","instances":{"third":{"interface":"fetch"},'
        r'"second":{"interface":"web"},"first":{"interface":"academic"}}},'
        r'"z":{"type":"agent","instances":{"a":{"interface":"academic"}}},'
        r'" 例\n名 ":{"type":"agent","instances":{"a":{"interface":"web"}}}},"running":true}'
    )
    providers = inventory.parse_inventory(_success_text(text))
    assert providers is not None
    assert [row.name for row in providers] == ["Z", "z", " 例\n名 "]
    assert [row.name for row in providers[0].instances] == ["third", "second", "first"]
    assert [row.interface for row in providers[0].instances] == ["fetch", "web", "academic"]


def test_status_distinguishes_empty_inventory_from_unavailable_on_live_socket() -> None:
    probe = SocketProbeResult(SocketState.LIVE)
    empty = inventory.parse_inventory(_success_text('{"running":true,"providers":{}}'))
    assert empty == ()
    observation = status.StatusObservation(probe, empty)
    assert observation != status.StatusObservation(probe, None)
    assert not observation.shutting_down


async def test_read_status_exchanges_one_frame_on_the_checked_connection(tmp_path: Path) -> None:
    path = tmp_path / "status.sock"
    frames: list[bytes] = []
    trailing: list[bytes] = []
    done = asyncio.Event()

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            frames.append(await reader.readline())
            if frames[-1]:
                writer.write(_REPLY)
                await writer.drain()
            trailing.append(await reader.read())
        finally:
            writer.close()
            await writer.wait_closed()
            done.set()

    async with await asyncio.start_unix_server(handler, path=path):
        identity = path.lstat()
        observation = await status.read_status(path)
        await asyncio.wait_for(done.wait(), timeout=1)
    assert frames == [b'{"type":"status"}\n']
    assert trailing == [b""]
    assert observation == status.StatusObservation(
        SocketProbeResult(SocketState.LIVE, (identity.st_dev, identity.st_ino)),
        _EXPECTED,
    )


@pytest.fixture
def socket_file(tmp_path: Path) -> Path:
    path = tmp_path / "status.sock"
    with socket.socket(socket.AF_UNIX) as bound:
        bound.bind(str(path))
    return path


@pytest.fixture
async def streams(
    socket_file: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[asyncio.StreamReader, Mock]]:
    reader = asyncio.StreamReader(limit=_MAX_RESPONSE_FRAME_BYTES)
    writer = Mock(spec=asyncio.StreamWriter)
    connect = AsyncMock(return_value=(reader, writer))
    monkeypatch.setattr(asyncio, "open_unix_connection", connect)
    yield reader, writer
    connect.assert_awaited_once_with(path=socket_file, limit=8 << 20)
    writer.write.assert_called_once_with(b'{"type":"status"}\n')
    writer.close.assert_called_once_with()


@pytest.mark.parametrize(
    ("failure", "state"),
    [
        (FileNotFoundError(), SocketState.MISSING),
        (ConnectionRefusedError(), SocketState.REFUSED),
        (PermissionError(), SocketState.OS_ERROR),
        (TimeoutError(), SocketState.TIMEOUT),
    ],
)
async def test_status_preserves_connect_failure(
    socket_file: Path, monkeypatch: pytest.MonkeyPatch, failure: OSError, state: SocketState
) -> None:
    connect = AsyncMock(side_effect=failure)
    monkeypatch.setattr(asyncio, "open_unix_connection", connect)
    observation = await status.read_status(socket_file)
    assert observation.probe.state is state
    assert observation.providers is None and not observation.shutting_down
    connect.assert_awaited_once()
    assert socket_file.is_socket()


async def test_status_does_not_follow_or_modify_paths(
    socket_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = socket_file.with_suffix(".link")
    link.symlink_to(socket_file)
    connect = AsyncMock()
    monkeypatch.setattr(asyncio, "open_unix_connection", connect)
    for path in (link, socket_file.parent):
        assert (await status.read_status(path)).probe.state is SocketState.NOT_SOCKET
    assert link.is_symlink() and socket_file.is_socket()
    connect.assert_not_awaited()


async def test_live_empty_snapshot_is_available(
    socket_file: Path, streams: tuple[asyncio.StreamReader, Mock]
) -> None:
    reader, _ = streams
    reader.feed_data(encode_response(SuccessResponse('{"running":true,"providers":{}}')))
    observation = await status.read_status(socket_file)
    assert observation.probe.state is SocketState.LIVE
    assert observation.providers == ()
    assert not observation.shutting_down


@pytest.mark.parametrize(
    ("reply", "shutting_down"),
    [
        (b"", False),
        (_REPLY[:-1], False),
        (encode_response(SuccessResponse('{"running":true,"providers":{"A":["web"]}}')), False),
        (
            encode_response(
                SuccessResponse(
                    '{"running":true,"providers":{"ok":{"type":"agent","instances":'
                    '{"a":{"interface":"web"}}},"hidden":{"type":"llm","instances":'
                    '{"x":{"interface":"processing","model":"secret",'
                    '"protocol":"openai","endpoint":"responses"}}}}}'
                )
            ),
            False,
        ),
        (
            encode_response(
                SuccessResponse(
                    '{"running":true,"providers":{"old":{"type":"llm","instances":'
                    '{"x":{"interface":"web","model":"m"}}}}}'
                )
            ),
            False,
        ),
        (b"\xff\n", False),
        (b'{"ok":true,"text":"{}"}\n', False),
        (b'{"ok":false,"error":"bad_request","message":"private"}\n', False),
        (b'{"ok":false,"error":"daemon_shutting_down","message":1}\n', False),
        (b'{"ok":false,"error":"daemon_shutting_down","message":"private"}\n', True),
    ],
)
async def test_status_on_unavailable_reply_stays_live(
    socket_file: Path, streams: tuple[asyncio.StreamReader, Mock], reply: bytes, shutting_down: bool
) -> None:
    reader, _ = streams
    reader.feed_data(reply)
    reader.feed_eof()
    observation = await status.read_status(socket_file)
    assert observation.probe.state is SocketState.LIVE
    assert observation.providers is None
    assert observation.shutting_down is shutting_down


@pytest.mark.parametrize("size", [65537, (8 << 20) - 1, 8 << 20, (8 << 20) + 1])
async def test_status_obeys_response_limit_before_newline(
    socket_file: Path, streams: tuple[asyncio.StreamReader, Mock], size: int
) -> None:
    reader, _ = streams
    reader.feed_data(_REPLY[:-1].ljust(size) + b"\n")
    observation = await status.read_status(socket_file)
    assert observation.probe.state is SocketState.LIVE
    assert observation.providers == (_EXPECTED if size <= 8 << 20 else None)


@pytest.mark.parametrize("phase", ["write", "drain", "read"])
async def test_status_on_broken_connection_stays_live(
    socket_file: Path, streams: tuple[asyncio.StreamReader, Mock], phase: str
) -> None:
    reader, writer = streams
    if phase == "read":
        reader.set_exception(ConnectionResetError())
    else:
        getattr(writer, phase).side_effect = BrokenPipeError()
    observation = await status.read_status(socket_file)
    assert observation.probe.state is SocketState.LIVE
    assert observation.providers is None and not observation.shutting_down


@pytest.mark.parametrize("fragment_delay", [0.2, 0.6])
async def test_status_shares_one_deadline_for_write_drain_and_slow_fragments(
    socket_file: Path,
    streams: tuple[asyncio.StreamReader, Mock],
    monkeypatch: pytest.MonkeyPatch,
    fragment_delay: float,
) -> None:
    reader, writer = streams
    loop = asyncio.get_running_loop()
    real_time = loop.time
    elapsed = 0.0
    monkeypatch.setattr(loop, "time", lambda: real_time() + elapsed)
    drained = asyncio.Event()

    async def connect(*, path: Path) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        nonlocal elapsed
        elapsed += 1.0  # Connection time must not consume the exchange budget.
        return await open_daemon_stream(path=path)

    def write(frame: bytes) -> None:
        nonlocal elapsed
        elapsed += 0.4

    async def drain() -> None:
        nonlocal elapsed
        elapsed += 0.6
        drained.set()

    monkeypatch.setattr(status, "open_daemon_stream", connect)
    writer.write.side_effect = write
    writer.drain.side_effect = drain
    task = asyncio.create_task(status.read_status(socket_file))
    async with asyncio.timeout(5):
        await drained.wait()
        for chunk in (_REPLY[:5], _REPLY[5:-1]):
            elapsed += fragment_delay
            reader.feed_data(chunk)
            await asyncio.sleep(0)
        # Let the loop deliver the deadline before the final newline.
        await asyncio.sleep(0)
        reader.feed_data(b"\n")
        observation = await task
    assert observation.probe.state is SocketState.LIVE
    if fragment_delay == 0.2:
        assert observation.providers == _EXPECTED
    else:
        assert observation.providers is None


@pytest.mark.parametrize("phase", ["close", "wait_closed", "stall"])
async def test_status_bounds_cleanup_and_keeps_the_reply(
    socket_file: Path, streams: tuple[asyncio.StreamReader, Mock], phase: str
) -> None:
    reader, writer = streams
    reader.feed_data(_REPLY)
    if phase == "stall":
        writer.wait_closed.side_effect = asyncio.Event().wait
    else:
        getattr(writer, phase).side_effect = RuntimeError("cleanup failed")
    async with asyncio.timeout(1):
        observation = await status.read_status(socket_file)
    assert observation.providers == _EXPECTED
    if phase != "close":
        writer.wait_closed.assert_awaited_once()


@pytest.mark.parametrize("phase", ["drain", "read", "wait_closed"])
async def test_status_propagates_cancellation_and_closes_writer(
    socket_file: Path, streams: tuple[asyncio.StreamReader, Mock], phase: str
) -> None:
    reader, writer = streams
    blocked = asyncio.Event()

    async def stall() -> None:
        blocked.set()
        await asyncio.Event().wait()

    if phase == "read":
        # The empty reader will block immediately after drain.
        writer.drain.side_effect = blocked.set
    else:
        reader.feed_data(_REPLY)
        getattr(writer, phase).side_effect = stall
    async with asyncio.timeout(1):
        task = asyncio.create_task(status.read_status(socket_file))
        await blocked.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    writer.wait_closed.assert_awaited_once()


@pytest.mark.parametrize("phase", ["drain", "read"])
async def test_status_bounds_a_stalled_exchange_even_when_close_stalls(
    socket_file: Path,
    streams: tuple[asyncio.StreamReader, Mock],
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    _, writer = streams
    if phase == "drain":
        writer.drain.side_effect = asyncio.Event().wait
    writer.wait_closed.side_effect = asyncio.Event().wait
    monkeypatch.setattr(status, "_EXCHANGE_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(status, "_CLOSE_TIMEOUT_SECONDS", 0.01)
    async with asyncio.timeout(1):
        observation = await status.read_status(socket_file)
    assert observation.probe.state is SocketState.LIVE
    assert observation.providers is None and not observation.shutting_down
    writer.wait_closed.assert_awaited_once()
