"""Baseline public MCP bindings until the daemon and CLI cut over together."""

import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Literal

from mcp.server import Server
from pydantic import BaseModel, Field, TypeAdapter, with_config
from typing_extensions import TypedDict

from ..contracts.options import validate_options_map
from ..contracts.results import Response
from ..errors import ErrorCode, InputFailure
from ..models import Request, URLFetchRequest
from ..protocol import send_request
from ..search_request import parse_search_request
from ..status import read_status
from ..storage.paths import RuntimePaths
from .adapter import _execute, _gateway_failure, _normalized_url, _status_text
from .server import _create_server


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


def create_server(
    paths: RuntimePaths, client: Callable[[Path, Request], Awaitable[Response]] = send_request
) -> Server[dict[str, object]]:
    async def dispatch(name: str, arguments: object) -> str:
        if name == "status":
            observation = await read_status(paths.socket_file)
            providers = observation.providers
            payload = (
                json.dumps({"running": True, "providers": dict(providers)})
                if providers is not None
                else None
            )
            return _status_text(observation.probe.state, observation.shutting_down, payload)
        if name == "fetch":
            args = _FetchArgs.model_validate(arguments)
            request = URLFetchRequest(
                _normalized_url(args.url),
                (args.focus or "").strip() or None,
                options=validate_options_map(args.options),
            )
            return await _execute(client(paths.socket_file, request))
        if name == "search":
            try:
                search = parse_search_request(_SEARCH_ARGS.validate_python(arguments))
            except InputFailure as exc:
                if exc.code is not ErrorCode.EMPTY_QUERY:
                    raise
            else:
                return await _execute(client(paths.socket_file, search), paths.results_dir)
            raise _gateway_failure(ErrorCode.EMPTY_QUERY)
        raise RuntimeError("Unimplemented gateway tool.")

    return _create_server(_TOOLS, dispatch)
