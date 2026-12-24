"""MCP server for the gateway tools."""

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

from ..contracts.options import OptionError
from ..errors import InputFailure
from ..storage.paths import RuntimePaths
from .adapter import AdapterFailure, GatewayAdapter


@with_config(strict=True, extra="forbid")
class _SearchEntry(TypedDict, total=False):
    model: Annotated[
        str,
        Field(
            description=(
                "Model override for this LLM or Agent call. Put it directly in the entry. Native "
                "search providers reject model overrides."
            )
        ),
    ]
    extra_body: Annotated[
        dict[str, object],
        Field(
            description=(
                "Provider-specific options for this call, merged over its configured defaults. "
                "Supported for native and LLM searches. Agent searches reject this field."
            )
        ),
    ]
    interface: Annotated[
        Literal["web", "academic"],
        Field(
            description=(
                "Select web or academic for this entry. Leave it out to try both where enabled. "
                "Check that any overrides apply to every selected interface."
            )
        ),
    ]


@with_config(strict=True, extra="forbid")
class _SearchArgs(TypedDict, total=False):
    keywords: Annotated[
        list[str],
        Field(
            min_length=1,
            description=(
                "Nonempty array of nonblank terms for one search expression. Use key concepts, "
                "names and qualifiers. Terms are joined with spaces. Some sources, including "
                "arXiv, require keywords."
            ),
        ),
    ]
    question: Annotated[
        str,
        Field(
            description=(
                "One nonblank natural-language question with the context and constraints for the "
                "same search. LLM and Agent searches require it. Calls missing their required "
                "input are skipped."
            )
        ),
    ]
    providers: Annotated[
        dict[str, Annotated[list[_SearchEntry], Field(min_length=1)]],
        Field(
            min_length=1,
            examples=[{"dblp": [{"interface": "academic", "extra_body": {"h": 5}}]}],
            description=(
                "Optional object mapping each exact, case-sensitive provider name to a nonempty "
                "array of call entries. Each entry can make separate calls. By default only named "
                "providers run when this object is supplied. Omit unused fields. If dblp is "
                'enabled, {"dblp":[{"interface":"academic"}]} selects its academic interface.'
            ),
        ),
    ]
    include_others: Annotated[
        bool,
        Field(
            description=(
                "With providers set, pass true to also run eligible providers whose names you "
                "omitted. Defaults to false for an explicit selection. This leaves the interfaces "
                "selected for named providers unchanged."
            )
        ),
    ]


_SEARCH_ARGS = TypeAdapter(_SearchArgs)


class _FetchArgs(BaseModel, strict=True, extra="forbid"):
    url: str = Field(
        description="One absolute HTTP or HTTPS URL. You can supply it without a prior search."
    )
    focus: str | None = Field(
        default=None,
        description=(
            "Topic or question for a focused summary. Omit it, pass null or leave it blank to "
            "receive the accepted content without this summary step."
        ),
    )
    options: dict[str, object] = Field(
        default_factory=dict,
        description=(
            "Object mapping exact provider names to Fetch option objects. Values apply only if the "
            "gateway tries that provider. Use objects directly, without Search entry arrays or an "
            'extra_body wrapper. For enabled Decodo Fetch, use {"decodo":{"main_content":true}} to '
            "request main content."
        ),
    )


_TOOLS = {
    "search": (
        _SEARCH_ARGS.json_schema(),
        "Find web sources and academic papers for one information need. Supply keywords, a "
        "question, or both. For broad coverage, supply both concise terms and a complete question. "
        "Omit providers by default. This runs every enabled search interface that can use the "
        "input. Use status for exact provider names and enabled interfaces. Omitting interface in "
        "an entry tries all enabled search interfaces for that name, which can increase costs. "
        "Return JSONL text with web and paper rows, or an empty string for no results. Snippets "
        "can be incomplete and generated results may be unverified. Keep secrets out of queries "
        "and options.",
    ),
    "fetch": (
        _FetchArgs.model_json_schema(),
        "Fetch an HTTP(S) URL directly, including a URL you already know. Omit focus for the "
        "accepted page text. Supply focus for a model-generated summary about that topic. The "
        "result is text and may report that the URL is unavailable. The gateway can reuse cached "
        "content. Use status to find enabled Fetch providers. Native or LLM options are keyed by "
        "exact provider name and cannot select a provider, change post-processing or bypass the "
        "cache. Never include secrets.",
    ),
    "status": (
        {"type": "object", "properties": {}, "additionalProperties": False},
        "Check the local gateway and list enabled provider names and interfaces. Takes no "
        "arguments. Returns JSON text with running and providers. Use web and academic for Search "
        "selection. The fetch label indicates Fetch support. The list reflects the configuration "
        "loaded by the daemon. This read-only check makes no upstream requests and cannot verify "
        "provider health or remaining quota.",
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
        if (
            params.name == "status"
            and "arguments" in params.model_fields_set
            and params.arguments != {}
        ):
            raise MCPError(types.INVALID_PARAMS, "Invalid tool arguments.")
        try:
            if params.name == "search":
                fields = _SEARCH_ARGS.validate_python(params.arguments)
                text = await adapter.search(fields)
            elif params.name == "status":
                text = await adapter.status()
            elif params.name == "fetch":
                args = _FetchArgs.model_validate(params.arguments)
                text = await adapter.fetch(args.url, args.focus, options=args.options)
            else:
                raise RuntimeError("Unimplemented gateway tool.")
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
