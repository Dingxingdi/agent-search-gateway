"""Synthetic alphaXiv MCP exchanges for tests sharing a single HTTP endpoint."""

import json
from collections.abc import Mapping
from dataclasses import dataclass

import httpx

_REPLIES = {
    "lookup_paper": "[ID=1] **Example lookup** (https://www.alphaxiv.org/abs/2401.12345)",
    "discover_papers": (
        "1. [ID=1] **Example discovery** (https://www.alphaxiv.org/abs/2402.12345). "
        "Published 2024-02-01 by Example · 5 votes · 123 views: Example preview"
    ),
    "get_paper_content": "Synthetic paper text.",
}


@dataclass(frozen=True)
class ToolCall:
    request: httpx.Request
    name: str
    arguments: dict[str, object]
    id: str


def read_call(request: httpx.Request) -> ToolCall:
    body = json.loads(request.content)
    assert body["jsonrpc"] == "2.0"
    assert body["method"] == "tools/call", "expected tools/call"
    assert isinstance(body["id"], str) and body["id"]
    params = body["params"]
    return ToolCall(request, params["name"], params["arguments"], body["id"])


def tool_response(
    request: httpx.Request, text: str, *, is_error: bool = False, sse: bool = False
) -> httpx.Response:
    result = {"isError": is_error, "content": [{"type": "text", "text": text}]}
    reply = {"jsonrpc": "2.0", "id": read_call(request).id, "result": result}
    if sse:
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=f"event: message\ndata: {json.dumps(reply)}\n\n".encode(),
        )
    return httpx.Response(200, json=reply)


class AlphaXivRecorder:
    """Keep every physical attempt, including retries with the same RPC ID."""

    def __init__(self, replies: Mapping[str, str] | None = None) -> None:
        self.replies = _REPLIES if replies is None else replies
        self.calls: list[ToolCall] = []
        self.by_tool: dict[str, list[ToolCall]] = {}

    @property
    def tool_names(self) -> list[str]:
        return [call.name for call in self.calls]

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        call = read_call(request)
        self.calls.append(call)
        self.by_tool.setdefault(call.name, []).append(call)
        return tool_response(request, self.replies[call.name])
