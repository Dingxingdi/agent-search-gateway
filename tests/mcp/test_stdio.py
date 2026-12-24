"""Shared real-transport contracts and STDIO-specific process checks."""

import asyncio
import json
from pathlib import Path

import pytest
from mcp import types
from mcp.shared.exceptions import MCPError

from agent_search_gateway.contracts.requests import (
    FetchInstanceOverride,
    FetchOverrides,
    Request,
    SearchEntry,
    SearchRequest,
    URLFetchRequest,
)
from agent_search_gateway.contracts.results import ErrorResponse, SuccessResponse
from agent_search_gateway.daemon.protocol import decode_request_frame, encode_response
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.errors import ErrorCode
from agent_search_gateway.storage.paths import RuntimePaths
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


_DESCRIPTIONS = {
    "search": (
        "Find web sources and academic papers for one information need. Supply keywords, a "
        "question, or both. For broad coverage, supply both concise terms and a complete question. "
        "Omit providers by default. This runs every enabled search interface that can use the "
        "input. Use status for exact provider names and enabled interfaces. Omitting interface in "
        "an entry tries all enabled search interfaces for that name, which can increase costs. "
        "Return JSONL text with web and paper rows, or an empty string for no results. Snippets "
        "can be incomplete and generated results may be unverified. Keep secrets out of queries "
        "and options."
    ),
    "fetch": (
        "Fetch an HTTP(S) URL directly, including a URL you already know. Omit focus for the "
        "accepted page text. Supply focus for a model-generated summary about that topic. The "
        "result is text and may report that the URL is unavailable. The gateway can reuse cached "
        "content. Use status to find enabled Fetch providers. Native or LLM options are keyed by "
        "exact provider name and cannot select a provider, change post-processing or bypass the "
        "cache. Never include secrets."
    ),
    "status": (
        "Check the local gateway and list enabled provider names and interfaces. Takes no "
        "arguments. Returns JSON text with running and providers. Use web and academic for Search "
        "selection. The fetch label indicates Fetch support. The list reflects the configuration "
        "loaded by the daemon. This read-only check makes no upstream requests and cannot verify "
        "provider health or remaining quota."
    ),
}


def _assert_schemas(tools: list[types.Tool]) -> None:
    assert sorted(tool.name for tool in tools) == ["fetch", "search", "status"]
    for tool in tools:
        schema = tool.input_schema
        properties = schema["properties"]
        assert schema["type"] == "object" and schema["additionalProperties"] is False
        assert "outputSchema" not in tool.model_dump(by_alias=True, exclude_none=True)
        assert tool.description == _DESCRIPTIONS[tool.name]
        if tool.name == "status":
            assert schema == {"type": "object", "properties": {}, "additionalProperties": False}
            continue
        if tool.name == "fetch":
            assert {k: v.get("description") for k, v in properties.items()} == {
                "url": (
                    "One absolute HTTP or HTTPS URL. You can supply it without a prior search."
                ),
                "focus": (
                    "Topic or question for a focused summary. Omit it, pass null or leave it blank "
                    "to receive the accepted content without this summary step."
                ),
                "options": (
                    "Object mapping exact provider names to Fetch option objects. Values apply "
                    "only if the gateway tries that provider. Use objects directly, without Search "
                    "entry arrays or an extra_body wrapper. For enabled Decodo Fetch, use "
                    '{"decodo":{"main_content":true}} to request main content.'
                ),
            }
            assert schema["required"] == ["url"] and properties["url"]["type"] == "string"
            assert set(properties) == {"url", "focus", "options"}
            assert properties["options"]["type"] == "object"
            assert properties["focus"]["default"] is None
            assert {option["type"] for option in properties["focus"]["anyOf"]} == {"string", "null"}
        else:
            assert {k: v.get("description") for k, v in properties.items()} == {
                "keywords": (
                    "Nonempty array of nonblank terms for one search expression. Use key concepts, "
                    "names and qualifiers. Terms are joined with spaces. Some sources, including "
                    "arXiv, require keywords."
                ),
                "question": (
                    "One nonblank natural-language question with the context and constraints for "
                    "the same search. LLM and Agent searches require it. Calls missing their "
                    "required input are skipped."
                ),
                "providers": (
                    "Optional object mapping each exact, case-sensitive provider name to a "
                    "nonempty array of call entries. Each entry can make separate calls. By "
                    "default only named providers run when this object is supplied. Omit unused "
                    'fields. If dblp is enabled, {"dblp":[{"interface":"academic"}]} selects its '
                    "academic interface."
                ),
                "include_others": (
                    "With providers set, pass true to also run eligible providers whose names you "
                    "omitted. Defaults to false for an explicit selection. This leaves the "
                    "interfaces selected for named providers unchanged."
                ),
            }
            assert "anyOf" not in schema
            assert not schema.get("required")
            assert properties["keywords"]["minItems"] == 1
            assert properties["providers"]["minProperties"] == 1
            assert properties["providers"]["additionalProperties"]["minItems"] == 1
            assert properties["question"]["type"] == "string"
            assert properties["include_others"]["type"] == "boolean"
            providers = properties["providers"]
            assert providers.get("examples") == [
                {"dblp": [{"interface": "academic", "extra_body": {"h": 5}}]}
            ]
            assert "propertyNames" not in providers and "enum" not in providers
            ref = providers["additionalProperties"]["items"]["$ref"]
            assert ref.startswith("#/$defs/")
            entry = schema["$defs"][ref.split("/")[-1]]
            assert {k: v.get("description") for k, v in entry["properties"].items()} == {
                "interface": (
                    "Select web or academic for this entry. Leave it out to try both where "
                    "enabled. Check that any overrides apply to every selected interface."
                ),
                "model": (
                    "Model override for this LLM or Agent call. Put it directly in the entry. "
                    "Native search providers reject model overrides."
                ),
                "extra_body": (
                    "Provider-specific options for this call, merged over its configured defaults. "
                    "Supported for native and LLM searches. Agent searches reject this field."
                ),
            }
            assert entry["properties"]["interface"]["enum"] == ["web", "academic"]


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
        offline = await client.call_tool("status")
        assert json.loads(_text(offline)) == {"running": False, "providers": {}}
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


async def test_transport_tool_call_contract(instance_frontend: Frontend, mcp_home: Path) -> None:
    paths = RuntimePaths.from_home(mcp_home)
    paths.socket_file.parent.mkdir(parents=True, exist_ok=True)
    large = '{"abstract":"雪' + "x" * (1024 * 1024) + '"}\r\n'
    assert len(large.encode("utf-8")) > 1024 * 1024
    canonical = {
        "keywords": ["GRPO", "DAPO"],
        "question": "Compare the published evidence on GRPO and DAPO",
        "providers": {
            "tavily": [{"instance": "deep", "extra_body": {"max_results": 8}}],
            "arxiv": [{"instance": "papers"}],
            "main": [
                {"instance": "small"},
                {"instance": "large"},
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
                    "tavily": (SearchEntry("deep", {"max_results": 8}),),
                    "arxiv": (SearchEntry(instance="papers"),),
                    "main": (
                        SearchEntry("small"),
                        SearchEntry("large"),
                    ),
                },
                False,
            ),
            large,
        ),
        (
            "search",
            {"keywords": [" papers "], "providers": {"core": [{"instance": "papers"}]}},
            SearchRequest(("papers",), providers={"core": (SearchEntry(instance="papers"),)}),
            "",
        ),
        (
            "search",
            {
                "question": " p ",
                "providers": {"llm": [{"instance": "m", "extra_body": {}}]},
            },
            SearchRequest(question=" p ", providers={"llm": (SearchEntry("m", {}),)}),
            ' {"abstract":"雪"}\r\n',
        ),
        (
            "search",
            {"question": " a ", "providers": {"agent": [{"instance": "m2"}]}},
            SearchRequest(question=" a ", providers={"agent": (SearchEntry("m2"),)}),
            '{"type":"paper"}\n{"type":"web"}\n',
        ),
        (
            "fetch",
            {
                "url": "https://example.org/",
                "focus": " focus ",
                "options": {
                    "tavily": {"instances": {"advanced": {"extra_body": {"format": "text"}}}}
                },
            },
            URLFetchRequest(
                "https://example.org/",
                "focus",
                options={
                    "tavily": FetchOverrides(
                        instances={"advanced": FetchInstanceOverride({"format": "text"})}
                    )
                },
            ),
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
        instance_frontend("auto") as client,
    ):
        tools = {tool.name: tool.input_schema for tool in (await client.list_tools()).tools}
        assert set(tools) == {"search", "fetch", "status"}
        assert "instance" in tools["search"]["properties"]["providers"]["examples"][0]["tavily"][0]
        assert "instances" in tools["fetch"]["properties"]["options"]["examples"][0]["tavily"]
        assert connections.empty()
        # Bypass the SDK's typed CallToolRequestParams to send malformed wire values.
        for value in (None, False, 0, [], "", "private-marker", ["private-marker"]):
            request = types.Request[dict[str, object], str](
                method="tools/call", params={"name": "status", "arguments": value}
            )
            with pytest.raises(MCPError) as rejected:
                await client.session.send_request(request, types.CallToolResult)
            assert rejected.value.code == types.INVALID_PARAMS
            assert "private-marker" not in str(rejected.value)
            assert "private-marker" not in str(rejected.value.data)
            assert connections.empty()
        with pytest.raises(MCPError) as rejected:
            await client.call_tool("status", {"private-marker": False})
        assert rejected.value.code == types.INVALID_PARAMS
        assert rejected.value.message == "Invalid tool arguments."
        assert rejected.value.data is None and connections.empty()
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
            {"question": "q", "providers": {"P": [{"interface": "web"}]}},
            {"question": "q", "providers": {"P": [{"model": "private-marker"}]}},
            {"question": "q", "providers": {"P": [{"extra_body": None}]}},
        ):
            with pytest.raises(MCPError) as rejected:
                await client.call_tool("search", invalid)
            assert rejected.value.code == types.INVALID_PARAMS
            assert rejected.value.message == (
                "Invalid tool arguments."
                " Use status to choose an instance. Model and interface are display fields only."
            )
            assert rejected.value.data is None
            assert connections.empty()
        bad_url = await client.call_tool("fetch", {"url": "https://example.test:private-marker/"})
        assert _text(bad_url, error=True) == "invalid_url: URL must be a valid HTTP or HTTPS URL"
        with pytest.raises(MCPError) as rejected:
            await client.call_tool(
                "fetch", {"url": "https://example.org/", "options": {"P": {"raw": True}}}
            )
        assert rejected.value.code == types.INVALID_PARAMS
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
                "bad_request: Invalid request. Check the supplied selectors and options."
                " Use status to choose an instance. Model and interface are display fields only.",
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
