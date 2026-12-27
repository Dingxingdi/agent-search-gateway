import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from mcp import types
from mcp.shared.exceptions import MCPError

from agent_search_gateway.cli.parser import build_parser, request_from_args
from agent_search_gateway.contracts.requests import (
    FetchInstanceOverride,
    FetchOverrides,
    Request,
    SearchEntry,
    SearchRequest,
    URLFetchRequest,
)
from agent_search_gateway.contracts.results import ErrorResponse, SuccessResponse
from agent_search_gateway.daemon.protocol import encode_response
from agent_search_gateway.daemon.socket_probe import SocketProbeResult, SocketState
from agent_search_gateway.daemon.status import StatusObservation
from agent_search_gateway.errors import DaemonUnavailable, ErrorCode
from agent_search_gateway.mcp.adapter import GatewayAdapter
from agent_search_gateway.storage.paths import RuntimePaths
from tests.mcp._support import RecordingClient, instance_client, successful_response, unix_peer


@pytest.fixture
def paths(tmp_path: Path) -> RuntimePaths:
    return RuntimePaths.from_home(tmp_path)


async def test_mcp_status_reports_missing_socket_without_starting_daemon(mcp_home: Path) -> None:
    paths = RuntimePaths.from_home(mcp_home)
    rpc = RecordingClient(AssertionError("unexpected business request"))
    async with instance_client(paths, rpc) as client:
        result = await client.call_tool("status", {})

    assert not result.is_error and result.structured_content is None
    (block,) = result.content
    assert isinstance(block, types.TextContent)
    assert json.loads(block.text) == {"running": False, "providers": {}}
    assert not rpc.calls
    assert not list(mcp_home.iterdir())


async def test_tool_examples_accept_instance_and_reject_retired_fields(paths: RuntimePaths) -> None:
    rpc = RecordingClient(successful_response(paths, "search", "row"))
    async with instance_client(paths, rpc) as client:
        tools = {tool.name: tool.input_schema for tool in (await client.list_tools()).tools}
        assert set(tools) == {"search", "fetch", "status"}
        providers = tools["search"]["properties"]["providers"]["examples"][0]
        assert providers == {"tavily": [{"instance": "deep", "extra_body": {"max_results": 5}}]}
        search = {"question": "Which studies evaluate retrieval?", "providers": providers}
        assert not (await client.call_tool("search", search)).is_error
        rpc.response = SuccessResponse("page")
        options = tools["fetch"]["properties"]["options"]["examples"][0]
        assert options == {
            "tavily": {
                "extra_body": {"format": "markdown"},
                "instances": {"advanced": {"extra_body": {"format": "text"}}},
            }
        }
        url = "https://example.org/article"
        assert not (await client.call_tool("fetch", {"url": url, "options": options})).is_error
        for name, arguments in (
            ("search", {"question": "q", "providers": {"P": [{"interface": "web"}]}}),
            ("search", {"question": "q", "providers": {"P": [{"model": "private"}]}}),
            ("fetch", {"url": url, "options": {"tavily": {"format": "text"}}}),
        ):
            with pytest.raises(MCPError) as rejected:
                await client.call_tool(name, arguments)
            assert rejected.value.code == types.INVALID_PARAMS
            assert "status" in rejected.value.message and "instance" in rejected.value.message
        assert rpc.calls == [
            (
                paths.socket_file,
                SearchRequest(
                    question="Which studies evaluate retrieval?",
                    providers={"tavily": (SearchEntry("deep", {"max_results": 5}),)},
                ),
            ),
            (
                paths.socket_file,
                URLFetchRequest(
                    url,
                    options={
                        "tavily": FetchOverrides(
                            {"format": "markdown"},
                            {"advanced": FetchInstanceOverride({"format": "text"})},
                        )
                    },
                ),
            ),
        ]

        rpc.response = ErrorResponse(ErrorCode.BAD_REQUEST, "private")
        unknown = {"question": "q", "providers": {"P": [{"instance": "private-instance"}]}}
        result = await client.call_tool("search", unknown)
        assert result.is_error and "bad_request" in str(result.content)
        assert "private" not in str(result.content)
        assert "instance" in str(result.content) and "status" in str(result.content)
        assert len(rpc.calls) == 3
        assert rpc.calls[-1][1] == SearchRequest(
            question="q", providers={"P": (SearchEntry("private-instance"),)}
        )


@pytest.mark.parametrize("state", ["offline", "no-environment", "malformed-config"])
async def test_mcp_lists_three_tools_with_nonnullable_search_fields(
    paths: RuntimePaths, state: str
) -> None:
    if state != "offline":
        paths.config_file.parent.mkdir(parents=True)
        config = "[broken" if state == "malformed-config" else "[providers.private_alias]"
        paths.config_file.write_text(config, encoding="utf-8")
    rpc = RecordingClient()
    with (
        patch.dict("os.environ", clear=state == "no-environment"),
        patch.object(Path, "open", side_effect=AssertionError("configuration read")) as opened,
        patch("socket.socket.connect", side_effect=AssertionError("socket connection")) as socket,
        patch("httpx.AsyncClient.send", side_effect=AssertionError("upstream request")) as send,
        patch(
            "agent_search_gateway.mcp.adapter.read_status",
            side_effect=AssertionError("unexpected status query"),
        ) as reader,
    ):
        async with instance_client(paths, rpc) as client:
            tools = (await client.list_tools()).tools

    for spy in (opened, socket, send, reader):
        spy.assert_not_called()
    assert "private_alias" not in repr(tools)
    assert sorted(tool.name for tool in tools) == ["fetch", "search", "status"]
    assert rpc.calls == []
    for tool in tools:
        assert "outputSchema" not in tool.model_dump(by_alias=True, exclude_none=True)
        schema = tool.input_schema
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        description = (tool.description or "").lower()
        properties = schema["properties"]
        if tool.name == "status":
            assert schema == {"type": "object", "properties": {}, "additionalProperties": False}
            for term in (
                "read-only",
                "no upstream",
                "quota",
                "restart",
                "multiple paid calls",
                "protocol",
                "endpoint",
                "model",
                "instances",
            ):
                assert term in description
            continue
        assert "options" in description and "secrets" in description
        if tool.name == "fetch":
            assert "http(s) url directly" in description and "text" in description
            assert "cache" in description
            assert "native or llm" in properties["options"]["description"].lower()
            for term in ("earlier candidate", "in-flight", "dependency failure", "unavailable"):
                assert term in description
            assert schema["required"] == ["url"]
            assert set(properties) == {"url", "focus", "options"}
            assert properties["url"]["type"] == "string"
            assert properties["focus"]["default"] is None
            assert {item["type"] for item in properties["focus"]["anyOf"]} == {"string", "null"}
            assert properties["options"]["type"] == "object"
            ref = properties["options"]["additionalProperties"]["$ref"]
            provider = schema["$defs"][ref.split("/")[-1]]
            assert provider["additionalProperties"] is False and not provider.get("required")
            assert set(provider["properties"]) == {"extra_body", "instances"}
            assert provider["properties"]["extra_body"]["type"] == "object"
            instances = provider["properties"]["instances"]
            assert "enum" not in instances and "propertyNames" not in instances
            instance = schema["$defs"][instances["additionalProperties"]["$ref"].split("/")[-1]]
            assert instance["additionalProperties"] is False and not instance.get("required")
            assert set(instance["properties"]) == {"extra_body"}
            assert instance["properties"]["extra_body"]["type"] == "object"
            continue

        for term in (
            "jsonl",
            "empty string",
            "generated",
            "instance",
            "repeated",
            "retry",
            "cost",
            "skips",
        ):
            assert term in description
        assert "unlisted" in properties["include_others"]["description"]
        assert not schema.get("required")
        assert set(properties) == {"keywords", "question", "providers", "include_others"}
        terms = properties["keywords"]
        assert terms["type"] == "array" and terms["minItems"] == 1
        assert terms["items"]["type"] == "string"
        assert properties["question"]["type"] == "string"
        assert properties["include_others"]["type"] == "boolean"
        providers = properties["providers"]
        assert providers["type"] == "object" and providers["minProperties"] == 1
        calls = providers["additionalProperties"]
        assert calls["type"] == "array" and calls["minItems"] == 1
        entry = schema["$defs"][calls["items"]["$ref"].split("/")[-1]]
        assert entry["type"] == "object" and entry["additionalProperties"] is False
        assert not entry.get("required")
        assert set(entry["properties"]) == {"instance", "extra_body"}
        instance = entry["properties"]["instance"]
        assert instance["type"] == "string" and "enum" not in instance
        assert "Omit" in instance["description"] and "status" in instance["description"]
        assert entry["properties"]["extra_body"]["type"] == "object"


_INVALID_FETCH_ROWS: tuple[object, ...] = (
    {"extra_body": None},
    {"extra_body": []},
    {"instances": []},
    {"instances": None},
    {"instances": {"pilot": None}},
    {"instances": {"pilot": {"extra_body": "private-marker"}}},
    {"instances": {"pilot": {"model": "private-marker"}}},
    {"instances": {" ": {}}},
)


_INVALID_CALLS: tuple[object, ...] = (
    None,
    {},
    [],
    [None],
    [True],
    [[], {}],
    [{"interface": None}],
    [{"interface": "fetch"}],
    [{"interface": []}],
    [{"instance": None}],
    [{"instance": 1}],
    [{"instance": " "}],
    [{"model": None}],
    [{"model": " "}],
    [{"model": 1}],
    [{"extra_body": None}],
    [{"extra_body": []}],
    [{"extra_body": "private-marker"}],
    [{}, {"private-marker": 1}],
)


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("private-marker-tool", {}),
        ("status", {"private-marker": False}),
        ("status", {"url": "https://example.org/"}),
        ("keyword_search", {"query": "q"}),
        ("paper_search", {"query": "q"}),
        ("llm_search", {"prompt": "p"}),
        ("agent_search", {"prompt": "p"}),
        ("url_fetch", {"url": "https://example.org/"}),
        *(
            ("search", {"question": "q", field: "private-marker"})
            for field in ("query", "prompt", "scope", "provider", "model", "options", "extra")
        ),
        *(
            ("search", {"question": "q", field: None})
            for field in ("keywords", "question", "providers", "include_others")
        ),
        *(("search", {"keywords": item}) for item in ("q", [], [True], [12], [None], [" "])),
        ("search", {"question": []}),
        *(("search", {"question": item}) for item in (12, True, " ")),
        *(("search", {"question": "q", "include_others": item}) for item in ("true", 1, 0)),
        ("search", {"question": "q", "providers": {}}),
        ("search", {"question": "q", "providers": []}),
        ("search", {"question": "q", "providers": {" ": [{}]}}),
        ("search", {"question": "q", "providers": {"llm:P": [{}]}}),
        *(("search", {"question": "q", "providers": {"P": calls}}) for calls in _INVALID_CALLS),
        ("fetch", {"url": "https://example.org/", "options": {"value": "private-marker"}}),
        *(
            ("fetch", {"url": "https://example.org/", "options": {"P": row}})
            for row in _INVALID_FETCH_ROWS
        ),
        ("fetch", {"url": "https://example.org/", "options": None}),
        ("fetch", {"url": "https://example.org/", "focus": False}),
        ("fetch", {"url": "https://example.org/", "provider": None}),
        ("fetch", {"url": "https://example.org/", "model": "private-marker"}),
        ("fetch", {"url": None}),
        ("fetch", {}),
    ],
)
async def test_schema_rejects_invalid_calls_before_rpc(
    paths: RuntimePaths, name: str, arguments: dict[str, object]
) -> None:
    rpc = RecordingClient(SuccessResponse("recovered"))
    async with instance_client(paths, rpc) as client:
        with pytest.raises(MCPError) as rejected:
            await client.call_tool(name, arguments)
        assert rpc.calls == []
        recovered = await client.call_tool("fetch", {"url": "https://example.org/"})

    assert not recovered.is_error
    assert recovered.content == [types.TextContent(type="text", text="recovered")]
    assert rejected.value.code == types.INVALID_PARAMS
    assert rejected.value.message == (
        "Invalid tool arguments."
        " Use status to choose an instance. Model and interface are display fields only."
        if name in {"search", "fetch"}
        else "Invalid tool arguments."
        if name == "status"
        else "Unknown gateway tool."
    )
    assert "private-marker" not in rejected.value.message
    assert "Traceback" not in rejected.value.message
    assert rejected.value.data is None


@pytest.mark.parametrize(
    ("name", "arguments", "expected"),
    [
        (
            "search",
            {"keywords": [" q ", " null ", " [] "]},
            SearchRequest(keywords=("q", "null", "[]")),
        ),
        (
            "search",
            {"question": " p ", "providers": {"Alpha": [{"instance": " [] "}]}},
            SearchRequest(question=" p ", providers={"Alpha": (SearchEntry(" [] "),)}),
        ),
        (
            "fetch",
            {"url": "https://example.org/", "focus": " null "},
            URLFetchRequest("https://example.org/", "null"),
        ),
        (
            "fetch",
            {"url": "https://example.org/", "focus": " [] "},
            URLFetchRequest("https://example.org/", "[]"),
        ),
    ],
)
@pytest.mark.parametrize("text", [' {"title":"雪"}\r\n{"url":"https://example.org/"}\n', ""])
async def test_literal_strings_and_exact_result_for_each_tool(
    paths: RuntimePaths, name: str, arguments: dict[str, object], expected: Request, text: str
) -> None:
    rpc = RecordingClient(successful_response(paths, name, text))
    async with instance_client(paths, rpc) as client:
        result = await client.call_tool(name, arguments)

    assert rpc.calls == [(paths.socket_file, expected)]
    assert result.model_dump(
        include={"content", "is_error", "structured_content"}, by_alias=True, exclude_none=True
    ) == {
        "content": [{"type": "text", "text": text}],
        "isError": False,
    }


@pytest.mark.parametrize(
    ("providers", "expected"),
    [
        (
            {"P": [{"instance": "web", "extra_body": {"nested": {"flags": [False, 0, None]}}}]},
            {
                "P": (
                    SearchEntry(extra_body={"nested": {"flags": [False, 0, None]}}, instance="web"),
                )
            },
        ),
        (
            {
                "P": [{"instance": "academic", "extra_body": {"P": {"filter": "year"}}}],
                "p": [{"instance": "academic"}],
            },
            {
                "P": (SearchEntry(extra_body={"P": {"filter": "year"}}, instance="academic"),),
                "p": (SearchEntry(instance="academic"),),
            },
        ),
        (
            {
                "P": [
                    {"instance": "m", "extra_body": {"temperature": 0}},
                    {"instance": "web", "extra_body": {}},
                ]
            },
            {
                "P": (
                    SearchEntry("m", {"temperature": 0}),
                    SearchEntry(extra_body={}, instance="web"),
                )
            },
        ),
    ],
)
async def test_search_options_match_cli_request(
    paths: RuntimePaths,
    providers: dict[str, object],
    expected: dict[str, tuple[SearchEntry, ...]],
) -> None:
    argv = ["search", "--question", "q", "--providers", json.dumps(providers), "--include-others"]
    request = SearchRequest(question="q", providers=expected, include_others=True)
    assert request_from_args(build_parser().parse_args(argv)) == request
    rpc = RecordingClient(successful_response(paths, "search", "ok"))
    async with instance_client(paths, rpc) as client:
        result = await client.call_tool(
            "search", {"question": "q", "providers": providers, "include_others": True}
        )
    assert not result.is_error
    assert rpc.calls == [(paths.socket_file, request)]


async def test_fetch_options_match_cli_request(paths: RuntimePaths) -> None:
    options = {
        "P": {
            "extra_body": {"fields": ["x"]},
            "instances": {"solo": {"extra_body": {"format": "text"}}},
        }
    }
    url = "https://example.org/"
    argv = ["fetch", url, "--options", json.dumps(options)]
    expected = URLFetchRequest(
        url,
        options={
            "P": FetchOverrides(
                {"fields": ["x"]}, {"solo": FetchInstanceOverride({"format": "text"})}
            )
        },
    )
    assert request_from_args(build_parser().parse_args(argv)) == expected
    rpc = RecordingClient(SuccessResponse("ok"))
    async with instance_client(paths, rpc) as client:
        result = await client.call_tool("fetch", {"url": url, "options": options})
    assert not result.is_error
    assert rpc.calls == [(paths.socket_file, expected)]


async def test_empty_search_is_a_business_error(paths: RuntimePaths) -> None:
    rpc = RecordingClient()
    async with instance_client(paths, rpc) as client:
        result = await client.call_tool("search", {})
        omitted = await client.call_tool("search")
        assert omitted.is_error and omitted.content == result.content
    assert result.is_error
    assert result.content == [
        types.TextContent(type="text", text="empty_query: Provide keywords or a question")
    ]
    assert not rpc.calls


_PRIVATE = "synthetic-secret /synthetic/private/path"


@pytest.mark.parametrize(
    "providers",
    [
        {},
        {
            '  雪\n"\x1b[31m ': {
                "type": "native",
                "instances": {"deep": {"interface": "web", "endpoint": "search"}},
            },
            "Case": {
                "type": "llm",
                "instances": {
                    "papers": {
                        "interface": "academic",
                        "protocol": "openai",
                        "endpoint": "chat_completions",
                        "model": 'M\n"雪',
                    }
                },
            },
            "case": {"type": "agent", "instances": {"default": {"interface": "fetch"}}},
        },
    ],
)
async def test_status_preserves_valid_inventory(
    paths: RuntimePaths, providers: dict[str, object]
) -> None:
    rpc = RecordingClient()
    payload = {"running": True, "providers": providers}
    async with (
        asyncio.timeout(5),
        unix_peer(paths) as (isolated, connections),
        instance_client(isolated, rpc) as client,
        asyncio.TaskGroup() as tasks,
    ):
        call = tasks.create_task(client.call_tool("status"))
        reader, writer = await connections.get()
        assert json.loads(await reader.readline()) == {"type": "status"}
        writer.write(encode_response(SuccessResponse(json.dumps(payload))))
        await writer.drain()
        result = await call
        assert not result.is_error and result.structured_content is None
        (block,) = result.content
        assert isinstance(block, types.TextContent)
        assert json.loads(block.text) == payload
        assert await reader.read() == b""
        assert connections.empty() and not rpc.calls


_INDETERMINATE = "Unable to determine gateway status. Check the local daemon."
_UNAVAILABLE = (
    "Provider list unavailable. "
    "Check that CLI, MCP server and daemon versions match. "
    "Check which Agent instances are enabled before restarting the daemon."
)


@pytest.mark.parametrize(
    ("outcome", "message"),
    [
        (SocketState.REFUSED, _INDETERMINATE),
        (SocketState.NOT_SOCKET, _INDETERMINATE),
        (SocketState.TIMEOUT, _INDETERMINATE),
        (SocketState.OS_ERROR, _INDETERMINATE),
        (SocketState.LIVE, _UNAVAILABLE),
        (RuntimeError(_PRIVATE), "Unexpected gateway tool failure."),
    ],
)
async def test_status_failure_and_subsequent_fetch(
    paths: RuntimePaths,
    monkeypatch: pytest.MonkeyPatch,
    outcome: SocketState | RuntimeError,
    message: str,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async def observe(socket_file: Path) -> StatusObservation:
        assert socket_file == paths.socket_file
        if isinstance(outcome, RuntimeError):
            raise outcome
        return StatusObservation(SocketProbeResult(outcome, reason=_PRIVATE), None)

    monkeypatch.setattr("agent_search_gateway.mcp.adapter.read_status", observe)
    rpc = RecordingClient(SuccessResponse("recovered"))
    async with instance_client(paths, rpc) as client:
        failure = await client.call_tool("status", {})
        assert failure.is_error and failure.structured_content is None
        assert failure.content == [types.TextContent(type="text", text=message)]
        assert not rpc.calls
        recovered = await client.call_tool("fetch", {"url": "https://example.org/"})
        assert not recovered.is_error
        assert recovered.content == [types.TextContent(type="text", text="recovered")]
    captured = capsys.readouterr()
    assert not captured.out
    assert "synthetic-secret" not in caplog.text + captured.err
    assert "/synthetic/private/path" not in caplog.text + captured.err


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (encode_response(ErrorResponse(ErrorCode.BAD_REQUEST, _PRIVATE)), _UNAVAILABLE),
        (
            encode_response(ErrorResponse(ErrorCode.DAEMON_SHUTTING_DOWN, _PRIVATE)),
            "daemon_shutting_down: The daemon is shutting down.",
        ),
        (encode_response(SuccessResponse(_PRIVATE)), _UNAVAILABLE),
        (
            encode_response(
                SuccessResponse(
                    '{"running":true,"providers":{"private-marker":{"type":"llm","instances":'
                    '{"papers":{"interface":"academic","model":"old"}}}}}'
                )
            ),
            _UNAVAILABLE,
        ),
        (
            encode_response(SuccessResponse('{"running":true,"providers":{"old":["web"]}}')),
            _UNAVAILABLE,
        ),
        (
            encode_response(
                SuccessResponse(
                    json.dumps(
                        {
                            "running": True,
                            "providers": {
                                "public": {
                                    "type": "agent",
                                    "instances": {"default": {"interface": "web"}},
                                },
                                "synthetic-secret": {
                                    "type": "llm",
                                    "instances": {
                                        "hidden": {"interface": "processing", "model": "m"}
                                    },
                                },
                            },
                        }
                    )
                )
            ),
            _UNAVAILABLE,
        ),
        (b"synthetic-secret\n", _UNAVAILABLE),
        (b"", _UNAVAILABLE),
    ],
)
async def test_status_peer_failure(
    paths: RuntimePaths,
    reply: bytes,
    message: str,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rpc = RecordingClient()
    async with (
        asyncio.timeout(5),
        unix_peer(paths) as (isolated, connections),
        instance_client(isolated, rpc) as client,
        asyncio.TaskGroup() as tasks,
    ):
        call = tasks.create_task(client.call_tool("status", {}))
        reader, writer = await connections.get()
        assert json.loads(await reader.readline()) == {"type": "status"}
        writer.write(reply)
        await writer.drain()
        writer.close()
        result = await call
        assert result.is_error and result.structured_content is None
        assert result.content == [types.TextContent(type="text", text=message)]
        assert connections.empty() and not rpc.calls
    captured = capsys.readouterr()
    assert "synthetic-secret" not in caplog.text + captured.out + captured.err
    assert "/synthetic/private/path" not in caplog.text + captured.out + captured.err


async def assert_failure_then_recovery(
    paths: RuntimePaths, rpc: RecordingClient, expected_message: str
) -> None:
    async with instance_client(paths, rpc) as client:
        result = await client.call_tool("search", {"question": _PRIVATE})
        rpc.response = SuccessResponse("recovered")
        recovered = await client.call_tool("fetch", {"url": "https://example.org/"})

    assert result.is_error
    assert len(result.content) == 1
    block = result.content[0]
    assert isinstance(block, types.TextContent)
    assert expected_message in block.text.lower()
    assert result.model_dump(
        include={"content", "is_error", "structured_content"}, by_alias=True, exclude_none=True
    ) == {
        "content": [{"type": "text", "text": block.text}],
        "isError": True,
    }
    for private in (
        "synthetic-secret",
        "/synthetic/private/path",
        str(paths.results_dir),
        "Traceback",
    ):
        assert private not in block.text
    assert not recovered.is_error
    assert recovered.content == [types.TextContent(type="text", text="recovered")]


@pytest.mark.parametrize(
    ("response", "message"),
    [
        *((ErrorResponse(code, _PRIVATE), code.value) for code in ErrorCode),
        (DaemonUnavailable(_PRIVATE), "agent-search-gateway start"),
        (RuntimeError(_PRIVATE), "unexpected"),
    ],
)
async def test_business_error_and_subsequent_call(
    paths: RuntimePaths,
    response: ErrorResponse | Exception,
    message: str,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rpc = RecordingClient(response)
    await assert_failure_then_recovery(paths, rpc, message)
    assert len(rpc.calls) == 2
    diagnostics = [
        r.getMessage() for r in caplog.records if r.name.startswith("agent_search_gateway")
    ]
    diagnostics.extend(capsys.readouterr().err.splitlines())
    assert len(diagnostics) == int(isinstance(response, RuntimeError))
    for line in diagnostics:
        assert "synthetic-secret" not in line
        assert "/synthetic/private/path" not in line
        assert "Traceback" not in line


async def test_missing_result_and_subsequent_call(paths: RuntimePaths) -> None:
    paths.results_dir.mkdir(parents=True)
    rpc = RecordingClient(SuccessResponse(str(paths.results_dir / "search-1234abcd.jsonl")))
    await assert_failure_then_recovery(paths, rpc, "result unavailable")
    assert len(rpc.calls) == 2


async def test_unexpected_server_error_and_subsequent_call(
    paths: RuntimePaths, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def fail(self: GatewayAdapter, fields: object) -> str:
        raise RuntimeError(_PRIVATE)

    monkeypatch.setattr(GatewayAdapter, "search", fail)
    rpc = RecordingClient()
    await assert_failure_then_recovery(paths, rpc, "unexpected")
    assert len(rpc.calls) == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert len(captured.err.splitlines()) == 1
    assert "synthetic-secret" not in captured.err
    assert "/synthetic/private/path" not in captured.err
    assert "Traceback" not in captured.err


async def test_cancelled_call_propagates_without_tool_result(paths: RuntimePaths) -> None:
    rpc = RecordingClient()
    async with instance_client(paths, rpc) as client:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(client.call_tool("search", {"question": "cancel"}), 5)
    assert len(rpc.calls) == 1


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("search", {"question": "q", "providers": {"private-selector": [{"model": ["private"]}]}}),
        ("status", {"private-selector": ["private"]}),
        (
            "fetch",
            {
                "url": "https://example.org/",
                "options": {"P": {"instances": {"private": {"raw": "private"}}}},
            },
        ),
    ],
)
async def test_validation_discards_private_input_before_sdk_serialization(
    paths: RuntimePaths,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    arguments: dict[str, object],
) -> None:
    # The SDK recreates the error on the client side, hiding any server-side chain.
    raised: list[MCPError] = []

    def capture(code: int, message: str) -> MCPError:
        error = MCPError(code, message)
        raised.append(error)
        return error

    monkeypatch.setattr("agent_search_gateway.mcp.server.MCPError", capture)
    rpc = RecordingClient()
    async with instance_client(paths, rpc) as client:
        with pytest.raises(MCPError) as caught:
            await client.call_tool(name, arguments)
    assert not rpc.calls
    assert caught.value.message == (
        "Invalid tool arguments."
        if name == "status"
        else "Invalid tool arguments."
        " Use status to choose an instance. Model and interface are display fields only."
    )
    (error,) = raised
    assert error.code == types.INVALID_PARAMS
    assert error.__cause__ is error.__context__ is None
