"""Shared real-transport contracts and STDIO-specific process checks."""

import asyncio
import json
from pathlib import Path

import pytest
from mcp import types
from mcp.shared.exceptions import MCPError

from agent_search_gateway.daemon import ForegroundDaemon
from agent_search_gateway.errors import ErrorCode
from agent_search_gateway.models import (
    ErrorResponse,
    Request,
    SearchEntry,
    SearchRequest,
    SuccessResponse,
    URLFetchRequest,
)
from agent_search_gateway.paths import RuntimePaths
from agent_search_gateway.protocol import decode_request_frame, encode_response
from tests.acceptance.test_gateway_workflows import _filtering_cli, _running_daemon
from tests.mcp._support import (
    ClientMode,
    Frontend,
    captured_stdio,
    socket_peer,
    successful_response,
)
from tests.support.acceptance import build_acceptance_runtime


@pytest.mark.parametrize("args", [(), ("--transport", "stdio")], ids=["default", "explicit"])
async def test_stdio_lifecycle(mcp_home: Path, args: tuple[str, ...]) -> None:
    paths = RuntimePaths.from_home(mcp_home)
    runtime = build_acceptance_runtime(paths)
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
    async with asyncio.timeout(20), _running_daemon(daemon) as running:
        with captured_stdio(mcp_home, *args) as capture:
            async with capture.client as client:
                result = await client.call_tool(
                    "search",
                    {
                        "keywords": ["find article"],
                        "providers": {"keyword": [{"interface": "web"}]},
                    },
                )
                assert "Keyword abstract" in _text(result)

            assert capture.process is not None and capture.process.get_returncode() == 0
            assert capture.stdout.endswith(b"\n")
            for line in bytes(capture.stdout).split(b"\n")[:-1]:
                types.jsonrpc_message_adapter.validate_json(line, by_name=False)
            assert str(mcp_home).encode() not in capture.stdout
            capture.stderr.seek(0)
            assert "Traceback" not in capture.stderr.read()

        assert not running.done()
        code, output, errors = await _filtering_cli(
            paths,
            [
                "search",
                "--keywords",
                "still running",
                "--providers",
                '{"keyword":[{"interface":"web"}]}',
            ],
        )
        assert code == 0 and errors == ""
        assert "Keyword abstract" in Path(output.strip()).read_text(encoding="utf-8")

    assert not paths.socket_file.exists()


def _text(result: types.CallToolResult, *, error: bool = False) -> str:
    assert result.is_error is error
    assert result.structured_content is None
    assert len(result.content) == 1
    item = result.content[0]
    assert isinstance(item, types.TextContent)
    return item.text


def _assert_schemas(tools: list[types.Tool]) -> None:
    assert sorted(tool.name for tool in tools) == ["fetch", "search"]
    for tool in tools:
        schema = tool.input_schema
        properties = schema["properties"]
        assert schema["type"] == "object" and schema["additionalProperties"] is False
        assert tool.output_schema is None
        if tool.name == "fetch":
            description = tool.description or ""
            assert "HTTP(S) URL directly" in description
            assert "optionally" in description and "focus" in description
            assert schema["required"] == ["url"] and properties["url"]["type"] == "string"
            assert set(properties) == {"url", "focus", "options"}
            assert properties["options"]["type"] == "object"
            assert properties["focus"]["default"] is None
            assert {option["type"] for option in properties["focus"]["anyOf"]} == {"string", "null"}
        else:
            assert set(properties) == {"keywords", "question", "providers", "include_others"}
            assert not schema.get("required")
            assert properties["keywords"]["minItems"] == 1
            assert properties["providers"]["minProperties"] == 1
            assert properties["providers"]["additionalProperties"]["minItems"] == 1
            assert properties["question"]["type"] == "string"
            assert properties["include_others"]["type"] == "boolean"


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_transport_recovery_and_handshake(
    frontend: Frontend, mcp_home: Path, mode: ClientMode
) -> None:
    paths = RuntimePaths.from_home(mcp_home)
    arguments = {"keywords": ["find article"], "providers": {"keyword": [{"interface": "web"}]}}
    async with asyncio.timeout(25), frontend(mode) as client:
        if mode == "legacy":
            assert client.protocol_version == "2025-11-25"
        _assert_schemas((await client.list_tools()).tools)
        missing = await client.call_tool("search", arguments)
        assert "agent-search-gateway start" in _text(missing, error=True)
        assert list(mcp_home.iterdir()) == []

        runtime = build_acceptance_runtime(paths)
        daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
        async with _running_daemon(daemon):
            fetch_args = {"url": "https://example.com/article"}
            assert _text(await client.call_tool("fetch", fetch_args)) == "Full article content"
            assert runtime.fetch_provider.calls == [fetch_args["url"]]
            search = await client.call_tool("search", arguments)
            (written,) = paths.results_dir.glob("search-*.jsonl")
            original = written.read_bytes().decode("utf-8")
            assert json.loads(original) == {
                "type": "web",
                "url": fetch_args["url"],
                "abstract": "Keyword abstract",
            }
            assert _text(search) == original
            assert _text(await client.call_tool("fetch", fetch_args)) == "Full article content"
            assert len(runtime.fetch_provider.calls) == 1


async def test_transport_tool_call_contract(frontend: Frontend, mcp_home: Path) -> None:
    paths = RuntimePaths.from_home(mcp_home)
    paths.socket_file.parent.mkdir(parents=True, exist_ok=True)
    large = '{"abstract":"雪' + "x" * (1024 * 1024) + '"}\r\n'
    assert len(large.encode("utf-8")) > 1024 * 1024
    canonical = {
        "keywords": ["GRPO", "DAPO"],
        "question": "Compare the published evidence on GRPO and DAPO",
        "providers": {
            "tavily": [{"interface": "web", "extra_body": {"max_results": 8}}],
            "arxiv": [{"interface": "academic"}],
            "main": [
                {"interface": "web", "model": "small"},
                {"interface": "web", "model": "large"},
            ],
        },
        "include_others": False,
    }
    cases: list[tuple[str, dict[str, object], Request, str]] = [
        (
            "search",
            canonical,
            SearchRequest(
                ("GRPO", "DAPO"),
                "Compare the published evidence on GRPO and DAPO",
                {
                    "tavily": (SearchEntry(extra_body={"max_results": 8}, interface="web"),),
                    "arxiv": (SearchEntry(interface="academic"),),
                    "main": (
                        SearchEntry("small", interface="web"),
                        SearchEntry("large", interface="web"),
                    ),
                },
                False,
            ),
            large,
        ),
        (
            "search",
            {"keywords": [" papers "], "providers": {"core": [{"interface": "academic"}]}},
            SearchRequest(("papers",), providers={"core": (SearchEntry(interface="academic"),)}),
            "",
        ),
        (
            "search",
            {
                "question": " p ",
                "providers": {"llm": [{"interface": "web", "model": "m", "extra_body": {}}]},
            },
            SearchRequest(
                question="p", providers={"llm": (SearchEntry("m", {}, interface="web"),)}
            ),
            ' {"abstract":"雪"}\r\n',
        ),
        (
            "search",
            {"question": " a ", "providers": {"agent": [{"interface": "web", "model": "m2"}]}},
            SearchRequest(question="a", providers={"agent": (SearchEntry("m2", interface="web"),)}),
            '{"type":"paper"}\n{"type":"web"}\n',
        ),
        (
            "fetch",
            {"url": "https://example.org/", "focus": " focus "},
            URLFetchRequest("https://example.org/", "focus"),
            " full text\r\nsecond line\n",
        ),
        (
            "fetch",
            {"url": "https://example.org/"},
            URLFetchRequest("https://example.org/", None),
            str(paths.results_dir / "search-1234abcd.jsonl"),
        ),
    ]
    async with (
        asyncio.timeout(25),
        socket_peer(paths.socket_file) as connections,
        frontend("auto") as client,
    ):
        with pytest.raises(MCPError) as rejected:
            await client.call_tool("keyword_search", {"query": "q"})
        assert rejected.value.code == types.INVALID_PARAMS
        assert connections.empty()
        empty = await client.call_tool("search", {})
        assert _text(empty, error=True) == "empty_query: Provide keywords or a question"
        assert connections.empty()
        for invalid in (
            {"question": "q", "options": ["private-marker"]},
            {"question": "q", "include_others": 1},
            {"question": "q", "providers": None},
            {"question": "q", "providers": {"P": [{"extra_body": None}]}},
        ):
            with pytest.raises(MCPError) as rejected:
                await client.call_tool("search", invalid)
            assert rejected.value.code == types.INVALID_PARAMS
            assert rejected.value.message == "Invalid tool arguments."
            assert rejected.value.data is None
            assert connections.empty()
        for name, arguments, expected, text in cases:
            async with asyncio.TaskGroup() as tasks:
                call = tasks.create_task(client.call_tool(name, arguments))
                reader, writer = await connections.get()
                frame = await reader.readline()
                assert decode_request_frame(frame) == expected
                if arguments is canonical:
                    assert json.loads(frame) == {"type": "search", **canonical}
                writer.write(encode_response(successful_response(paths, name, text)))
                await writer.drain()
                writer.close()
            assert _text(call.result()) == text
            assert connections.empty()

        # Exercise a failed read and a private daemon error without reconnecting or replaying.
        result = paths.results_dir / "search-1234abcd.jsonl"
        result.write_bytes(b"private-marker\xff")
        for response, message in (
            (SuccessResponse(str(result)), "Search result unavailable or invalid"),
            (
                ErrorResponse(ErrorCode.BAD_REQUEST, "private-marker"),
                "bad_request: Invalid request. Check the supplied selectors and options.",
            ),
        ):
            async with asyncio.TaskGroup() as tasks:
                call = tasks.create_task(client.call_tool("search", {"question": "q"}))
                reader, writer = await connections.get()
                assert json.loads(await reader.readline()) == {"type": "search", "question": "q"}
                writer.write(encode_response(response))
                await writer.drain()
                writer.close()
            assert _text(call.result(), error=True) == message
            assert connections.empty()
