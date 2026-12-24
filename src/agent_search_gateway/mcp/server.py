"""MCP server for the gateway tools."""

import asyncio
import sys
from collections.abc import Awaitable, Callable, Mapping
from ipaddress import ip_address
from typing import Annotated, Any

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
from ..errors import ErrorCode, InputFailure
from ..storage.paths import RuntimePaths
from .adapter import AdapterFailure, GatewayAdapter


@with_config(strict=True, extra="forbid")
class _SearchEntry(TypedDict, total=False):
    instance: Annotated[
        str,
        Field(
            description=(
                "Exact web or academic instance name from status. Omit it to select every "
                "enabled search instance of this provider."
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
            examples=[{"tavily": [{"instance": "deep", "extra_body": {"max_results": 5}}]}],
            description=(
                "Map each exact, case-sensitive provider name to a nonempty array. "
                'For example, {"tavily":[{"instance":"deep","extra_body":{"max_results":5}}]} '
                "selects only deep once. An empty entry {} selects all search instances of "
                "that provider. Every target must accept the override before any calls run."
            ),
        ),
    ]
    include_others: Annotated[
        bool,
        Field(
            description=(
                "With providers set, true adds all search instances of unlisted providers. "
                "It never adds other instances of a named provider. Defaults to false."
            )
        ),
    ]


_SEARCH_ARGS = TypeAdapter(_SearchArgs)


@with_config(strict=True, extra="forbid")
class _FetchInstance(TypedDict, total=False):
    extra_body: Annotated[
        dict[str, object], Field(description="Overrides for this instance alone.")
    ]


@with_config(strict=True, extra="forbid")
class _FetchProvider(TypedDict, total=False):
    extra_body: Annotated[
        dict[str, object], Field(description="Overrides for all Fetch instances of this provider.")
    ]
    instances: Annotated[
        dict[str, _FetchInstance], Field(description="Map exact instance names to overrides.")
    ]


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
    options: dict[str, _FetchProvider] = Field(
        default_factory=dict,
        examples=[
            {
                "tavily": {
                    "extra_body": {"format": "markdown"},
                    "instances": {"advanced": {"extra_body": {"format": "text"}}},
                }
            }
        ],
        description=(
            "Map exact provider names to native or LLM overrides. Apply instance defaults, "
            "then provider extra_body, then instances.<name>.extra_body. Objects merge "
            "recursively. Arrays and scalars replace earlier values. To change only advanced, "
            'use {"tavily":{"instances":{"advanced":{"extra_body":{"format":"text"}}}}}. '
            "Each target must accept its overrides, even on cache hits."
        ),
    )


_TOOLS = {
    "search": (
        _SEARCH_ARGS.json_schema(),
        "Find web sources and academic papers. Supply keywords, a question or both for one "
        "information need. Use status for exact provider and instance names. Omit providers to "
        "select each enabled web or academic instance once. Repeated entries run independently. "
        "Each call or retry may cost extra. Missing required input skips a call. If none can run "
        "or all fail, the tool returns an error. Success returns JSONL text with web and paper "
        "rows, or an empty string for no results. Snippets may be incomplete. Verify "
        "generated results against sources. Keep secrets out of queries and options.",
    ),
    "fetch": (
        _FetchArgs.model_json_schema(),
        "Fetch an HTTP(S) URL directly. Returns accepted page text or, with focus, a "
        "model-generated summary. Verify generated content. An unavailable message means "
        "the page was rejected. A dependency failure returns a tool error. Use status for exact "
        "provider and instance names with interface fetch. Options cannot select providers, "
        "change priority or configure post-processing. An earlier candidate may succeed, cached "
        "URL content may be reused, and requests with the same URL and focus may share in-flight "
        "work even with different options. Never include secrets.",
    ),
    "status": (
        {"type": "object", "properties": {}, "additionalProperties": False},
        "Check the local gateway without arguments. Returns JSON text with running and providers. "
        "Copy case-sensitive provider names and the keys under instances. Type, interface, "
        "endpoint and model are display fields only. Use web and academic instances for Search "
        "and fetch instances for Fetch options. After configuration changes, restart the daemon "
        "and call status again. This read-only snapshot makes no upstream requests and cannot "
        "verify provider health or remaining quota.",
    ),
}


def _text_result(text: str, *, is_error: bool) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)], is_error=is_error
    )


def create_server(adapter: GatewayAdapter) -> Server[dict[str, object]]:
    async def dispatch(name: str, arguments: object) -> str:
        if name == "search":
            return await adapter.search(_SEARCH_ARGS.validate_python(arguments))
        if name == "fetch":
            args = _FetchArgs.model_validate(arguments)
            return await adapter.fetch(args.url, args.focus, options=args.options)
        if name == "status":
            return await adapter.status()
        raise RuntimeError("Unimplemented gateway tool.")

    return _create_server(
        _TOOLS,
        dispatch,
        selector_hint=(
            " Use status to choose an instance. Model and interface are display fields only."
        ),
    )


def _create_server(
    definitions: Mapping[str, tuple[dict[str, Any], str]],
    dispatch: Callable[[str, object], Awaitable[str]],
    *,
    selector_hint: str = "",
) -> Server[dict[str, object]]:
    tools = {
        name: types.Tool(name=name, description=description, input_schema=schema)
        for name, (schema, description) in definitions.items()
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
            arguments = params.arguments if "arguments" in params.model_fields_set else {}
            text = await dispatch(params.name, arguments)
        except (ValidationError, InputFailure, OptionError):
            pass
        except AdapterFailure as exc:
            message = exc.safe_message
            if exc.code is ErrorCode.BAD_REQUEST:
                message += selector_hint
            if exc.code is not None:
                message = f"{exc.code.value}: {message}"
            return _text_result(message, is_error=True)
        except Exception:
            print("Unexpected gateway tool failure", file=sys.stderr)
            return _text_result("Unexpected gateway tool failure.", is_error=True)
        else:
            return _text_result(text, is_error=False)
        # A validation error can retain the entire input, even with `raise ... from None`.
        raise MCPError(types.INVALID_PARAMS, "Invalid tool arguments." + selector_hint)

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
    from . import _legacy

    server = _legacy.create_server(paths)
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
