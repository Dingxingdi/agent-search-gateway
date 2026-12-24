"""Stateless, authenticated MCP tool calls shared by the alphaXiv adapters."""

import io
import json
from collections.abc import Iterator, Mapping
from typing import Literal, cast, get_args
from uuid import uuid4

import httpx

from ....errors import ErrorCode, ProtocolFailure
from ....observability import SecretValue
from ...http import HttpExecutor, ProviderResponseFailure, require_https_endpoint

ToolName = Literal["lookup_paper", "discover_papers", "get_paper_content"]


async def call_tool(
    executor: HttpExecutor,
    *,
    api_url: str,
    secret: SecretValue,
    stage: str,
    tool: ToolName,
    arguments: Mapping[str, object],
) -> str:
    if tool not in get_args(ToolName):
        raise ValueError("Unsupported alphaXiv tool")
    require_https_endpoint(api_url)
    rpc_id = uuid4().hex
    text = await executor.request_json(
        "POST",
        api_url,
        stage=stage,
        headers={
            "Authorization": f"Bearer {secret.reveal()}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-11-25",
        },
        json_body={
            "jsonrpc": "2.0",
            "id": rpc_id,
            "method": "tools/call",
            "params": {"name": tool, "arguments": dict(arguments)},
        },
        response_decoder=lambda response: _decode(response, rpc_id, stage),
        max_response_bytes=8 * 1024 * 1024,
        preview_bodies=False,
        private_options=True,
        inherit_client_defaults=False,
    )
    return cast(str, text)


def _messages(response: httpx.Response) -> Iterator[str]:
    media = response.headers.get("content-type", "").partition(";")[0].strip().lower()
    body = response.content.decode("utf-8-sig")
    if media == "application/json":
        yield body
        return
    if media != "text/event-stream":
        raise ValueError

    data: list[str] = []
    # Universal newlines preserve Unicode line separators inside JSON strings.
    for raw in io.StringIO(body, newline=None):
        line = raw.removesuffix("\n")
        if not line:
            if data:
                yield "\n".join(data)
                data.clear()
            continue
        field, _, value = line.partition(":")
        if field == "data":
            data.append(value.removeprefix(" "))
    if data:
        raise ValueError


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _reject_constant(value: str) -> None:
    raise ValueError


def _terminal(response: httpx.Response, rpc_id: str) -> dict[str, object]:
    terminal = None
    for raw in _messages(response):
        message = json.loads(raw, parse_constant=_reject_constant, object_pairs_hook=_unique_object)
        if terminal is not None or not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            raise ValueError
        if "id" not in message:
            method = message.get("method")
            if (
                not isinstance(method, str)
                or not method.strip()
                or not isinstance(message.get("params", {}), dict)
                or "result" in message
                or "error" in message
            ):
                raise ValueError
            continue
        if (
            message["id"] != rpc_id
            or "method" in message
            or ("result" in message) == ("error" in message)
        ):
            raise ValueError
        terminal = message
    if terminal is None:
        raise ValueError
    return terminal


def _tool_text(reply: Mapping[str, object]) -> str | None:
    """Only well-formed RPC or tool errors yield None."""
    if "error" in reply:
        error = reply["error"]
        if (
            not isinstance(error, dict)
            or type(error.get("code")) is not int
            or not isinstance(error.get("message"), str)
        ):
            raise ValueError
        error["message"].encode("utf-8")
        return None

    result = reply["result"]
    if not isinstance(result, dict) or type(result.get("isError", False)) is not bool:
        raise ValueError
    if result.get("isError"):
        return None
    content = result.get("content")
    if not isinstance(content, list):
        raise ValueError
    blocks: list[str] = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "text":
            raise ValueError
        text = block.get("text")
        if not isinstance(text, str):
            raise ValueError
        blocks.append(text)
    output = "\n".join(blocks)
    if not output.strip():
        raise ValueError
    output.encode("utf-8")
    return output


def _decode(response: httpx.Response, rpc_id: str, stage: str) -> str:
    try:
        text = _tool_text(_terminal(response, rpc_id))
    except (ValueError, RecursionError):
        # Raise outside the handler to discard parser exceptions carrying the body.
        pass
    else:
        if text is not None:
            return text
        raise ProviderResponseFailure(
            "alphaxiv",
            stage,
            status_code=response.status_code,
            retryable=False,
            safe_reason="provider_response",
            diagnostics={"category": "provider_response", "semantic_result": "error"},
        )
    raise ProtocolFailure(
        ErrorCode.PROTOCOL_ERROR,
        f"alphaxiv/{stage}: invalid MCP response",
        reason="invalid_envelope",
        diagnostics={"category": "invalid_envelope", "semantic_result": "error"},
    )
