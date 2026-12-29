import asyncio
import json
from collections.abc import AsyncIterator

import httpx
import pytest

from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.credentials.rate_limit import (
    RateGate,
    ResolvedRatePolicy,
    ResolvedRateWindow,
    SelectionBudget,
    initial_rate_budget,
)
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ConfigFailure, ExecutionFailure, ProtocolFailure
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.http import HttpExecutor, ProviderResponseFailure
from agent_search_gateway.providers.native.alphaxiv import transport as mcp
from tests.support.alphaxiv import AlphaXivRecorder, ToolCall, read_call, tool_response
from tests.support.controlled import ManualClock
from tests.support.response_decoding import json_decode_calls

_URL = "https://alpha.test/custom/mcp/v1"
_SECRET = SecretValue("synthetic-alpha")


async def test_unprotected_mcp_endpoint_rejected_before_dispatch() -> None:
    recorder = AlphaXivRecorder()
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 2), provider_name="alphaxiv")
        with pytest.raises(ConfigFailure, match="HTTPS"):
            await mcp.call_tool(
                executor,
                api_url="http://alpha.test/mcp",
                secret=_SECRET,
                stage="paper_search",
                tool="lookup_paper",
                arguments={"query": "paper"},
            )
    assert not recorder.calls


def test_recorder_rejects_a_non_tool_method() -> None:
    request = httpx.Request(
        "POST",
        _URL,
        json={
            "jsonrpc": "2.0",
            "id": "synthetic",
            "method": "tools/list",
            "params": {"name": "lookup_paper", "arguments": {"query": "paper"}},
        },
    )
    with pytest.raises(AssertionError, match="tools/call"):
        read_call(request)


@pytest.mark.parametrize("tool", ["discover_papers", "lookup_paper", "get_paper_content"])
@pytest.mark.parametrize("sse", [False, True])
async def test_alpha_tool_rejects_a_replayed_reply(tool: mcp.ToolName, sse: bool) -> None:
    from tests.support.provider_option_cases import CASES

    recorder = AlphaXivRecorder()
    arguments = CASES[
        "alphaxiv", tool, "fetch" if tool == "get_paper_content" else "academic"
    ].baseline

    async def respond(request: httpx.Request) -> httpx.Response:
        await recorder(request)
        # Replay an otherwise valid reply from the previous call to this same tool.
        return tool_response(recorder.calls[0].request, recorder.replies[tool], sse=sse)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 2), provider_name="alphaxiv")

        async def invoke() -> str:
            return await mcp.call_tool(
                executor,
                api_url=_URL,
                secret=_SECRET,
                stage="fetch" if tool == "get_paper_content" else "paper_search",
                tool=tool,
                arguments=arguments,
            )

        assert await invoke() == recorder.replies[tool]
        with pytest.raises(ProtocolFailure):
            await invoke()
    assert recorder.tool_names == [tool, tool]
    assert recorder.calls[0].id != recorder.calls[1].id


async def test_stateless_call_matches_only_its_own_reply() -> None:
    recorder = AlphaXivRecorder({"lookup_paper": "  Paper\n", "get_paper_content": "  Body\n"})
    release = asyncio.Event()
    finished: list[str] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        response = await recorder(request)
        call = recorder.calls[-1]
        if call.name == "lookup_paper":
            await asyncio.wait_for(release.wait(), 1)
        else:
            release.set()
            response = httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream; charset=utf-8"},
                content=(
                    b'data: {"jsonrpc":"2.0","method":"notifications/progress","params":{}}\n\n'
                    b"event: message\ndata: " + response.content + b"\n\n"
                ),
            )
        finished.append(call.name)
        return response

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond),
        headers={"x-client": "unused"},
        params={"inherited": "unused"},
        auth=("unused", "unused"),
        cookies={"cookie": "unused"},
    ) as client:
        executor = HttpExecutor(client, RetryPolicy(2, 0, 0, 2), provider_name="alphaxiv")
        with json_decode_calls() as decodes:
            results = await asyncio.gather(
                mcp.call_tool(
                    executor,
                    api_url=_URL,
                    secret=_SECRET,
                    stage="paper_search",
                    tool="lookup_paper",
                    arguments={"query": "paper"},
                ),
                mcp.call_tool(
                    executor,
                    api_url=_URL,
                    secret=_SECRET,
                    stage="fetch",
                    tool="get_paper_content",
                    arguments={"url": "https://arxiv.org/abs/2401.12345", "fullText": True},
                ),
            )
    assert list(results) == ["  Paper\n", "  Body\n"]
    assert finished == ["get_paper_content", "lookup_paper"]
    assert decodes == []
    assert len({call.id for call in recorder.calls}) == len(recorder.calls) == 2
    expected = {
        "lookup_paper": {"query": "paper"},
        "get_paper_content": {"url": "https://arxiv.org/abs/2401.12345", "fullText": True},
    }
    for call in recorder.calls:
        request = call.request
        assert request.method == "POST"
        assert request.url == _URL
        assert dict(request.headers) == {
            "host": "alpha.test",
            "content-length": str(len(request.content)),
            "authorization": "Bearer synthetic-alpha",
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
            "accept-encoding": "identity",
            "mcp-protocol-version": "2025-11-25",
        }
        assert isinstance(call.id, str) and call.id
        body = {
            "jsonrpc": "2.0",
            "id": call.id,
            "method": "tools/call",
            "params": {"name": call.name, "arguments": expected[call.name]},
        }
        assert json.dumps(json.loads(request.content), sort_keys=True) == json.dumps(
            body, sort_keys=True
        )


async def _lookup(executor: HttpExecutor, secret: SecretValue = _SECRET) -> str:
    return await mcp.call_tool(
        executor,
        api_url=_URL,
        secret=secret,
        stage="paper_search",
        tool="lookup_paper",
        arguments={"query": "synthetic query"},
    )


_REPLY = b'{"jsonrpc":"2.0","id":"$id","result":{"content":[{"type":"text","text":"ok"}]}}'
_EVENT = b"data: " + _REPLY + b"\n\n"
_SSE = "text/event-stream"


async def _read(body: bytes, media: str = "application/json") -> str:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            content=body.replace(b"$id", read_call(request).id.encode()),
            headers={"Content-Type": media},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        executor = HttpExecutor(client, RetryPolicy(2, 0, 0, 1), provider_name="alphaxiv")
        try:
            return await _lookup(executor)
        finally:
            assert len(requests) == 1


async def test_rejects_second_terminal_reply_after_valid_sse_result() -> None:
    with pytest.raises(ProtocolFailure):
        await _read(_EVENT * 2, _SSE)


@pytest.mark.parametrize("ending", [b"\n", b"\r\n"])
async def test_multiline_sse_keeps_text_blocks_in_order(ending: bytes) -> None:
    body = (
        b": heartbeat\n\nid: 1\nevent: message\n"
        b'data: {"jsonrpc":"2.0","method":"notifications/progress","params":{}}\n\n'
        b'data: {"jsonrpc":"2.0","id":"$id",\n'
        b'data: "result":{"isError":false,"content":[{"type":"text","text":" a  "},\n'
        b'data: {"type":"text","text":"\\n\\u03b1\\u2028\\t"}]}}\n\n'
    )
    assert await _read(body.replace(b"\n", ending), _SSE) == " a  \n\nα\u2028\t"


@pytest.mark.parametrize(
    "body",
    [
        _EVENT.rstrip(),
        _EVENT + b"data: {}",
        _EVENT + b"data: \xff\n\n",
        _EVENT + b"data: {}\n\n",
        _EVENT + _EVENT.replace(b"ok", b"more"),
        b'data: {"jsonrpc":"2.0","method":"notifications/message"}\n\n',
        b'data: {"jsonrpc":"2.0","method":"","params":{}}\n\n' + _EVENT,
        b'data: {"jsonrpc":"2.0","method":"notifications/progress","params":1}\n\n' + _EVENT,
        b'data: {"jsonrpc":"2.0","method":"notifications/progress","error":{}}\n\n' + _EVENT,
        b'data: {"jsonrpc":"2.0","method":"notifications/progress","result":{}}\n\n' + _EVENT,
        b"data: }{\n\n" + _EVENT,
        b": keepalive\n\n",
    ],
)
async def test_invalid_event_stream(body: bytes) -> None:
    with pytest.raises(ProtocolFailure):
        await _read(body, _SSE)


@pytest.mark.parametrize(
    "body",
    [
        b"{",
        b"null",
        b"[]",
        _REPLY[:-1],
        _REPLY.replace(b"ok", b"\xff"),
        _REPLY.replace(b"ok", b"\\ud800"),
        _REPLY.replace(b"ok", b"   "),
        _REPLY.replace(b'"id":"$id",', b""),
        _REPLY.replace(b'"$id"', b"true"),
        _REPLY.replace(b"$id", b"other"),
        _REPLY.replace(b'"id"', b'"id":"other","id"'),
        _REPLY.replace(b'"jsonrpc":"2.0",', b""),
        _REPLY.replace(b'"2.0"', b'"1.0"'),
        _REPLY.replace(b'"result"', b'"method":"tools/call","result"'),
        _REPLY.replace(b'"result"', b'"error":{"code":1,"message":"ignored"},"result"'),
        _REPLY.replace(b'"result"', b'"x":NaN,"result"'),
        _REPLY.replace(b'"content"', b'"isError":1,"content"'),
        _REPLY.replace(b'"content"', b'"isError":null,"content"'),
        _REPLY.replace(b'"type":"text"', b'"type":"image"'),
        _REPLY.replace(b'"ok"', b"0"),
        _REPLY.replace(b'"ok"}', b'"ok"},{"type":"audio"}'),
        _REPLY.replace(b'[{"type":"text","text":"ok"}]', b"[]"),
        _REPLY.replace(b'"content"', b'"structuredContent"'),
        b'{"jsonrpc":"2.0","id":"$id"}',
        b'{"jsonrpc":"2.0","id":"$id","result":null}',
        b'{"jsonrpc":"2.0","id":"$id","error":{"code":true,"message":"oops"}}',
        b'{"jsonrpc":"2.0","id":"$id","error":{"code":-1}}',
        b'{"jsonrpc":"2.0","id":"$id","error":null}',
        b"[" * 2000 + b"]" * 2000,
    ],
    ids=lambda value: value[:90].decode(errors="replace"),
)
async def test_invalid_rpc_payload(body: bytes) -> None:
    with pytest.raises(ProtocolFailure) as caught:
        await _read(body)
    assert caught.value.__cause__ is caught.value.__context__ is None


@pytest.mark.parametrize("media", ["", "application/octet-stream", "text/plain"])
async def test_rejects_unsupported_media_type(media: str) -> None:
    with pytest.raises(ProtocolFailure):
        await _read(_REPLY, media)


@pytest.mark.parametrize(
    "body",
    [
        b'{"jsonrpc":"2.0","id":"$id","error":{"code":-1,"message":"PRIVATE_MESSAGE"}}',
        _REPLY.replace(b'"content"', b'"isError":true,"content"').replace(b"ok", b"PRIVATE_BODY"),
    ],
)
async def test_declared_error_is_terminal_and_private(body: bytes) -> None:
    with pytest.raises(ProviderResponseFailure) as caught:
        await _read(body)
    failure = caught.value
    assert failure.status_code == 200 and not failure.retryable
    assert failure.diagnostics["category"] == "provider_response"
    assert failure.__cause__ is failure.__context__ is None
    assert "PRIVATE" not in repr((failure.args, failure.diagnostics, failure.safe_reason))


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("overflow", [False, True])
async def test_untruncated_reply_or_failover_before_decode(
    streamed: bool, overflow: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit = 8 * 1024 * 1024
    sent: list[str] = []
    decoded: list[str] = []
    closed: list[bool] = []
    decode = mcp._decode

    def track(response: httpx.Response, rpc_id: str, stage: str) -> str:
        decoded.append(response.request.headers["Authorization"])
        return decode(response, rpc_id, stage)

    monkeypatch.setattr(mcp, "_decode", track)

    class Chunks(httpx.AsyncByteStream):
        def __init__(self, body: bytes) -> None:
            self.body = body

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield self.body
            if overflow:
                yield b"\n"
                pytest.fail("read beyond overflow")

        async def aclose(self) -> None:
            closed.append(True)

    def respond(request: httpx.Request) -> httpx.Response:
        header = request.headers["Authorization"]
        sent.append(header)
        if header == "Bearer second":
            return tool_response(request, "recovered")
        body = _EVENT.replace(b"$id", read_call(request).id.encode())
        body = (body + b":").ljust(limit - 2, b" ") + b"\n\n"
        headers = {"Content-Type": _SSE}
        if streamed:
            return httpx.Response(200, headers=headers, stream=Chunks(body))
        return httpx.Response(200, headers=headers, content=body + (b"\n" if overflow else b""))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        executor = HttpExecutor(client, RetryPolicy(2, 0, 0, 3), provider_name="alphaxiv")
        pool = CredentialPool(
            "academic",
            "alphaxiv",
            [CredentialMember(SecretValue(key)) for key in ("first", "second")],
        )
        assert await pool.invoke(lambda key: _lookup(executor, key)) == (
            "recovered" if overflow else "ok"
        )
    assert closed == ([True] if streamed else [])
    assert sent == (["Bearer first", "Bearer second"] if overflow else ["Bearer first"])
    assert decoded == [sent[-1]]


async def test_compression_is_rejected_before_read() -> None:
    class Compressed(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            pytest.fail("compressed response read")
            yield b""

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=Compressed())

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(ProtocolFailure):
            await _lookup(HttpExecutor(client, RetryPolicy(2, 0, 0, 1), provider_name="alphaxiv"))


@pytest.mark.parametrize(
    "failure",
    [302, 400, 401, 402, 403, 404, 422, 408, 429, 503, "malformed", "network", "timeout", "tool"],
)
async def test_one_permit_per_physical_attempt_before_credential_failover(
    failure: int | str,
) -> None:
    clock = ManualClock()
    sends: list[tuple[ToolCall, float]] = []
    attempts = 2 if failure in (408, 429, 503, "malformed", "network", "timeout") else 1

    async def sleep(delay: float) -> None:
        await clock.advance_to(clock.now + delay)

    def respond(request: httpx.Request) -> httpx.Response:
        sends.append((read_call(request), clock.now))
        if request.headers["Authorization"] == "Bearer second":
            return tool_response(request, "ok")
        if failure == "network":
            raise httpx.ConnectError("private transport", request=request)
        if failure == "timeout":
            raise httpx.ReadTimeout("private timeout", request=request)
        if failure == "tool":
            return tool_response(request, "private tool error", is_error=True)
        if failure == "malformed":
            return httpx.Response(429, headers={"Retry-After": "invalid"})
        return httpx.Response(
            int(failure), headers={"Retry-After": "5", "Location": "https://other.test"}
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), follow_redirects=True
    ) as client:
        members = []
        gates = []
        for key, limit in (("first", attempts), ("second", 1)):
            gate = RateGate(
                ResolvedRatePolicy(windows=(ResolvedRateWindow(limit, 60),)),
                monotonic=clock.monotonic,
                sleep=sleep,
            )
            gates.append(gate)
            executor = HttpExecutor(
                client,
                RetryPolicy(2, 1, 1, 2),
                provider_name="alphaxiv",
                rate_gate=gate,
                monotonic=clock.monotonic,
                sleep=sleep,
            )
            members.append(CredentialMember((executor, SecretValue(key)), rate=gate))
        pool = CredentialPool("academic", "alphaxiv", members)
        async with asyncio.timeout(2):
            assert await pool.invoke(lambda pair: _lookup(*pair)) == "ok"

    delay = 1 if failure in ("malformed", "network", "timeout") else 5
    assert [t for _, t in sends] == ([0, delay, delay] if attempts == 2 else [0, 0])
    assert [gate.next_available_in_seconds() for gate in gates] == [60 - clock.now, 60]
    assert [call.request.headers["Authorization"] for call, _ in sends] == [
        *(["Bearer first"] * attempts),
        "Bearer second",
    ]
    assert len({call.id for call, _ in sends[:-1]}) == 1
    assert sends[0][0].id != sends[-1][0].id
    for call, _ in sends:
        assert call.request.url == _URL
        assert call.name == "lookup_paper" and call.arguments == {"query": "synthetic query"}


@pytest.mark.parametrize("phase", ["permit", "dispatch", "sse", "close", "backoff"])
async def test_cancelled_call_releases_capacity_before_next_call(phase: str) -> None:
    clock = ManualClock()
    entered = asyncio.Event()
    closed = asyncio.Event()
    sends: list[httpx.Request] = []

    async def wait(delay: float = 1) -> None:
        entered.set()
        await clock.sleep(delay)

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield _EVENT.replace(b"$id", read_call(sends[-1]).id.encode())
            if phase == "sse":
                await wait()

        async def aclose(self) -> None:
            closed.set()
            if phase == "close":
                await wait()

    async def respond(request: httpx.Request) -> httpx.Response:
        sends.append(request)
        if entered.is_set():
            return tool_response(request, "recovered")
        if phase == "dispatch":
            await wait()
        if phase == "backoff":
            return httpx.Response(503)
        return httpx.Response(200, headers={"Content-Type": _SSE}, stream=Stream())

    gate = RateGate(
        ResolvedRatePolicy(min_interval_seconds=1), monotonic=clock.monotonic, sleep=wait
    )
    capacity = CapacityGate(1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        executor = HttpExecutor(
            client,
            RetryPolicy(2, 1, 1, 5),
            provider_name="alphaxiv",
            rate_gate=gate,
            monotonic=clock.monotonic,
            sleep=wait,
        )
        pool = CredentialPool(
            "academic",
            "alphaxiv",
            [CredentialMember(executor, rate=gate, capacity=capacity)],
        )

        async def invoke(member: HttpExecutor) -> str:
            if phase == "permit":
                await gate.permit(timeout_seconds=0)
            return await _lookup(member)

        async with asyncio.timeout(2):
            pending = asyncio.create_task(pool.invoke(invoke))
            await entered.wait()
            assert capacity.in_use == 1
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert capacity.in_use == 0 and not clock.sleepers
            assert closed.is_set() == (phase in {"sse", "close"})
            assert len(sends) == (0 if phase == "permit" else 1)
            await clock.advance_to(10)
            assert await pool.invoke(_lookup) == "recovered"


async def test_expired_first_permit_does_not_send_or_retry() -> None:
    recorder = AlphaXivRecorder({"lookup_paper": "ok"})
    clock = ManualClock()
    gate = RateGate(ResolvedRatePolicy(min_interval_seconds=1), monotonic=clock.monotonic)
    await gate.permit(timeout_seconds=0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        executor = HttpExecutor(
            client, RetryPolicy(2, 0, 0, 5), provider_name="alphaxiv", rate_gate=gate
        )
        with initial_rate_budget(gate, SelectionBudget(0)), pytest.raises(ExecutionFailure) as exc:
            await _lookup(executor)
        assert exc.value.reason == "rate_limit_wait_timeout"
        assert not recorder.calls
        await clock.advance_to(1)
        assert await _lookup(executor) == "ok"
