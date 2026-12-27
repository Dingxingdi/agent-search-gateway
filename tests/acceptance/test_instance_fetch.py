"""Fetch the same instance configuration through installed CLI and MCP clients."""

import asyncio
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
import pytest

from agent_search_gateway.contracts.requests import URLFetchRequest, parse_fetch_request
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.llm.prompts import fetch_content_messages, judge_messages, safety_messages
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.url_store import URLStatus
from agent_search_gateway.url_normalization import normalize_url
from tests.acceptance.test_gateway_workflows import _running_daemon
from tests.support.http import llm_text_response
from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML
from tests.support.instance_gateway import CountingAsyncClient, example_runtime
from tests.support.mixed_llm import mixed_instance, mixed_runtime, mixed_toml
from tests.support.unified_quotas import quota_runtime
from tests.support.unified_search import cli

_OPTIONS = {
    "tavily": {
        "extra_body": {"format": "markdown"},
        "instances": {"advanced": {"extra_body": {"format": "text"}}},
    }
}
_INVALID = {
    "tavily": {
        "extra_body": {"format": "markdown"},
        "instances": {"advanced": {"extra_body": {"urls": ["https://private-marker.test/"]}}},
    }
}
_WARM = {"tavily": {"extra_body": {"format": "text"}}}
_ARTICLE = "Accepted article from the advanced instance."
_MIXED_FETCH = (
    mixed_toml(fetch="messages")
    + mixed_instance("first", "fetch", "chat_completions", model="fast")
    + """
[[fetch.order]]
provider = "mixed"
instance = "first"
"""
)


@pytest.mark.parametrize("cached", [True, False], ids=["ready", "cold"])
@pytest.mark.parametrize(
    "options",
    [
        # Chat permits system and max_tokens=0. Messages rejects both, even
        # when a later instance override would repair the invalid token budget.
        {"mixed": {"extra_body": {"system": "private"}}},
        {
            "mixed": {
                "extra_body": {"max_tokens": 0},
                "instances": {"reader": {"extra_body": {"max_tokens": 128}}},
            }
        },
        {"mixed": {"instances": {"reader": {"extra_body": {"max_tokens": False}}}}},
    ],
    ids=["provider", "masked", "instance"],
)
async def test_invalid_mixed_fetch_override_precedes_cached_result(
    tmp_path: Path, cached: bool, options: object
) -> None:
    async with mixed_runtime(tmp_path, _MIXED_FETCH, lambda _: httpx.Response(500)) as (
        runtime,
        calls,
    ):
        await _assert_rejected_before_fetch(runtime, options, cached=cached)
        assert not calls


@pytest.mark.parametrize("cached", [True, False], ids=["ready", "cold"])
@pytest.mark.parametrize(
    ("provider", "endpoint", "invalid", "replacement"),
    [
        ("epochal", "fetch", {"max_characters": 0}, {"max_characters": 100}),
        ("firecrawl", "scrape", {"formats": []}, {"formats": ["markdown"]}),
        (
            "parallel",
            "extract",
            {"advanced_settings": {"fetch_policy": {"max_age_seconds": 0}}},
            {"advanced_settings": {"fetch_policy": {"max_age_seconds": 600}}},
        ),
        ("keenable", "fetch", {"lang": ["en"]}, {"lang": "en"}),
    ],
)
async def test_native_fetch_instance_cannot_mask_invalid_provider_fields(
    tmp_path: Path,
    cached: bool,
    provider: str,
    endpoint: str,
    invalid: object,
    replacement: object,
) -> None:
    toml = f"""{PROCESSOR_TOML}{PUBLIC_POOL_TOML}
    [providers.{provider}]
    credentials = [{{api_url = "https://native.test", api_key_env = "NATIVE_KEY"}}]
    instances = [{{name = "one", interface = "fetch", endpoint = "{endpoint}"}}]
    """
    env = {"POST_KEY": "synthetic-post", "NATIVE_KEY": "synthetic-native"}
    row = {"extra_body": invalid, "instances": {"one": {"extra_body": replacement}}}
    calls: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500)

    def factory(**_: object) -> CountingAsyncClient:
        return CountingAsyncClient(respond)

    async with quota_runtime(tmp_path, toml, env, factory) as runtime:
        await _assert_rejected_before_fetch(runtime, {provider: row}, cached=cached)
        assert not calls


async def _assert_rejected_before_fetch(runtime: Runtime, options: object, *, cached: bool) -> None:
    url = normalize_url("https://example.org/cached")
    store = runtime.store
    ready = None
    if cached:
        async with store.serialization(url):
            store.get_or_create(url)
            store.accept_candidate(url, content=_ARTICLE)
            ready = store.mark_ready(url)
        assert ready.status is URLStatus.READY

    request = parse_fetch_request({"url": url, "focus": None, "options": options})
    flow = runtime.fetch_orchestrator
    with (
        patch.object(flow, "_run", wraps=flow._run) as run,
        patch.object(flow._request_singleflight, "do") as flight,
        patch.object(store, "serialization") as lock,
        patch.object(store, "get_or_create") as create,
        patch.object(store, "get") as lookup,
        pytest.raises(InputFailure) as caught,
    ):
        await flow.url_fetch(request)
    assert caught.value.code is ErrorCode.BAD_REQUEST
    for operation in (run, flight, lock, create, lookup):
        operation.assert_not_called()
    assert store.get(url) is ready


async def test_mixed_fetch_reprepares_after_rejection_and_resets_overrides(tmp_path: Path) -> None:
    replies = iter(("## Unavailable", f"## Content\n{_ARTICLE}", '{"ok":true}', '{"ok":true}') * 2)

    def respond(request: httpx.Request) -> httpx.Response:
        return llm_text_response(request, next(replies))

    url = normalize_url("https://example.org/first")
    other = normalize_url("https://example.org/second")
    options = {
        "mixed": {
            "extra_body": {"max_tokens": 80, "vendor": {"shared": True}},
            "instances": {
                "reader": {"extra_body": {"max_tokens": 128, "vendor": {"local": True}}},
                "first": {"extra_body": {"system": "chat only"}},
            },
        }
    }
    request = parse_fetch_request({"url": url, "focus": None, "options": options})
    async with mixed_runtime(tmp_path, _MIXED_FETCH, respond) as (runtime, calls):
        fetch = runtime.fetch_orchestrator.url_fetch
        assert await fetch(request) == _ARTICLE
        assert await fetch(URLFetchRequest(url)) == _ARTICLE
        assert len(calls) == 4
        assert await fetch(URLFetchRequest(other)) == _ARTICLE

    assert [call.member for call in calls] == ["A", "B"] * 4
    messages = fetch_content_messages(url)
    calls[0].check(
        "chat_completions",
        "fast",
        messages,
        max_tokens=80,
        vendor={"shared": True},
        system="chat only",
    )
    calls[1].check(
        "messages", "reader", messages, max_tokens=128, vendor={"shared": True, "local": True}
    )
    calls[4].check("chat_completions", "fast", fetch_content_messages(other))
    calls[5].check("messages", "reader", fetch_content_messages(other))
    for judge, safety in ((calls[2], calls[3]), (calls[6], calls[7])):
        judge.check("responses", "processor", judge_messages(_ARTICLE))
        safety.check("responses", "processor", safety_messages(_ARTICLE))


async def test_mixed_fetch_timeouts_allow_retry_of_the_same_url(tmp_path: Path) -> None:
    url = normalize_url("https://example.org/retry")
    timed_out = True
    replies = iter((f"## Content\n{_ARTICLE}", '{"ok":true}', '{"ok":true}'))

    def respond(request: httpx.Request) -> httpx.Response:
        if timed_out:
            raise httpx.ReadTimeout("Temporary failure", request=request)
        return llm_text_response(request, next(replies))

    async with mixed_runtime(tmp_path, _MIXED_FETCH, respond) as (runtime, calls):
        fetch = runtime.fetch_orchestrator.url_fetch
        with pytest.raises(ExecutionFailure) as caught:
            await fetch(URLFetchRequest(url))
        assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
        pending = runtime.store.get(url)
        assert pending is not None and pending.status is URLStatus.NEED_FETCH
        assert [call.path for call in calls] == ["/v1/chat/completions"] * 2 + ["/v1/messages"] * 2

        timed_out = False
        assert await fetch(URLFetchRequest(url)) == _ARTICLE
        ready = runtime.store.get(url)
        assert ready is not None and ready.status is URLStatus.READY
        calls[4].check("chat_completions", "fast", fetch_content_messages(url))


async def test_ordered_fetch_overrides_and_ready_reuse_across_clients() -> None:
    pytest.importorskip("mcp")
    from mcp.client import Client
    from mcp.client.stdio import StdioServerParameters

    from tests.mcp._support import http_frontend
    from tests.mcp.test_stdio import _text

    requests: list[httpx.Request] = []
    replies = {
        "Candidate content:\nbasic body": '{"ok":false}',
        "Candidate content:\nreader body": '{"ok":false}',
        "Candidate content:\nadvanced body": '{"ok":true}',
        "advanced body": _ARTICLE,
        f"Final content:\n{_ARTICLE}": '{"ok":true}',
    }

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        body = json.loads(request.content)
        if request.url.host == "jina.test":
            return httpx.Response(200, text="reader body")
        if request.url.host == "tavily.test":
            hit = {"url": body["urls"][0], "raw_content": body["extract_depth"] + " body"}
            return httpx.Response(200, json={"results": [hit]})
        assert request.url.host == "openai.test"
        return llm_text_response(request, replies[body["messages"][-1]["content"]])

    with TemporaryDirectory(dir="/tmp", prefix="asg-") as directory:
        home = Path(directory)
        paths = RuntimePaths.from_home(home)
        params = StdioServerParameters(
            command=sys.executable,
            args=["-I", "-B", "-m", "agent_search_gateway.mcp"],
            cwd=home,
            env={"HOME": str(home)},
        )
        async with (
            asyncio.timeout(30),
            example_runtime(home, respond) as runtime,
            _running_daemon(ForegroundDaemon(paths, runtime_factory=lambda: runtime)),
            Client(params, cache=None) as stdio,
            http_frontend(home) as http,
        ):
            clients = {"stdio": stdio, "http": http}

            async def fetch(source: str, url: str, options: object, *, error: bool = False) -> str:
                if source in clients:
                    args = {"url": url, "options": options}
                    result = await clients[source].call_tool("fetch", args)
                    return _text(result, error=error)
                return await cli(
                    home, source, "fetch", url, "--options", json.dumps(options), error=error
                )

            async def reject_tail(source: str, url: str) -> None:
                with (
                    patch.object(runtime.store, "serialization") as lock,
                    patch.object(runtime.store, "get_or_create") as create,
                    patch.object(runtime.store, "get") as lookup,
                ):
                    message = await fetch(source, url, _INVALID, error=True)
                    assert "private-marker" not in message
                    if source in clients:
                        assert message.startswith("bad_request:")
                    else:
                        assert "Invalid provider options" in message and "asg status" in message
                    lock.assert_not_called()
                    create.assert_not_called()
                    lookup.assert_not_called()
                assert not requests

            for source, reader in (
                ("agent-search-gateway", "stdio"),
                ("asg", "http"),
                ("stdio", "asg"),
                ("http", "agent-search-gateway"),
            ):
                url = f"https://example.org/article/{source}"
                key = normalize_url(url)
                await reject_tail(source, url)
                assert runtime.store.get(key) is None
                assert await fetch(source, url, _OPTIONS) == _ARTICLE
                assert [request.method for request in requests] == ["POST"] * 8
                llm = "https://openai.test/v1/chat/completions"
                extract = "https://tavily.test/extract"
                assert [str(request.url) for request in requests] == [
                    extract,
                    llm,
                    "https://jina.test",
                    llm,
                    extract,
                    llm,
                    llm,
                    llm,
                ]
                assert [json.loads(requests[i].content) for i in (0, 2, 4)] == [
                    {"urls": [url], "extract_depth": "basic", "format": "markdown"},
                    {"url": url},
                    {"urls": [url], "extract_depth": "advanced", "format": "text"},
                ]
                stages = [json.loads(r.content) for r in requests if str(r.url) == llm]
                assert [stage["model"] for stage in stages] == ["local_model"] * 5
                assert [stage["messages"][-1]["content"] for stage in stages] == list(replies)
                ready = runtime.store.get(key)
                assert ready is not None and ready.status is URLStatus.READY
                assert (ready.raw_content, ready.content) == ("advanced body", _ARTICLE)

                requests.clear()
                await reject_tail(reader, url)
                assert await fetch(reader, url, _WARM) == _ARTICLE
                assert not requests and runtime.store.get(key) == ready
            assert not list(paths.results_dir.glob("search-*.jsonl"))
