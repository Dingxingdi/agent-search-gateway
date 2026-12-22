"""MCP server for the gateway search and Fetch tools."""

import asyncio
import sys
from collections.abc import Mapping
from ipaddress import ip_address
from typing import Annotated, Literal

from mcp import types
from mcp.server import Server
from mcp.server.context import ServerRequestContext
from mcp.server.stdio import stdio_server
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from pydantic import BaseModel, Field, TypeAdapter, ValidationError, with_config
from starlette.applications import Starlette
from typing_extensions import TypedDict

from ..errors import InputFailure
from ..paths import RuntimePaths
from ..provider_options import OptionError
from .adapter import AdapterFailure, GatewayAdapter


@with_config(strict=True, extra="forbid")
class _SearchEntry(TypedDict, total=False):
    model: str
    extra_body: dict[str, object]
    interface: Literal["web", "academic"]


@with_config(strict=True, extra="forbid")
class _SearchArgs(TypedDict, total=False):
    keywords: Annotated[list[str], Field(min_length=1)]
    question: str
    providers: Annotated[
        dict[str, Annotated[list[_SearchEntry], Field(min_length=1)]], Field(min_length=1)
    ]
    include_others: bool


_SEARCH_ARGS = TypeAdapter(_SearchArgs)


class _FetchArgs(BaseModel, strict=True, extra="forbid"):
    url: str
    focus: str | None = None
    options: dict[str, object] = Field(default_factory=dict)


_TOOLS = {
    "search": (
        _SEARCH_ARGS.json_schema(),
        "Search with keywords, a question, or both. Return JSONL text. "
        "Map each exact provider name to an array of entries. Set interface to web or academic. "
        "Omitting interface tries all enabled search interfaces and can increase costs. "
        "Set model at the entry root and native options in extra_body where supported. "
        "Set include_others to run eligible providers whose names were omitted. "
        "Never include secrets.",
    ),
    "fetch": (
        _FetchArgs.model_json_schema(),
        "Fetch an HTTP(S) URL directly and return its final text, optionally focused on a topic. "
        "Set native or LLM Fetch options in an object keyed by exact provider name. "
        "Options do not select providers, change post-processing or bypass cached content. "
        "Never include secrets.",
    ),
}


def _text_result(text: str, *, is_error: bool) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)], is_error=is_error
    )


def create_server(adapter: GatewayAdapter) -> Server[dict[str, object]]:
    tools = {
        name: types.Tool(name=name, description=description, input_schema=schema)
        for name, (schema, description) in _TOOLS.items()
    }

    async def list_tools(
        ctx: ServerRequestContext[dict[str, object], object],
        params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=list(tools.values()))

    def input_schema(name: str) -> Mapping[str, object] | None:
        tool = tools.get(name)
        return tool.input_schema if tool is not None else None

    async def call_tool(
        ctx: ServerRequestContext[dict[str, object], object], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        if params.name not in tools:
            raise MCPError(types.INVALID_PARAMS, "Unknown gateway tool.")
        try:
            if params.name == "search":
                fields = _SEARCH_ARGS.validate_python(params.arguments)
                text = await adapter.search(fields)
            else:
                args = _FetchArgs.model_validate(params.arguments)
                text = await adapter.fetch(args.url, args.focus, options=args.options)
        except (ValidationError, InputFailure, OptionError):
            pass
        except AdapterFailure as exc:
            message = exc.safe_message
            if exc.code is not None:
                message = f"{exc.code.value}: {message}"
            return _text_result(message, is_error=True)
        except Exception:
            print("Unexpected gateway tool failure", file=sys.stderr)
            return _text_result("Unexpected gateway tool failure.", is_error=True)
        else:
            return _text_result(text, is_error=False)
        # A validation error can retain the entire input, even with `raise ... from None`.
        raise MCPError(types.INVALID_PARAMS, "Invalid tool arguments.")

    return Server(
        "agent-search-gateway",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
        get_tool_input_schema=input_schema,
    )


async def _run_stdio(server: Server[dict[str, object]]) -> None:
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


def create_http_app(server: Server[dict[str, object]], host: str) -> Starlette:
    hosts = ["127.0.0.1", "localhost", "[::1]", "127.0.0.1:*", "localhost:*", "[::1]:*"]
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=[f"http://{host_pattern}" for host_pattern in hosts],
    )
    return server.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=False,
        stateless_http=False,
        transport_security=security,
        host=host,
    )


def _is_loopback(host: str) -> bool:
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return host.removesuffix(".").lower() == "localhost"


def run_server(*, paths: RuntimePaths, transport: str, host: str | None, port: int | None) -> None:
    """Run the selected MCP transport against the existing gateway daemon."""
    server = create_server(GatewayAdapter(paths))
    if transport == "stdio":
        asyncio.run(_run_stdio(server))
    elif transport == "streamable-http" and host is not None and port is not None:
        import uvicorn

        if not _is_loopback(host):
            print(
                "Warning: non-loopback MCP bind. Use a trusted proxy or tunnel with "
                "authentication and TLS.",
                file=sys.stderr,
            )
        uvicorn.run(create_http_app(server, host), host=host, port=port, access_log=False)
    else:
        raise ValueError("Unsupported MCP transport settings")
