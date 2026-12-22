import asyncio
import json
from pathlib import Path

import pytest
from mcp import types
from mcp.shared.exceptions import MCPError

from agent_search_gateway.cli import _request_from_args, build_parser
from agent_search_gateway.errors import DaemonUnavailable, ErrorCode
from agent_search_gateway.mcp.adapter import GatewayAdapter
from agent_search_gateway.models import (
    ErrorResponse,
    Request,
    SearchEntry,
    SearchRequest,
    SuccessResponse,
    URLFetchRequest,
)
from agent_search_gateway.paths import RuntimePaths
from tests.mcp._support import RecordingClient, gateway_client, successful_response


@pytest.fixture
def paths(tmp_path: Path) -> RuntimePaths:
    return RuntimePaths.from_home(tmp_path)


async def test_mcp_lists_only_search_and_fetch_with_nonnullable_search_fields(
    paths: RuntimePaths,
) -> None:
    rpc = RecordingClient()
    async with gateway_client(paths, rpc) as client:
        tools = (await client.list_tools()).tools

    assert sorted(tool.name for tool in tools) == ["fetch", "search"]
    assert rpc.calls == []
    for tool in tools:
        assert "outputSchema" not in tool.model_dump(by_alias=True, exclude_none=True)
        schema = tool.input_schema
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        description = (tool.description or "").lower()
        properties = schema["properties"]
        assert "options" in description and "secrets" in description
        if tool.name == "fetch":
            assert "http(s) url directly" in description and "text" in description
            assert "cache" in description
            assert "native or llm" in description and "provider name" in description
            assert schema["required"] == ["url"]
            assert set(properties) == {"url", "focus", "options"}
            assert properties["url"]["type"] == "string"
            assert properties["focus"]["default"] is None
            assert {item["type"] for item in properties["focus"]["anyOf"]} == {"string", "null"}
            assert properties["options"]["type"] == "object"
            assert properties["options"]["additionalProperties"] is True
            continue

        assert (
            "jsonl" in description and "provider name" in description and "interface" in description
        )
        assert "omitting interface" in description and "costs" in description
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
        assert set(entry["properties"]) == {"model", "extra_body", "interface"}
        assert entry["properties"]["interface"]["enum"] == ["web", "academic"]
        assert entry["properties"]["model"]["type"] == "string"
        assert entry["properties"]["extra_body"]["type"] == "object"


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
    async with gateway_client(paths, rpc) as client:
        with pytest.raises(MCPError) as rejected:
            await client.call_tool(name, arguments)
        assert rpc.calls == []
        recovered = await client.call_tool("fetch", {"url": "https://example.org/"})

    assert not recovered.is_error
    assert recovered.content == [types.TextContent(type="text", text="recovered")]
    assert rejected.value.code == types.INVALID_PARAMS
    assert rejected.value.message == (
        "Invalid tool arguments." if name in {"search", "fetch"} else "Unknown gateway tool."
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
            {"question": " p ", "providers": {"Alpha": [{"interface": "web", "model": " [] "}]}},
            SearchRequest(
                question="p", providers={"Alpha": (SearchEntry(" [] ", interface="web"),)}
            ),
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
    async with gateway_client(paths, rpc) as client:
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
            {"P": [{"interface": "web", "extra_body": {"nested": {"flags": [False, 0, None]}}}]},
            {
                "P": (
                    SearchEntry(
                        extra_body={"nested": {"flags": [False, 0, None]}}, interface="web"
                    ),
                )
            },
        ),
        (
            {
                "P": [{"interface": "academic", "extra_body": {"P": {"filter": "year"}}}],
                "p": [{"interface": "academic"}],
            },
            {
                "P": (SearchEntry(extra_body={"P": {"filter": "year"}}, interface="academic"),),
                "p": (SearchEntry(interface="academic"),),
            },
        ),
        (
            {
                "P": [
                    {"interface": "web", "model": "m", "extra_body": {"temperature": 0}},
                    {"interface": "web", "extra_body": {}},
                ]
            },
            {
                "P": (
                    SearchEntry("m", {"temperature": 0}, interface="web"),
                    SearchEntry(extra_body={}, interface="web"),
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
    assert _request_from_args(build_parser().parse_args(argv)) == request
    rpc = RecordingClient(successful_response(paths, "search", "ok"))
    async with gateway_client(paths, rpc) as client:
        result = await client.call_tool(
            "search", {"question": "q", "providers": providers, "include_others": True}
        )
    assert not result.is_error
    assert rpc.calls == [(paths.socket_file, request)]


async def test_fetch_options_match_cli_request(paths: RuntimePaths) -> None:
    options: dict[str, dict[str, object]] = {"P": {"fields": ["x"]}}
    url = "https://example.org/"
    argv = ["fetch", url, "--options", json.dumps(options)]
    expected = URLFetchRequest(url, options=options)
    assert _request_from_args(build_parser().parse_args(argv)) == expected
    rpc = RecordingClient(SuccessResponse("ok"))
    async with gateway_client(paths, rpc) as client:
        result = await client.call_tool("fetch", {"url": url, "options": options})
    assert not result.is_error
    assert rpc.calls == [(paths.socket_file, expected)]


async def test_empty_search_is_a_business_error(paths: RuntimePaths) -> None:
    rpc = RecordingClient()
    async with gateway_client(paths, rpc) as client:
        result = await client.call_tool("search", {})
    assert result.is_error
    assert result.content == [
        types.TextContent(type="text", text="empty_query: Provide keywords or a question")
    ]
    assert not rpc.calls


_PRIVATE = "synthetic-secret /synthetic/private/path"


async def assert_failure_then_recovery(
    paths: RuntimePaths, rpc: RecordingClient, expected_message: str
) -> None:
    async with gateway_client(paths, rpc) as client:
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
    async with gateway_client(paths, rpc) as client:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(client.call_tool("search", {"question": "cancel"}), 5)
    assert len(rpc.calls) == 1


async def test_validation_discards_private_input_before_sdk_serialization(
    paths: RuntimePaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The SDK recreates the error on the client side, hiding any server-side chain.
    raised: list[MCPError] = []

    def capture(code: int, message: str) -> MCPError:
        error = MCPError(code, message)
        raised.append(error)
        return error

    monkeypatch.setattr("agent_search_gateway.mcp.server.MCPError", capture)
    rpc = RecordingClient()
    arguments = {"question": "q", "providers": {"private-selector": [{"model": ["private"]}]}}
    async with gateway_client(paths, rpc) as client:
        with pytest.raises(MCPError) as caught:
            await client.call_tool("search", arguments)
    assert not rpc.calls
    assert caught.value.message == "Invalid tool arguments."
    (error,) = raised
    assert error.code == types.INVALID_PARAMS
    assert error.__cause__ is error.__context__ is None
