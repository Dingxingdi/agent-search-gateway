"""Fetch the same instance configuration through installed CLI and MCP clients."""

import asyncio
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
import pytest

from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.url_store import URLStatus
from agent_search_gateway.url_normalization import normalize_url
from tests.acceptance.test_gateway_workflows import _running_daemon
from tests.support.http import llm_text_response
from tests.support.instance_gateway import example_runtime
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
