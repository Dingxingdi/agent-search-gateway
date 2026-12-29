"""One explicit LLM pool observed at the HTTP transport boundary."""

import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx

from agent_search_gateway.contracts.execution import ChatMessage
from agent_search_gateway.runtime.assembly import Runtime
from tests.support.instance_gateway import CountingAsyncClient, HTTPHandler
from tests.support.search_input_cases import unique_fields
from tests.support.unified_quotas import quota_runtime

ENDPOINTS = {
    "chat_completions": ("openai", "/v1/chat/completions", "authorization"),
    "responses": ("openai", "/v1/responses", "authorization"),
    "messages": ("anthropic", "/v1/messages", "x-api-key"),
    "interactions": ("gemini", "/v1beta/interactions", "x-goog-api-key"),
}


_ENV = {"MIXED_A": "synthetic-first", "MIXED_B": "synthetic-second"}
_POOL = """
[retry]
max_attempts = 1

[providers.mixed]
type = "llm"
credential_strategy = "round_robin"

[[providers.mixed.credentials]]
api_url = "https://a.test"
api_key_env = "MIXED_A"
max_concurrency = 1

[[providers.mixed.credentials]]
api_url = "https://b.test"
api_key_env = "MIXED_B"
max_concurrency = 1
"""


def mixed_instance(
    name: str, interface: str, endpoint: str, *, model: str | None = None, options: str = ""
) -> str:
    if endpoint == "messages" and not options:
        options = "max_tokens = 64"
    return f"""
[[providers.mixed.instances]]
name = "{name}"
interface = "{interface}"
protocol = "{ENDPOINTS[endpoint][0]}"
endpoint = "{endpoint}"
model = "{model or name}"
extra_body = {{ {options} }}
"""


def mixed_toml(
    endpoints: tuple[str, ...] = tuple(ENDPOINTS),
    *,
    fetch: str = "chat_completions",
    processing: str = "responses",
) -> str:
    web = "".join(mixed_instance(f"web-{ep}", "web", ep) for ep in endpoints)
    return (
        _POOL
        + web
        + mixed_instance("reader", "fetch", fetch)
        + mixed_instance("processor", "processing", processing)
        + """
[[fetch_llm.providers]]
provider = "mixed"
instance = "processor"
"""
    )


def wire_body(
    endpoint: str, model: str, messages: Sequence[ChatMessage], **options: object
) -> dict[str, object]:
    system, user = (dict(message) for message in messages)
    body: dict[str, object] = {"model": model}
    if endpoint == "chat_completions":
        body.update(messages=[system, user])
    elif endpoint == "responses":
        body.update(instructions=system["content"], input=user["content"], store=False)
    elif endpoint == "messages":
        body.update(system=system["content"], messages=[user], max_tokens=64)
    else:
        assert endpoint == "interactions"
        body.update(system_instruction=system["content"], input=user["content"], store=False)
    return {**body, **options}


def wire_bytes(
    endpoint: str, model: str, messages: Sequence[ChatMessage], **options: object
) -> bytes:
    """Encode the independent reference envelope, including JSON escaping and UTF-8."""
    body = wire_body(endpoint, model, messages, **options)
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()


@dataclass(frozen=True)
class WireCall:
    member: str
    path: str
    headers: frozenset[str]
    content: bytes

    def check(
        self, endpoint: str, model: str, messages: Sequence[ChatMessage], **options: object
    ) -> None:
        _, path, auth = ENDPOINTS[endpoint]
        expected = {auth}
        if endpoint == "messages":
            expected.add("anthropic-version")
        if endpoint == "interactions":
            expected.add("api-revision")
        assert self.path == path
        assert self.headers == expected
        body = json.loads(self.content, object_pairs_hook=unique_fields)
        expected_body = wire_body(endpoint, model, messages, **options)
        assert json.dumps(body, sort_keys=True) == json.dumps(expected_body, sort_keys=True)
        if endpoint == "messages":
            assert type(body["max_tokens"]) is int and body["max_tokens"] > 0
        if endpoint in ("responses", "interactions"):
            assert body["store"] is False


@asynccontextmanager
async def mixed_runtime(
    home: Path, toml: str, respond: HTTPHandler
) -> AsyncIterator[tuple[Runtime, list[WireCall]]]:
    calls: list[WireCall] = []
    clients: list[CountingAsyncClient] = []

    def factory(**kwargs: object) -> CountingAsyncClient:
        member = "AB"[len(clients)]

        async def record(request: httpx.Request) -> httpx.Response:
            assert request.method == "POST"
            assert request.url.scheme == "https"
            assert request.url.host == f"{member.lower()}.test"
            assert request.headers.get_list("content-type") == ["application/json"]
            auth = {"authorization", "x-api-key", "x-goog-api-key"} & request.headers.keys()
            [name] = auth
            prefix = "Bearer " if name == "authorization" else ""
            if request.headers.get_list(name) != [prefix + _ENV[f"MIXED_{member}"]]:
                raise AssertionError(f"Wrong credential for member {member}")
            headers = (auth | {"anthropic-version", "api-revision"}) & request.headers.keys()
            calls.append(WireCall(member, request.url.path, frozenset(headers), request.content))
            reply = respond(request)
            return reply if isinstance(reply, httpx.Response) else await reply

        clients.append(CountingAsyncClient(record))
        return clients[-1]

    async with quota_runtime(home, toml, _ENV, factory) as runtime:
        assert len(clients) == 2
        yield runtime, calls
    assert all(client.is_closed and client.close_calls == 1 for client in clients)
