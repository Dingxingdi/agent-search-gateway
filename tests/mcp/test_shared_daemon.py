"""Cross-frontend search and Fetch against a real gateway daemon."""

import asyncio
import io
import json
import logging
import re
import signal
import socket
import sys
from collections import Counter
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from mcp import types
from mcp.client import Client
from mcp.shared.exceptions import MCPError

from agent_search_gateway.cli.commands import run_command
from agent_search_gateway.cli.parser import build_parser
from agent_search_gateway.config import load_toml, resolve_config
from agent_search_gateway.contracts.execution import (
    AgentInvocation,
    AgentTextRunner,
    ChatMessage,
    LLMInvocation,
)
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.requests import Request, SearchEntry, SearchRequest
from agent_search_gateway.contracts.results import ErrorResponse, Response, SuccessResponse
from agent_search_gateway.credentials.pool import CredentialPool, CredentialReservation
from agent_search_gateway.credentials.rate_limit import RateGate, make_rate_gate
from agent_search_gateway.daemon.protocol import parse_response_frame, send_request
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.errors import (
    UNAVAILABLE_MESSAGE,
    ErrorCode,
    ExecutionFailure,
    ProtocolFailure,
)
from agent_search_gateway.mcp.adapter import GatewayAdapter
from agent_search_gateway.mcp.server import create_http_app, create_server
from agent_search_gateway.observability.request_ids import current_request_id
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.runtime import resources as runtime_module
from agent_search_gateway.search.execution import SearchExecutor
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.result_writer import ResultWriter
from agent_search_gateway.storage.url_store import URLStatus
from agent_search_gateway.url_normalization import normalize_url
from tests.acceptance.test_gateway_workflows import (
    _filtering_cli,
    _running_daemon,
    _successful_path,
)
from tests.acceptance.test_search_cost_arxiv_proxy_cli import (
    _CHAT,
    _CROSSREF,
    _SEARCH,
    _TARGET,
    _completion,
    _gateway,
    _metadata,
)
from tests.docs.test_installation_contract import mcp_request_examples
from tests.doctor.test_validation_parity import _DISK_CONFIG, _disk_environment
from tests.mcp._support import Frontend, captured_stdio, http_frontend, http_session, running_http
from tests.mcp.test_stdio import _text
from tests.mcp.wheel_smoke import _run
from tests.support.acceptance import (
    FilteringAcceptanceRuntime,
    build_acceptance_runtime,
    build_filtering_acceptance_runtime,
)
from tests.support.agent_search import web_markdown
from tests.support.controlled import ManualClock
from tests.support.fakes import FakeLLMClient
from tests.support.instance_gateway import example_runtime
from tests.support.llm_stages import pooled_test_llm
from tests.support.search_view import SearchRunnerAdapter, agent_instance, llm_instance, search_view
from tests.support.unified_quotas import QuotaClock, QuotaTraffic
from tests.support.unified_search import (
    LATE_LAST,
    PAPER,
    UNION,
    cli,
    extension_gateway,
    gateway_events,
    unified_gateway,
)

_ARTICLE = "Clean article for public output."
_PRIVATE_BODY = "Private synthetic article body with enough text for evaluation."
_UNSAFE_BODY = "Private synthetic unsafe article that must never reach a client."
_UNSAFE_CLEAN = "Private cleaned text rejected by the safety stage."
_STAGES = ("judge", "content_clean", "safety", "focus_summary")


@asynccontextmanager
async def _web_daemon(paths: RuntimePaths) -> AsyncIterator[list[str]]:
    events: list[str] = []
    config = resolve_config(
        {
            "providers": {
                "tavily": {
                    "instances": [
                        {
                            "name": "search",
                            "interface": "web",
                            "endpoint": "search",
                            "enabled": True,
                        },
                        {
                            "name": "extract",
                            "interface": "fetch",
                            "endpoint": "extract",
                            "enabled": True,
                        },
                    ],
                    "credentials": [{"api_key_env": "TEST_KEY", "api_url": "https://tavily.test"}],
                },
                "chat": {
                    "type": "llm",
                    "instances": [
                        {
                            "protocol": "openai",
                            "endpoint": "chat_completions",
                            "name": stage,
                            "interface": "processing",
                            "model": stage,
                            "enabled": True,
                        }
                        for stage in _STAGES
                    ],
                    "credentials": [{"api_key_env": "LLM_TEST", "api_url": "https://llm.test"}],
                },
            },
            "fetch_llm": {
                stage: {"providers": [{"provider": "chat", "instance": stage}]} for stage in _STAGES
            },
            "retry": {"max_attempts": 1},
        },
        builtin_definitions(),
        {"TEST_KEY": "offline-credential", "LLM_TEST": "offline-llm"},
    )

    def upstream(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if request.url.host == "tavily.test":
            if request.url.path == "/search":
                events.append("search")
                query = payload["query"]
                hit = {"url": f"https://example.test/{query}", "content": "Keyword abstract"}
                if query == "natural":
                    hit["raw_content"] = _PRIVATE_BODY
                return httpx.Response(200, json={"results": [hit]})
            assert request.url.path == "/extract"
            events.append("fetch")
            (url,) = payload["urls"]
            raw = _UNSAFE_BODY if url.endswith("/unsafe") else _PRIVATE_BODY
            return httpx.Response(200, json={"results": [{"url": url, "raw_content": raw}]})
        assert request.url.host == "llm.test"
        stage = payload["model"]
        events.append(stage)
        prompt = payload["messages"][1]["content"]
        reply = {
            "judge": '{"ok":true}',
            "content_clean": _UNSAFE_CLEAN if _UNSAFE_BODY in prompt else _ARTICLE,
            "safety": json.dumps({"ok": _UNSAFE_CLEAN not in prompt}),
            "focus_summary": "Focused article.",
        }[stage]
        return httpx.Response(200, json={"choices": [{"message": {"content": reply}}]})

    runtime = await Runtime.build(
        config,
        paths,
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(upstream)),
    )
    async with _running_daemon(ForegroundDaemon(paths, runtime_factory=lambda: runtime)):
        yield events


@pytest.fixture
async def web_daemon(mcp_home: Path) -> AsyncIterator[tuple[RuntimePaths, list[str]]]:
    paths = RuntimePaths.from_home(mcp_home)
    async with _web_daemon(paths) as events:
        yield paths, events


async def _search_file_text(client: Client, paths: RuntimePaths, **arguments: object) -> str:
    pattern = "search-*.jsonl"
    before = set(paths.results_dir.glob(pattern))
    response = await client.call_tool("search", arguments)
    files = set(paths.results_dir.glob(pattern)) - before
    assert len(files) == 1
    text = files.pop().read_bytes().decode("utf-8")
    assert _text(response) == text
    return text


_PARALLEL_SEARCH = "https://parallel.test/v1/search"
_PARALLEL_FETCH = "https://parallel.test/v1/extract"


@asynccontextmanager
async def _options_daemon(paths: RuntimePaths) -> AsyncIterator[list[httpx.Request]]:
    calls: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        endpoint = str(request.url.copy_with(query=None))
        if endpoint == _PARALLEL_SEARCH:
            hit = {"url": "https://example.test/search", "excerpts": ["Abstract"]}
            return httpx.Response(200, json={"results": [hit]})
        if endpoint == _PARALLEL_FETCH:
            (url,) = json.loads(request.content)["urls"]
            row = {"url": url, "full_content": "Article\n雪"}
            return httpx.Response(200, json={"results": [row], "errors": []})
        if endpoint == _CROSSREF:
            item = {"DOI": "10.1000/example", "title": ["Crossref paper"]}
            return httpx.Response(200, json={"message": {"items": [item]}})
        assert endpoint == _CHAT
        if json.loads(request.content)["model"] == "lookup":
            return _completion(request, web_markdown("https://example.test/llm", "LLM result"))
        return _completion(request)

    defaults = {
        "instances": [
            {
                "interface": "web",
                "endpoint": "search",
                "name": "web",
                "enabled": True,
                "extra_body": {
                    "mode": "turbo",
                    "advanced_settings": {
                        "fetch_policy": {
                            "max_age_seconds": 3600,
                            "timeout_seconds": 15,
                            "disable_cache_fallback": True,
                        }
                    },
                },
            },
            {
                "interface": "fetch",
                "endpoint": "extract",
                "name": "fetch",
                "enabled": True,
                "extra_body": {"advanced_settings": {"fetch_policy": {"max_age_seconds": 7200}}},
            },
        ],
    }
    academic = {
        "instances": [
            {"interface": "academic", "endpoint": "works", "name": "academic", "enabled": True}
        ],
        "credentials": [{"api_url": "https://crossref.test"}],
    }
    chat = {
        "type": "llm",
        "credentials": [{"api_url": "https://llm.test", "api_key_env": "TEST_KEY"}],
        "instances": [
            {
                "name": "web",
                "interface": "web",
                "protocol": "openai",
                "endpoint": "chat_completions",
                "enabled": True,
                "model": "lookup",
                "extra_body": {"temperature": 1, "top_p": 0.9},
            }
        ],
    }
    async with _gateway(
        paths,
        httpx.MockTransport(upstream),
        web=("parallel",),
        web_options={"parallel": defaults},
        academic={"crossref": academic},
        overrides={"providers": {"chat": chat}},
    ):
        yield calls


async def _socket_response(
    paths: RuntimePaths, tool: str, arguments: dict[str, object]
) -> Response:
    reader, writer = await asyncio.open_unix_connection(paths.socket_file)
    try:
        writer.write(json.dumps({"type": tool, **arguments}).encode() + b"\n")
        await writer.drain()
        line = await reader.readline()
        assert line.endswith(b"\n")
        return parse_response_frame(line[:-1])
    finally:
        writer.close()
        await writer.wait_closed()


async def _socket_text(paths: RuntimePaths, tool: str, arguments: dict[str, object]) -> str:
    response = await _socket_response(paths, tool, arguments)
    assert isinstance(response, SuccessResponse)
    return response.text


async def test_display_fields_rejected_by_mcp_and_gateway(
    web_daemon: tuple[RuntimePaths, list[str]], frontend: Frontend
) -> None:
    paths, calls = web_daemon
    fetch: dict[str, object] = {"url": "https://example.test/", "focus": None}
    search: dict[str, object] = {"keywords": ["q"]}
    async with asyncio.timeout(25), frontend("auto") as client:
        for field in ("model", "interface", "protocol", "endpoint"):
            display = {field: "private-marker"}
            for tool, arguments in (
                ("search", {**search, **display}),
                ("search", {**search, "providers": {"tavily": [display]}}),
                ("fetch", {**fetch, **display}),
                ("fetch", {**fetch, "options": {"tavily": display}}),
                ("fetch", {**fetch, "options": {"tavily": {"instances": {"extract": display}}}}),
            ):
                with pytest.raises(MCPError) as rejected:
                    await client.call_tool(tool, arguments)
                assert rejected.value.code == types.INVALID_PARAMS
                assert "private-marker" not in str(rejected.value)
                response = await _socket_response(paths, tool, arguments)
                assert isinstance(response, ErrorResponse)
                assert response.error is ErrorCode.BAD_REQUEST
                assert "private-marker" not in response.message

        # A syntactically valid but incompatible target reaches the daemon as a business call.
        for tool, arguments in (
            ("search", {**search, "providers": {"tavily": [{"instance": "extract"}]}}),
            ("fetch", {**fetch, "options": {"tavily": {"instances": {"search": {}}}}}),
        ):
            error = _text(await client.call_tool(tool, arguments), error=True)
            assert error.startswith("bad_request:")
    assert not calls and not list(paths.results_dir.glob("*.jsonl"))


async def _check_search_results(
    paths: RuntimePaths,
    clients: tuple[Client, Client],
    kind: str,
    provider: str,
    native: dict[str, object],
) -> dict[str, object]:
    before = set(paths.results_dir.resolve().glob("search-*.jsonl"))
    entry: dict[str, object] = {
        "instance": "academic" if kind == "academic" else "web",
        "extra_body": native,
    }
    providers = {provider: [entry]}
    arguments: dict[str, object] = {"providers": providers}
    if kind == "llm":
        arguments["question"] = "retrieval"
        field = "--question"
    else:
        arguments["keywords"] = ["retrieval"]
        field = "--keywords"
    argv = ["search", field, "retrieval", "--providers", json.dumps(providers)]
    cli = _successful_path(await _filtering_cli(paths, argv))
    data = cli.read_bytes()
    direct = Path(await _socket_text(paths, "search", arguments))
    assert direct.read_bytes() == data
    for client in clients:
        text = await _search_file_text(client, paths, **arguments)
        assert text.encode() == data
    # The daemon returns resolved paths, including when /tmp is a symlink on macOS.
    files = set(paths.results_dir.resolve(strict=True).glob("search-*.jsonl")) - before
    assert len(files) == 4 and {cli, direct} <= files
    assert all(re.fullmatch(r"search-[0-9a-f]{8}\.jsonl", file.name) for file in files)
    assert all(key not in data.decode() for key in ("options", "extra_body", *native))
    row = json.loads(data)
    assert isinstance(row, dict)
    return row


async def _check_fetch_results(
    paths: RuntimePaths, clients: tuple[Client, Client], calls: list[httpx.Request]
) -> None:
    options = {
        "parallel": {"extra_body": {"advanced_settings": {"fetch_policy": {"timeout_seconds": 6}}}}
    }
    text = "Article\n雪"
    for source in ("cli", "socket", "stdio", "http"):
        url = f"https://example.test/{source}"
        arguments: dict[str, object] = {"url": url, "focus": None, "options": options}
        if source == "cli":
            argv = ["fetch", url, "--options", json.dumps(options)]
            assert await _filtering_cli(paths, argv) == (0, text + "\n", "")
        elif source == "socket":
            assert await _socket_text(paths, "fetch", arguments) == text
        else:
            client = clients[0] if source == "stdio" else clients[1]
            assert _text(await client.call_tool("fetch", arguments)) == text
        fetch, judge, safety = calls
        assert [(request.method, str(request.url)) for request in calls] == [
            ("POST", _PARALLEL_FETCH),
            ("POST", _CHAT),
            ("POST", _CHAT),
        ]
        assert json.loads(fetch.content) == {
            "urls": [url],
            "advanced_settings": {
                "full_content": True,
                "fetch_policy": {"max_age_seconds": 7200, "timeout_seconds": 6},
            },
        }
        assert [json.loads(r.content)["model"] for r in (judge, safety)] == ["judge", "safety"]
        calls.clear()

    warm = {
        "url": "https://example.test/cli",
        "options": {"parallel": {"extra_body": {"objective": "other"}}},
    }
    for client in clients:
        assert _text(await client.call_tool("fetch", warm)) == text
        assert not calls


async def test_fetch_options_do_not_force_decodo_or_bypass_cache(
    mcp_home: Path, frontend: Frontend
) -> None:
    paths = RuntimePaths.from_home(mcp_home)
    calls: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        if request.url.host == "llm.test":
            calls.append(json.loads(request.content)["model"])
            return _completion(request)
        calls.append(request.url.host)
        assert request.url.host == "firecrawl.test"
        return httpx.Response(200, json={"success": True, "data": {"markdown": _ARTICLE}})

    async with (
        asyncio.timeout(25),
        _gateway(
            paths,
            httpx.MockTransport(upstream),
            web=("firecrawl", "decodo"),
            fetch_order=["firecrawl", "decodo"],
        ),
        frontend("auto") as client,
    ):
        url = "https://example.org/"
        providers = json.loads(_text(await client.call_tool("status")))["providers"]
        assert {"decodo", "firecrawl"} <= providers.keys()
        assert not calls
        args = mcp_request_examples()["decodo"]
        assert args["url"] == url
        assert _text(await client.call_tool("fetch", args)) == _ARTICLE
        prepared = ["firecrawl.test", "judge", "safety"]
        assert calls == prepared
        for focus in (None, "  "):
            assert _text(await client.call_tool("fetch", {**args, "focus": focus})) == _ARTICLE
        assert calls == prepared
        summary = await client.call_tool("fetch", {**args, "focus": "topic"})
        assert _text(summary) == "Focused summary"
        assert _text(await client.call_tool("fetch", {"url": url})) == _ARTICLE
        assert calls == [*prepared, "focus_summary"]


async def test_static_catalog_across_daemon_inventories(mcp_home: Path) -> None:
    paths = RuntimePaths.from_home(mcp_home)
    with captured_stdio(mcp_home) as capture:
        async with asyncio.timeout(25), capture.client as stdio, http_frontend(mcp_home) as http:
            offline = (await stdio.list_tools()).tools
            assert (await http.list_tools()).tools == offline
            for daemon, name in ((_web_daemon, "tavily"), (_options_daemon, "parallel")):
                async with daemon(paths) as calls:
                    for client in (stdio, http):
                        inventory = json.loads(_text(await client.call_tool("status")))
                        assert name in inventory["providers"]
                        assert (await client.list_tools()).tools == offline
                    assert not calls


async def test_invalid_tail_prevents_deep_call_then_same_session_recovers(
    mcp_home: Path, frontend: Frontend
) -> None:
    paths = RuntimePaths.from_home(mcp_home)
    sends: list[tuple[str, str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sends.append((request.method, str(request.url), json.loads(request.content)))
        hit = {"url": "https://example.org/deep", "content": "Deep result"}
        return httpx.Response(200, json={"results": [hit]})

    question = "Which studies evaluate retrieval?"
    deep = {"instance": "deep", "extra_body": {"max_results": 5}}
    async with (
        asyncio.timeout(25),
        example_runtime(mcp_home, respond) as runtime,
        _running_daemon(ForegroundDaemon(paths, runtime_factory=lambda: runtime)),
        frontend("auto") as client,
    ):
        for invalid in (
            {"instance": "missing"},
            {"instance": "fast", "extra_body": {"query": "private-marker"}},
        ):
            result = await client.call_tool(
                "search", {"question": question, "providers": {"tavily": [deep, invalid]}}
            )
            error = _text(result, error=True)
            assert error.startswith("bad_request:") and "private-marker" not in error
            assert not sends and not list(paths.results_dir.glob("search-*.jsonl"))

        text = await _search_file_text(
            client, paths, question=question, providers={"tavily": [deep]}
        )
        assert sends == [
            (
                "POST",
                "https://tavily.test/search",
                {"query": question, "search_depth": "advanced", "max_results": 5},
            )
        ]
        assert text == '{"type":"web","url":"https://example.org/deep","abstract":"Deep result"}\n'


async def test_native_options_across_cli_socket_stdio_http(mcp_home: Path) -> None:
    paths = RuntimePaths.from_home(mcp_home)
    with captured_stdio(mcp_home) as capture:
        async with (
            asyncio.timeout(25),
            _options_daemon(paths) as calls,
            capture.client as stdio,
            http_frontend(mcp_home) as http,
        ):
            clients = (stdio, http)
            options: dict[str, object] = {
                "objective": "Find benchmark reports",
                "advanced_settings": {
                    "fetch_policy": {"timeout_seconds": 8, "disable_cache_fallback": False}
                },
            }
            hit = await _check_search_results(paths, clients, "web", "parallel", options)
            assert hit == {
                "type": "web",
                "url": "https://example.test/search",
                "abstract": "Abstract",
            }
            assert [(r.method, str(r.url)) for r in calls] == [("POST", _PARALLEL_SEARCH)] * 4
            assert [json.loads(r.content) for r in calls] == [
                {
                    "search_queries": ["retrieval"],
                    "mode": "turbo",
                    "objective": "Find benchmark reports",
                    "advanced_settings": {
                        "fetch_policy": {
                            "max_age_seconds": 3600,
                            "timeout_seconds": 8,
                            "disable_cache_fallback": False,
                        }
                    },
                }
            ] * 4
            calls.clear()

            paper = await _check_search_results(
                paths,
                clients,
                "academic",
                "crossref",
                {"rows": 3, "filter": "type:journal-article"},
            )
            assert paper["type"] == "paper"
            assert paper["title"] == "Crossref paper" and paper["sources"] == ["crossref"]
            assert len(calls) == 4
            for request in calls:
                assert request.method == "GET"
                assert str(request.url.copy_with(query=None)) == _CROSSREF
                assert request.url.params.multi_items() == [
                    ("query", "retrieval"),
                    ("rows", "3"),
                    ("filter", "type:journal-article"),
                ]
            calls.clear()

            llm = await _check_search_results(paths, clients, "llm", "chat", {"temperature": 0})
            assert llm == {
                "type": "web",
                "url": "https://example.test/llm",
                "abstract": "LLM result",
            }
            assert [(r.method, str(r.url)) for r in calls] == [("POST", _CHAT)] * 4
            assert [json.loads(r.content) for r in calls] == [
                {
                    "model": "lookup",
                    "temperature": 0,
                    "top_p": 0.9,
                    "messages": [
                        {
                            "role": "system",
                            "content": (
                                "Find relevant web results. Return only repeated blocks in this "
                                "exact restricted format:\n## Result\nURL: https://example.com/page\n"
                                "Abstract: concise non-empty summary\n"
                                "Do not use Markdown links or other result formats."
                            ),
                        },
                        {"role": "user", "content": "retrieval"},
                    ],
                }
            ] * 4
            calls.clear()
            await _check_fetch_results(paths, clients, calls)

            for client in clients:
                invalid_entry = {"extra_body": {"search_queries": ["private-marker"]}}
                for invalid in (
                    {"keywords": ["q"], "providers": {"private-marker": [{}]}},
                    {"keywords": ["q"], "providers": {"parallel": [invalid_entry]}},
                ):
                    rejected = _text(await client.call_tool("search", invalid), error=True)
                    assert rejected == (
                        "bad_request: Invalid request. Check the supplied selectors and options."
                        " Use status to choose an instance."
                        " Model and interface are display fields only."
                    )
                    assert not calls
                await _search_file_text(
                    client,
                    paths,
                    keywords=["retrieval"],
                    providers={"parallel": [{"instance": "web"}]},
                )
                (request,) = calls
                assert json.loads(request.content) == {
                    "search_queries": ["retrieval"],
                    "mode": "turbo",
                    "advanced_settings": {
                        "fetch_policy": {
                            "max_age_seconds": 3600,
                            "timeout_seconds": 15,
                            "disable_cache_fallback": True,
                        },
                    },
                }
                calls.clear()

        capture.stderr.seek(0)
        assert "private-marker" not in capture.stderr.read()
        assert b"private-marker" not in capture.stdout and b"objective" not in capture.stdout


async def test_keyword_admission_and_fetch_cache_across_cli_stdio_http(
    mcp_home: Path,
    web_daemon: tuple[RuntimePaths, list[str]],
) -> None:
    paths, events = web_daemon
    with captured_stdio(mcp_home) as capture:
        async with asyncio.timeout(15), capture.client as stdio, http_frontend(mcp_home) as http:
            cli_url = "https://example.test/cli"
            output = _successful_path(await _filtering_cli(paths, ["search", "--keywords", "cli"]))
            assert json.loads(output.read_text(encoding="utf-8")) == {
                "type": "web",
                "url": cli_url,
                "abstract": "Keyword abstract",
            }
            assert _text(await stdio.call_tool("fetch", {"url": cli_url})) == _ARTICLE
            work = ["search", "fetch", "judge", "content_clean", "safety"]
            assert events == work

            http_url = "https://example.test/http"
            text = await _search_file_text(http, paths, keywords=["http"])
            assert json.loads(text) == {
                "type": "web",
                "url": http_url,
                "abstract": "Keyword abstract",
            }
            assert await _filtering_cli(paths, ["fetch", http_url]) == (0, _ARTICLE + "\n", "")
            assert events == work * 2
            for client in (stdio, http):
                assert _text(await client.call_tool("fetch", {"url": http_url})) == _ARTICLE
            assert events == work * 2


@pytest.mark.parametrize(
    ("target", "expected"), [("ready", _ARTICLE), ("unsafe", UNAVAILABLE_MESSAGE)]
)
async def test_direct_fetch_and_later_search_share_state_across_frontends(
    mcp_home: Path, web_daemon: tuple[RuntimePaths, list[str]], target: str, expected: str
) -> None:
    paths, events = web_daemon

    async def check_fetch(client: Client | None, url: str) -> None:
        if client is None:
            assert await _filtering_cli(paths, ["fetch", url]) == (0, expected + "\n", "")
        else:
            assert _text(await client.call_tool("fetch", {"url": url})) == expected

    with captured_stdio(mcp_home) as capture:
        async with asyncio.timeout(25), capture.client as stdio, http_frontend(mcp_home) as http:
            for source, first in (("cli", None), ("stdio", stdio), ("http", http)):
                query = f"{source}/{target}"
                url = f"https://example.test/{query}"
                before = len(events)
                await check_fetch(first, url)
                prepared = ["fetch", "judge", "content_clean", "safety"]
                assert events[before:] == prepared
                for other in (None, stdio, http):
                    if other is not first:
                        await check_fetch(other, url)
                assert events[before:] == prepared

                text = await _search_file_text(http, paths, keywords=[query])
                assert json.loads(text) == {
                    "type": "web",
                    "url": url,
                    "abstract": "Keyword abstract",
                }
                await check_fetch(first, url)
                invalid = {"tavily": {"extra_body": {"urls": ["https://other.test/"]}}}
                for candidate, code in (("ftp://bad.test", "invalid_url"), (url, "bad_request")):
                    args = {"url": candidate, "options": invalid}
                    error = _text(await http.call_tool("fetch", args), error=True)
                    assert error.startswith(f"{code}: ")
                fresh = {
                    "url": url,
                    "options": {"tavily": {"extra_body": {"extract_depth": "advanced"}}},
                }
                assert _text(await http.call_tool("fetch", fresh)) == expected
                assert events[before:] == [*prepared, "search"]


async def test_natural_body_deferred_stages_run_only_on_fetch(
    mcp_home: Path,
    web_daemon: tuple[RuntimePaths, list[str]],
) -> None:
    paths, events = web_daemon
    async with asyncio.timeout(15), http_frontend(mcp_home) as client:
        text = await _search_file_text(client, paths, keywords=["natural"])
        url = "https://example.test/natural"
        assert json.loads(text) == {"type": "web", "url": url, "abstract": "Keyword abstract"}
        assert events == ["search"]
        assert await _filtering_cli(paths, ["fetch", url, "subject"]) == (
            0,
            "Focused article.\n",
            "",
        )
        assert events == ["search", "judge", "content_clean", "safety", "focus_summary"]


async def test_direct_unavailable_fetch_cache_is_distinct_from_invalid_url(
    mcp_home: Path,
    web_daemon: tuple[RuntimePaths, list[str]],
) -> None:
    paths, events = web_daemon
    async with asyncio.timeout(15), http_frontend(mcp_home) as client:
        url = "https://example.test/unsafe"
        invalid = _text(await client.call_tool("fetch", {"url": "ftp://private.test"}), error=True)
        assert ErrorCode.INVALID_URL.value in invalid
        assert all(secret not in invalid for secret in (_UNSAFE_BODY, _UNSAFE_CLEAN))
        assert events == []
        assert _text(await client.call_tool("fetch", {"url": url})) == UNAVAILABLE_MESSAGE
        assert events == ["fetch", "judge", "content_clean", "safety"]
        text = await _search_file_text(client, paths, keywords=["unsafe"])
        assert json.loads(text) == {"type": "web", "url": url, "abstract": "Keyword abstract"}
        work = ["fetch", "judge", "content_clean", "safety", "search"]
        assert events == work
        assert await _filtering_cli(paths, ["fetch", url]) == (
            0,
            UNAVAILABLE_MESSAGE + "\n",
            "",
        )
        assert _text(await client.call_tool("fetch", {"url": url})) == UNAVAILABLE_MESSAGE
        assert events == work


async def test_fetch_reuses_suppressed_candidate_across_frontends(mcp_home: Path) -> None:
    paths = RuntimePaths.from_home(mcp_home)
    searches: list[str] = []
    stages: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        endpoint = str(request.url.copy_with(query=None))
        if endpoint == _CHAT:
            payload = json.loads(request.content)
            stages.append(payload["model"])
            assert _ARTICLE in payload["messages"][-1]["content"]
            return _completion(request)
        searches.append(endpoint)
        if endpoint == _SEARCH:
            return _metadata()
        if endpoint == "https://exa.test/search":
            row = {"url": _TARGET, "highlights": ["Later abstract"], "text": _ARTICLE}
            return httpx.Response(200, json={"results": [row]})
        assert endpoint == _CROSSREF
        paper = {"DOI": "10.1000/example", "title": ["Shared landing page"], "URL": _TARGET}
        return httpx.Response(200, json={"message": {"items": [paper]}})

    crossref = {
        "instances": [
            {"interface": "academic", "endpoint": "works", "name": "academic", "enabled": True}
        ],
        "credentials": [{"api_url": "https://crossref.test"}],
    }
    async with (
        asyncio.timeout(15),
        _gateway(
            paths,
            httpx.MockTransport(upstream),
            web=("firecrawl", "exa"),
            academic={"crossref": crossref},
        ) as runtime,
        http_frontend(mcp_home) as client,
    ):
        path = _successful_path(await _filtering_cli(paths, ["search", "--keywords", "article"]))
        row = json.loads(path.read_text(encoding="utf-8"))
        assert (row["type"], row["url"], row["sources"]) == ("paper", _TARGET, ["crossref"])
        assert Counter(searches) == Counter([_SEARCH, "https://exa.test/search", _CROSSREF])
        assert not stages
        url = normalize_url(_TARGET)
        cached = runtime.store.get(url)
        assert cached is not None and cached.status is URLStatus.NEED_JUDGE
        assert cached.abstract == "Abstract"
        assert (cached.raw_content, cached.content) == (_ARTICLE, _ARTICLE)

        assert _text(await client.call_tool("fetch", {"url": _TARGET})) == _ARTICLE
        assert stages == ["judge", "safety"]
        ready = runtime.store.get(url)
        assert ready is not None and ready.status is URLStatus.READY
        assert (ready.raw_content, ready.content) == (_ARTICLE, _ARTICLE)
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, _ARTICLE + "\n", "")
        assert stages == ["judge", "safety"]
        assert len(searches) == 3


async def test_paper_admission_includes_landing_url_and_excludes_pdf(mcp_home: Path) -> None:
    paths = RuntimePaths.from_home(mcp_home)
    runtime = build_acceptance_runtime(paths)
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
    async with asyncio.timeout(15), _running_daemon(daemon), http_frontend(mcp_home) as client:
        text = await _search_file_text(
            client,
            paths,
            keywords=["academic topic"],
            providers={
                "openalex": [{"instance": "search"}],
                "core": [{"instance": "search"}],
                "crossref": [{"instance": "search"}],
            },
        )
        first = json.loads(text.splitlines()[0])
        assert first["type"] == "paper"
        assert first["url"] == "https://example.com/paper"
        assert first["pdf_url"] == "https://repository.example/paper.pdf"
        landing = normalize_url(first["url"])
        pdf = normalize_url(first["pdf_url"])
        assert runtime.store.get(landing) is not None and runtime.store.get(pdf) is None
        assert not runtime.fetch_provider.calls
        for target in (pdf, landing):
            assert _text(await client.call_tool("fetch", {"url": target})) == "Full article content"
        assert runtime.fetch_provider.calls == [pdf, landing]


class _ModelClient(FakeLLMClient):
    async def complete_text(
        self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
    ) -> str:
        self.text_calls.append((invocation, tuple(messages)))
        return web_markdown(f"https://example.com/web/{self.name}/{invocation.model}")


def _recording_agent(recorder: _ModelClient) -> AgentTextRunner:
    async def run(model: str | None, messages: Sequence[ChatMessage]) -> str:
        assert model is not None
        return await recorder.complete_text(LLMInvocation(recorder.name, model), messages)

    return run


@pytest.mark.parametrize("kind", ["llm", "agent"])
async def test_explicit_entries_reach_selected_model_invocations(
    mcp_home: Path, frontend: Frontend, kind: str
) -> None:
    paths = RuntimePaths.from_home(mcp_home)
    runtime = build_filtering_acceptance_runtime(paths)
    recorders = {name: _ModelClient(name) for name in runtime.llm_clients}
    models = [
        ("openai_main", "standard", "gpt-5"),
        ("openai_main", "small", "gpt-5-mini"),
        ("azure_main", "standard", "gpt-5"),
    ]
    if kind == "llm":
        clients = {name: pooled_test_llm(recorder) for name, recorder in recorders.items()}
        view = search_view(
            *(
                llm_instance(
                    clients[name],
                    LLMInvocation(name, model),
                    instance=instance,
                    endpoint="chat_completions",
                )
                for name, instance, model in models
            )
        )
    else:
        runners = {
            name: SearchRunnerAdapter(_recording_agent(recorder))
            for name, recorder in recorders.items()
        }
        view = search_view(
            *(
                agent_instance(runners[name], AgentInvocation(name, model), instance=instance)
                for name, instance, model in models
            )
        )
    runtime.search_orchestrator = SearchExecutor(
        search_view=view, store=runtime.store, result_writer=ResultWriter(paths.results_dir)
    )
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
    async with asyncio.timeout(25), _running_daemon(daemon), frontend("auto") as client:
        for bad in (
            {"OpenAI_main": [{"instance": "standard"}]},
            {"openai_main": [{"instance": "standard"}, {"instance": "unknown"}]},
        ):
            unmatched = await client.call_tool(
                "search", {"question": "unmatched", "providers": bad}
            )
            assert ErrorCode.BAD_REQUEST.value in _text(unmatched, error=True)
        assert all(not recorder.text_calls for recorder in recorders.values())
        assert not list(paths.results_dir.glob("*.jsonl"))

        primary = ("openai_main", "gpt-5")
        key = "openai_main"
        cases: list[tuple[str, dict[str, object], list[tuple[str, str]]]] = [
            (
                "two models",
                {key: [{"instance": "standard"}, {"instance": "small"}]},
                [primary, ("openai_main", "gpt-5-mini")],
            ),
            (
                "two aliases",
                {
                    key: [{"instance": "standard"}],
                    "azure_main": [{"instance": "standard"}],
                },
                [primary, ("azure_main", "gpt-5")],
            ),
            ("one model", {key: [{"instance": "standard"}]}, [primary]),
            (
                "all models",
                {key: [{}]},
                [primary, ("openai_main", "gpt-5-mini")],
            ),
        ]
        expected_calls: Counter[tuple[str, str, str]] = Counter()
        for prompt, providers, selected in cases:
            text = await _search_file_text(client, paths, question=prompt, providers=providers)
            rows = [json.loads(line) for line in text.splitlines()]
            assert [row["url"] for row in rows] == [
                f"https://example.com/web/{provider}/{model}" for provider, model in selected
            ]
            assert all(row["type"] == "web" for row in rows)
            expected_calls.update((provider, model, prompt) for provider, model in selected)
            assert (
                Counter(
                    (name, invocation.model, messages[-1]["content"])
                    for name, recorder in recorders.items()
                    for invocation, messages in recorder.text_calls
                )
                == expected_calls
            )
            assert all(
                "## Result" in messages[0]["content"] and "## Paper" not in messages[0]["content"]
                for recorder in recorders.values()
                for _, messages in recorder.text_calls
            )


@pytest.fixture
async def filtering_daemon(
    mcp_home: Path,
) -> AsyncIterator[tuple[RuntimePaths, FilteringAcceptanceRuntime]]:
    paths = RuntimePaths.from_home(mcp_home)
    runtime = build_filtering_acceptance_runtime(paths)
    async with _running_daemon(ForegroundDaemon(paths, runtime_factory=lambda: runtime)):
        yield paths, runtime


@pytest.mark.parametrize(("kind", "alias"), [("keyword", "beta"), ("paper", "openalex")])
async def test_provider_selector_reaches_only_the_requested_search_provider(
    filtering_daemon: tuple[RuntimePaths, FilteringAcceptanceRuntime],
    frontend: Frontend,
    kind: str,
    alias: str,
) -> None:
    paths, runtime = filtering_daemon
    async with asyncio.timeout(25), frontend("auto") as client:
        text = await _search_file_text(
            client, paths, keywords=["selected"], providers={alias: [{"instance": "search"}]}
        )
        assert json.loads(text)["url"] == f"https://example.com/{kind}/{alias}"
        for keyword in runtime.keyword_providers:
            assert keyword.calls == (["selected"] if keyword.name == alias else [])
        for academic in runtime.academic_providers:
            assert academic.calls == (["selected"] if academic.name == alias else [])


async def test_keyword_partial_success_and_all_failed_selection(
    filtering_daemon: tuple[RuntimePaths, FilteringAcceptanceRuntime], frontend: Frontend
) -> None:
    paths, runtime = filtering_daemon
    alpha, beta = runtime.keyword_providers
    alpha.failure = ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "offline provider failed")
    async with asyncio.timeout(25), frontend("auto") as client:
        text = await _search_file_text(
            client,
            paths,
            keywords=["partial"],
            providers={"alpha": [{"instance": "search"}], "beta": [{"instance": "search"}]},
        )
        assert json.loads(text) == {
            "type": "web",
            "url": "https://example.com/keyword/beta",
            "abstract": "beta",
        }
        assert alpha.calls == beta.calls == ["partial"]
        files = set(paths.results_dir.glob("*.jsonl"))
        failed = await client.call_tool(
            "search", {"keywords": ["failed"], "providers": {"alpha": [{"instance": "search"}]}}
        )
        assert ErrorCode.ALL_PROVIDERS_FAILED.value in _text(failed, error=True)
        assert alpha.calls == ["partial", "failed"]
        assert beta.calls == ["partial"]
        assert set(paths.results_dir.glob("*.jsonl")) == files


class _SearchBarrier:
    """Record physical Firecrawl sends and hold selected queries at the upstream."""

    def __init__(self, held: Sequence[str]) -> None:
        self.held = set(held)
        self.release = asyncio.Event()
        self.arrivals: asyncio.Queue[str] = asyncio.Queue()
        self.sends: list[tuple[str, str]] = []
        self.in_flight = 0

    async def respond(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v2/search"
        query = json.loads(request.content)["query"]
        self.sends.append((query, request.url.host))
        self.arrivals.put_nowait(query)
        self.in_flight += 1
        try:
            if query in self.held:
                await asyncio.wait_for(self.release.wait(), timeout=10)
            return _metadata(url=f"https://article.test/{query}")
        finally:
            self.in_flight -= 1


@asynccontextmanager
async def _scheduled_gateway(
    home: Path, upstream: _SearchBarrier, **options: object
) -> AsyncIterator[tuple[Runtime, Client, Client]]:
    with captured_stdio(home) as capture:
        async with (
            asyncio.timeout(25),
            _gateway(
                RuntimePaths.from_home(home),
                httpx.MockTransport(upstream.respond),
                web=("firecrawl",),
                web_options={"firecrawl": options},
                environ={"FIRST": "offline-first", "SECOND": "offline-second"},
            ) as runtime,
            capture.client as stdio,
            http_frontend(home) as http,
        ):
            try:
                yield runtime, stdio, http
            finally:
                upstream.release.set()


async def _keyword_call(home: Path, client: Client | None, query: str) -> None:
    if client is None:
        stdout, stderr = io.StringIO(), io.StringIO()
        args = build_parser().parse_args(["search", "--keywords", query])
        code = await run_command(args, RuntimePaths.from_home(home), stdout=stdout, stderr=stderr)
        path = _successful_path((code, stdout.getvalue(), stderr.getvalue()))
        text = path.read_text(encoding="utf-8")
    else:
        text = _text(await client.call_tool("search", {"keywords": [query]}))
    assert json.loads(text)["url"] == f"https://article.test/{query}"


async def test_shared_pool_skips_the_member_held_by_cli(mcp_home: Path) -> None:
    upstream = _SearchBarrier(["cli"])
    credentials = [
        {"api_url": f"https://{name}.test", "api_key_env": name.upper(), "max_concurrency": 1}
        for name in ("first", "second")
    ]
    async with (
        _scheduled_gateway(
            mcp_home, upstream, credentials=credentials, credential_strategy="fill_first"
        ) as (_, stdio, http),
        asyncio.TaskGroup() as tasks,
    ):
        cli = tasks.create_task(_keyword_call(mcp_home, None, "cli"))
        assert await upstream.arrivals.get() == "cli"
        await _keyword_call(mcp_home, stdio, "stdio")
        await _keyword_call(mcp_home, http, "http")
        assert upstream.in_flight == 1
        assert upstream.sends == [
            ("cli", "first.test"),
            ("stdio", "second.test"),
            ("http", "second.test"),
        ]
        upstream.release.set()
        await cli
        await _keyword_call(mcp_home, http, "after-release")
        assert upstream.sends[3:] == [("after-release", "first.test")]


async def test_shared_limits_gate_cli_stdio_and_http(
    mcp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    period = 10
    clock = ManualClock()
    waiting: asyncio.Queue[float] = asyncio.Queue()
    rate_waiting = asyncio.Event()

    async def window_sleep(seconds: float) -> None:
        waiting.put_nowait(seconds)
        if seconds == period:
            rate_waiting.set()
        await clock.sleep(seconds)

    for name, factory in (
        ("make_rate_gate", make_rate_gate),
        ("CredentialPool", CredentialPool),
        ("HttpExecutor", HttpExecutor),
    ):
        monkeypatch.setattr(
            runtime_module, name, partial(factory, monotonic=clock.monotonic, sleep=window_sleep)
        )

    upstream = _SearchBarrier(["stdio"])
    credential = {
        "api_url": "https://member.test",
        "api_key_env": "TEST_KEY",
        "max_concurrency": 1,
        "rate_limits": [{"requests": 2, "period_seconds": period}],
    }
    async with (
        _scheduled_gateway(mcp_home, upstream, credentials=[credential]) as (runtime, stdio, http),
        asyncio.TaskGroup() as group,
    ):
        # Get the actual gates from a reservation and release it before the first search.
        reservation = (
            await runtime.bindings.fetch_view[InstanceKey("firecrawl", "fetch")]
            .fetch_provider()
            .try_reserve_fetch()
        )
        assert isinstance(reservation, CredentialReservation)
        capacity, rate = reservation.member.capacity, reservation.member.rate
        await reservation.release()
        assert capacity is not None and rate is not None

        stdio_call = group.create_task(_keyword_call(mcp_home, stdio, "stdio"))
        assert await upstream.arrivals.get() == "stdio"
        pending = {
            query: group.create_task(_keyword_call(mcp_home, client, query))
            for query, client in (("cli", None), ("http", http))
        }
        # Both other callers reached the pool while only capacity prevented a send.
        await waiting.get()
        await waiting.get()
        assert capacity.in_use == upstream.in_flight == 1
        assert rate.next_available_in_seconds() == 0
        assert upstream.sends == [("stdio", "member.test")]

        upstream.release.set()
        second = await upstream.arrivals.get()
        await pending.pop(second)
        await stdio_call
        await rate_waiting.wait()
        (third,) = pending
        assert capacity.in_use == upstream.in_flight == 0
        assert rate.next_available_in_seconds() == period
        await clock.advance_to(period - 1)
        assert rate.next_available_in_seconds() == 1
        assert upstream.sends == [("stdio", "member.test"), (second, "member.test")]
        assert not pending[third].done()

        await clock.advance_to(period)
        await pending[third]
        assert upstream.sends[2:] == [(third, "member.test")]
        assert capacity.in_use == 0 and capacity.max_observed_in_use == 1


class _QuotaBarrier:
    """Hold each same-key send separately, including the first terminal failure."""

    def __init__(self, clock: QuotaClock) -> None:
        self.clock = clock
        self.release = {name: asyncio.Event() for name in ("cli", "stdio", "http")}
        self.arrivals: asyncio.Queue[str] = asyncio.Queue()
        self.sends: list[tuple[str, float]] = []
        self.paper_hosts: list[str] = []

    async def respond(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.host in {"papers.test", "alternate.test"}:
            self.paper_hosts.append(request.url.host)
            assert body["model"] == "papers"
            system, user = body["messages"]
            assert "## Paper" in system["content"]
            assert user == {"role": "user", "content": "stdio"}
            query = "stdio"
        else:
            query = body["query"]
            target = "tavily.test" if query == "independent" else "firecrawl.test"
            assert request.url.host == target
        self.sends.append((query, self.clock.now))
        self.arrivals.put_nowait(query)
        if query == "independent":
            hit = {"url": "https://article.test/independent", "content": "Independent"}
            return httpx.Response(200, json={"results": [hit]})
        await asyncio.wait_for(self.release[query].wait(), timeout=10)
        if query == "cli":
            return httpx.Response(429, headers={"Retry-After": "20"}, json={})
        if query == "stdio":
            return _completion(
                request,
                "## Paper\nTitle: Study\nAuthors: A\nAbstract: Research\nDOI:\narXiv:\n"
                "Published:\nUpdated:\nURL: https://article.test/stdio\nPDF:\nVenue:\nTopics:\n"
                "Citations:\nOpen Access: unknown\nOA Status:\nLicense:",
            )
        return _metadata(url="https://article.test/http")


@asynccontextmanager
async def _quota_gateway(paths: RuntimePaths, upstream: _QuotaBarrier) -> AsyncIterator[Runtime]:
    def member(name: str) -> dict[str, object]:
        return {
            "api_url": f"https://{name}.test",
            "api_key_env": name.upper(),
            "max_concurrency": 1,
        }

    chat = {
        "type": "llm",
        "instances": [
            {
                "name": "academic",
                "protocol": "openai",
                "endpoint": "chat_completions",
                "interface": "academic",
                "enabled": True,
                "model": "papers",
            }
        ],
        "credential_strategy": "round_robin",
        "credentials": [member("papers"), member("alternate")],
    }
    async with _gateway(
        paths,
        httpx.MockTransport(upstream.respond),
        web=("firecrawl", "tavily"),
        web_options={"firecrawl": {"credentials": [member("firecrawl")]}},
        overrides={"providers": {"chat": chat}},
        environ={
            "FIRECRAWL": "shared",
            "PAPERS": "shared",
            "ALTERNATE": "shared",
            "TEST_KEY": "independent",
        },
    ) as runtime:
        try:
            yield runtime
        finally:
            for release in upstream.release.values():
                release.set()


async def test_cli_terminal_429_holds_stdio_and_http_until_the_shared_deadline(
    mcp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths.from_home(mcp_home)
    clock = QuotaClock(monkeypatch)
    await clock.advance_to(100)
    upstream = _QuotaBarrier(clock)
    web = {"firecrawl": [{"instance": "web"}]}
    academic = {"chat": [{"instance": "academic"}]}
    with captured_stdio(mcp_home) as capture:
        async with (
            asyncio.timeout(25),
            _quota_gateway(paths, upstream) as runtime,
            capture.client as stdio,
            http_frontend(mcp_home) as http,
            asyncio.TaskGroup() as tasks,
        ):
            reservation = (
                await runtime.bindings.fetch_view[InstanceKey("firecrawl", "fetch")]
                .fetch_provider()
                .try_reserve_fetch()
            )
            assert isinstance(reservation, CredentialReservation)
            capacity, rate = reservation.member.capacity, reservation.member.rate
            await reservation.release()
            assert capacity is not None and rate is not None

            args = ["search", "--keywords", "cli", "--providers", json.dumps(web)]
            terminal = tasks.create_task(_filtering_cli(paths, args))
            assert await upstream.arrivals.get() == "cli"
            waiting = tasks.create_task(
                stdio.call_tool("search", {"question": "stdio", "providers": academic})
            )
            await clock.wait_until_sleeping(130)
            independent = await _search_file_text(
                http, paths, keywords=["independent"], providers={"tavily": [{"instance": "web"}]}
            )
            assert json.loads(independent)["url"] == "https://article.test/independent"
            assert await upstream.arrivals.get() == "independent"
            assert capacity.in_use == 1 and not terminal.done()
            upstream.release["cli"].set()
            assert await terminal == (1, "", "All search providers failed\n")
            await clock.wait_until_sleeping(120)
            pending = {
                "stdio": waiting,
                "http": tasks.create_task(
                    http.call_tool("search", {"keywords": ["http"], "providers": web})
                ),
            }
            await clock.wait_until_sleeping(120)
            await clock.advance_to(119)
            assert rate.next_available_in_seconds() == 1 and capacity.in_use == 0
            assert upstream.sends == [("cli", 100), ("independent", 100)]
            assert not any(task.done() for task in pending.values())

            await clock.advance_to(120)
            first = await upstream.arrivals.get()
            await clock.wait_until_sleeping(130)
            assert capacity.in_use == 1 and upstream.arrivals.empty()
            upstream.release[first].set()
            second = await upstream.arrivals.get()
            assert {first, second} == set(pending)
            upstream.release[second].set()
            results = {name: _text(await task) for name, task in pending.items()}
            paper = json.loads(results["stdio"])
            assert paper["type"] == "paper" and paper["sources"] == ["llm:chat"]
            assert paper["url"] == "https://article.test/stdio"
            assert json.loads(results["http"]) == {
                "type": "web",
                "url": "https://article.test/http",
                "abstract": "Abstract",
            }
            files = [path.read_text() for path in paths.results_dir.glob("search-*.jsonl")]
            assert sorted(files) == sorted([independent, *results.values()])
            assert upstream.sends[2:] == [(first, 120), (second, 120)]
            assert capacity.max_observed_in_use == 1 and capacity.in_use == 0
            assert not clock.sleepers


async def test_restart_resets_shared_cooldown_cursor_and_url_store(
    mcp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths.from_home(mcp_home)
    clock = QuotaClock(monkeypatch)
    upstream = _QuotaBarrier(clock)
    upstream.release["cli"].set()
    upstream.release["stdio"].set()
    url = normalize_url("https://article.test/stdio")
    args = ["search", "--keywords", "cli", "--providers", '{"firecrawl":[{"instance":"web"}]}']
    async with asyncio.timeout(15), http_frontend(mcp_home) as http:
        for _ in range(2):
            async with _quota_gateway(paths, upstream) as runtime:
                assert runtime.store.get(url) is None
                reservation = (
                    await runtime.bindings.fetch_view[InstanceKey("firecrawl", "fetch")]
                    .fetch_provider()
                    .try_reserve_fetch()
                )
                assert isinstance(reservation, CredentialReservation)
                rate = reservation.member.rate
                await reservation.release()
                assert rate is not None and rate.next_available_in_seconds() == 0
                await _search_file_text(
                    http, paths, question="stdio", providers={"chat": [{"instance": "academic"}]}
                )
                assert runtime.store.get(url) is not None
                assert await _filtering_cli(paths, args) == (1, "", "All search providers failed\n")
                assert rate.next_available_in_seconds() == 20
                assert await _filtering_cli(paths, ["stop"]) == (0, "Daemon stopped.\n", "")
            assert not paths.socket_file.exists()
    assert upstream.sends == [("stdio", 0), ("cli", 0)] * 2
    assert upstream.paper_hosts == ["papers.test", "papers.test"]
    assert not clock.sleepers


_STATUS_CONFIG = """
[retry]
max_attempts = 1

[providers.tavily]
[[providers.tavily.instances]]
name = "search"
interface = "web"
endpoint = "search"
enabled = true
[[providers.tavily.instances]]
name = "extract"
interface = "fetch"
endpoint = "extract"
enabled = true
[[providers.tavily.credentials]]
api_key_env = "KEY_A"
api_url = "https://endpoint-marker.test"
max_concurrency = 1
rate_limits = [{ requests = 10, period_seconds = 60 }]

[providers.PaperAlias]
type = "llm"
[[providers.PaperAlias.instances]]
protocol = "openai"
endpoint = "chat_completions"
enabled = true
interface = "academic"
name = "papers"
model = "public-model"
extra_body = { user = "option-marker" }
[[providers.PaperAlias.credentials]]
api_key_env = "KEY_B"
api_url = "https://model.test"

[providers.internal_stage]
type = "llm"
[[providers.internal_stage.instances]]
name = "processing"
protocol = "openai"
endpoint = "chat_completions"
interface = "processing"
model = "stage-marker"
enabled = true
[[providers.internal_stage.credentials]]
api_key_env = "KEY_B"
api_url = "https://private.test"

[fetch_llm]
providers = [{ provider = "internal_stage", instance = "processing" }]
"""
_TAVILY_STATUS = {
    "type": "native",
    "instances": {
        "search": {"interface": "web", "endpoint": "search"},
        "extract": {"interface": "fetch", "endpoint": "extract"},
    },
}
_STATUS_PRIVATE = (
    "KEY_A",
    "credential-marker",
    "KEY_B",
    "internal-key-marker",
    "endpoint-marker",
    "model.test",
    "option-marker",
    "internal_stage",
    "stage-marker",
)


async def _status_runtime(
    paths: RuntimePaths, respond: Callable[[httpx.Request], httpx.Response]
) -> Runtime:
    config = resolve_config(
        load_toml(paths.config_file),
        builtin_definitions(),
        {"KEY_A": "credential-marker", "KEY_B": "internal-key-marker"},
    )
    return await Runtime.build(
        config,
        paths,
        http_client_factory=partial(httpx.AsyncClient, transport=httpx.MockTransport(respond)),
    )


class _StatusDaemon(ForegroundDaemon):
    """Trace bytes by accepted connection, including empty probes and repeated frames."""

    def __init__(
        self,
        paths: RuntimePaths,
        runtime: Runtime | None = None,
        *,
        environ: dict[str, str] | None = None,
    ) -> None:
        self.received: list[bytearray] = []
        self.ids = 0

        def next_id() -> str:
            self.ids += 1
            return f"{self.ids:08x}"

        super().__init__(
            paths,
            runtime_factory=(lambda: runtime) if runtime is not None else None,
            request_id_factory=next_id,
            environ=environ,
        )

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        data = bytearray()
        self.received.append(data)
        read = reader.read

        async def observe(size: int) -> bytes:
            chunk = await read(size)
            data.extend(chunk)
            return chunk

        with patch.object(reader, "read", observe):
            await super()._handle_connection(reader, writer)


def _assert_public_only(text: str) -> None:
    for marker in _STATUS_PRIVATE:
        assert marker not in text


async def _status_clients(
    home: Path,
    client: Client,
    daemon: _StatusDaemon | None,
    alias: str | None,
) -> None:
    providers = (
        {}
        if alias is None
        else {
            "tavily": _TAVILY_STATUS,
            alias: {
                "type": "llm",
                "instances": {
                    "papers": {
                        "interface": "academic",
                        "protocol": "openai",
                        "endpoint": "chat_completions",
                        "model": "public-model",
                    }
                },
            },
        }
    )
    # Account for each frontend separately so one extra probe cannot mask a cached reply.
    start = len(daemon.received) if daemon else 0
    control = b'{"type":"status"}\n'
    reply = _text(await client.call_tool("status", mcp_request_examples()["status"]))
    _assert_public_only(reply)
    observed = json.loads(reply)
    assert observed == {"running": daemon is not None, "providers": providers}
    assert list(observed["providers"]) == list(providers)
    if daemon:
        assert daemon.received[start:] == [control]
        output = (
            "[ok] daemon running\nEnabled public instances:\n"
            '  provider="tavily" type=native instance="search" interface=web endpoint="search"\n'
            '  provider="tavily" type=native instance="extract" interface=fetch '
            'endpoint="extract"\n'
            f'  provider="{alias}" type=llm instance="papers" interface=academic '
            'protocol="openai" endpoint="chat_completions" model="public-model"\n'
            "Read-only snapshot. Restart after configuration changes. "
            "This list does not indicate health or remaining quota.\n"
        )
    else:
        output = "[info] daemon not running\n"

    # The missing-socket diagnostic goes to stdout even though the command exits 1.
    for count, name in enumerate(("agent-search-gateway", "asg"), start=2):
        executable = Path(sys.executable).with_name(name)
        result = await asyncio.to_thread(_run, home, str(executable), "status")
        _assert_public_only(result.stdout + result.stderr)
        expected_code = 0 if daemon else 1
        assert (result.returncode, result.stdout, result.stderr) == (expected_code, output, "")
        if daemon:
            assert daemon.received[start:] == [control] * count


async def test_status_names_roundtrip_across_cli_stdio_and_http(mcp_home: Path) -> None:
    paths = RuntimePaths.from_home(mcp_home)
    paths.config_file.parent.mkdir(parents=True)
    initial = _STATUS_CONFIG.replace('interface = "academic"', 'interface = "web"')
    paths.config_file.write_text(initial)
    updated = initial.replace("PaperAlias", "NewAlias").replace('"papers"', '"New Name"')
    calls: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append((request.url.host, body["model"]))
        content = web_markdown("https://example.test/llm", "Selected result")
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    async def check(daemon: _StatusDaemon, alias: str, name: str) -> None:
        start = len(daemon.received)
        before = len(calls)
        code, output, stderr = await _filtering_cli(paths, ["status"])
        assert (code, stderr) == (0, "")
        _assert_public_only(output)
        rows = [line for line in output.splitlines() if line.startswith("  provider=")]
        assert rows == [
            '  provider="tavily" type=native instance="search" interface=web endpoint="search"',
            '  provider="tavily" type=native instance="extract" interface=fetch endpoint="extract"',
            f'  provider="{alias}" type=llm instance="{name}" interface=web '
            'protocol="openai" endpoint="chat_completions" model="public-model"',
        ]
        match = re.match(r"  provider=(.+) type=llm instance=(.+) interface=", rows[-1])
        assert match
        provider, instance = map(json.loads, match.groups())
        selectors = [{provider: [{"instance": instance}]}]
        for client in (stdio, http):
            status = _text(await client.call_tool("status"))
            _assert_public_only(status)
            inventory = json.loads(status)
            assert inventory["running"] is True
            providers = inventory["providers"]
            assert list(providers) == ["tavily", alias]
            assert providers["tavily"] == _TAVILY_STATUS
            assert list(providers["tavily"]["instances"]) == ["search", "extract"]
            provider = next(key for key, row in providers.items() if row["type"] == "llm")
            instances = providers[provider]["instances"]
            assert instances == {
                name: {
                    "interface": "web",
                    "protocol": "openai",
                    "endpoint": "chat_completions",
                    "model": "public-model",
                }
            }
            selectors.append({provider: [{"instance": next(iter(instances))}]})
        assert daemon.received[start:] == [b'{"type":"status"}\n'] * 3
        assert len(calls) == before

        argv = ["search", "--question", "q", "--providers", json.dumps(selectors[0])]
        result = _successful_path(await _filtering_cli(paths, argv)).read_text()
        assert json.loads(result)["abstract"] == "Selected result"
        for client, selector in zip((stdio, http), selectors[1:], strict=True):
            assert (
                await _search_file_text(client, paths, question="q", providers=selector) == result
            )
        assert calls[before:] == [("model.test", "public-model")] * 3
        assert len(daemon.received) == start + 6

    with captured_stdio(mcp_home) as capture:
        async with asyncio.timeout(25), capture.client as stdio, http_frontend(mcp_home) as http:
            for alias, name in (("PaperAlias", "papers"), ("NewAlias", "New Name")):
                runtime = await _status_runtime(paths, respond)
                daemon = _StatusDaemon(paths, runtime)
                async with _running_daemon(daemon):
                    await check(daemon, alias, name)
                    if alias == "PaperAlias":
                        paths.config_file.write_text(updated)
                        await check(daemon, alias, name)


async def test_doctor_follows_disk_while_status_follows_the_running_inventory(
    mcp_home: Path, frontend: Frontend, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths.from_home(mcp_home)
    paths.config_file.parent.mkdir(parents=True)
    env = _disk_environment(mcp_home, monkeypatch)
    changed = _DISK_CONFIG.replace("enabled=true", "enabled=false")
    invalid = changed.replace('endpoint="fetch"', 'endpoint="scrape"')
    paths.config_file.write_text(_DISK_CONFIG)

    async def check(daemon: _StatusDaemon, *, web: bool) -> None:
        providers = {
            "zenrows": {
                "type": "native",
                "instances": {"page": {"interface": "fetch", "endpoint": "fetch"}},
            },
            "context_dev": {
                "type": "native",
                "instances": {"web_search": {"interface": "web", "endpoint": "search"}},
            },
            "antigravity": {
                "type": "agent",
                "instances": {
                    "papers": {"interface": "academic", "model": "chosen"},
                    "article": {"interface": "fetch"},
                },
            },
        }
        rows = [
            '  provider="zenrows" type=native instance="page" interface=fetch endpoint="fetch"',
            '  provider="context_dev" type=native instance="web_search" interface=web '
            'endpoint="search"',
            '  provider="antigravity" type=agent instance="papers" interface=academic '
            'model="chosen"',
            '  provider="antigravity" type=agent instance="article" interface=fetch',
        ]
        if not web:
            del providers["context_dev"]
            del rows[1]
        start = len(daemon.received)
        control = b'{"type":"status"}\n'
        with patch.object(Path, "open", autospec=True, side_effect=Path.open) as opened:
            code, output, error = await _filtering_cli(paths, ["status"])
            assert (code, error) == (0, "")
            assert output.splitlines()[2:-1] == rows
            assert daemon.received[start:] == [control]
            result = json.loads(_text(await client.call_tool("status")))
        assert all(call.args[0] != paths.config_file for call in opened.call_args_list)
        assert result == {"running": True, "providers": providers}
        assert list(result["providers"]) == list(providers)
        assert daemon.received[start:] == [control, control]
        assert daemon.ids == 0

    async with asyncio.timeout(25), frontend("auto") as client:
        with (
            patch.object(Runtime, "build", wraps=Runtime.build) as build,
            patch.object(Runtime, "aclose", autospec=True, side_effect=Runtime.aclose) as close,
            patch.object(ForegroundDaemon, "_dispatch_business", side_effect=AssertionError) as run,
            patch.object(HttpExecutor, "_request_response", side_effect=AssertionError) as send,
            patch("subprocess.Popen", side_effect=AssertionError) as launch,
        ):
            first = _StatusDaemon(paths, environ=env)
            async with _running_daemon(first):
                await check(first, web=True)
                for source, expected in (
                    (invalid, 'must change from "scrape" to "fetch"'),
                    (changed, "name=web_search, enabled=false"),
                ):
                    paths.config_file.write_text(source)
                    stdout, stderr = io.StringIO(), io.StringIO()
                    before = len(first.received)
                    code = await run_command(
                        build_parser().parse_args(["doctor", "--verbose"]),
                        paths,
                        environ=env,
                        stdout=stdout,
                        stderr=stderr,
                    )
                    assert code == int(source == invalid)
                    assert expected in stdout.getvalue() and not stderr.getvalue()
                    assert len(first.received) == before
                    await check(first, web=True)
                    assert paths.config_file.read_text() == source
                assert build.await_count == 1 and close.await_count == 0
            assert not paths.socket_file.exists() and first._runtime is None
            assert close.await_count == 1
            second = _StatusDaemon(paths, environ=env)
            async with _running_daemon(second):
                await check(second, web=False)
            assert not paths.socket_file.exists() and second._runtime is None
            assert build.await_count == close.await_count == 2
            run.assert_not_called()
            send.assert_not_called()
            launch.assert_not_called()


async def test_status_follows_daemon_restart_in_one_session(
    mcp_home: Path,
    frontend: Frontend,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    paths = RuntimePaths.from_home(mcp_home)
    paths.config_file.parent.mkdir(parents=True)
    paths.config_file.write_text(_STATUS_CONFIG)
    monkeypatch.delenv("KEY_A", raising=False)
    clock = QuotaClock(monkeypatch)
    sends: list[float] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sends.append(clock.now)
        assert request.url.host == "endpoint-marker.test"
        if len(sends) == 1:
            return httpx.Response(429, headers={"Retry-After": "20"}, json={})
        hit = {"url": "https://article.test/page", "content": "Abstract"}
        return httpx.Response(200, json={"results": [hit]})

    async def check(daemon: _StatusDaemon, runtime: Runtime, alias: str) -> None:
        def state() -> tuple[object, ...]:
            return (
                daemon.ids,
                daemon.shutting_down,
                daemon._active_workflows.copy(),
                runtime.store._records.copy(),
                {path: path.read_bytes() for path in paths.results_dir.iterdir()},
                sends.copy(),
                clock.sleepers.copy(),
                permits.call_count,
            )

        before = state()
        log_start = len(caplog.records)
        with (
            patch.object(daemon, "_dispatch_business", wraps=daemon._dispatch_business) as business,
            caplog.at_level(logging.DEBUG, logger="agent_search_gateway"),
        ):
            await _status_clients(mcp_home, client, daemon, alias)
            await asyncio.sleep(0.05)
            business.assert_not_called()
        for record in caplog.records[log_start:]:
            _assert_public_only(str(vars(record)))
        assert state() == before

    a = await _status_runtime(paths, respond)
    first = _StatusDaemon(paths, a)
    config_b = _STATUS_CONFIG.replace("PaperAlias", "NewAlias")
    async with asyncio.timeout(35), _running_daemon(first), frontend("auto") as client:
        session = client.session
        with (
            patch.object(session, "list_tools", wraps=session.list_tools) as listing,
            patch.object(session, "_message_handler") as notifications,
            patch.object(RateGate, "permit", autospec=True, side_effect=RateGate.permit) as permits,
        ):
            tools = (await client.list_tools()).tools
            assert {tool.name for tool in tools} == {"search", "fetch", "status"}
            _assert_public_only(str(tools))
            assert "PaperAlias" not in str(tools)
            assert not first.received and not sends
            await check(first, a, "PaperAlias")
            for text in (config_b, "invalid ["):
                paths.config_file.write_text(text)
                await check(first, a, "PaperAlias")

            invalid = {"keywords": ["terms"], "providers": {"PaperAlias": [{}]}}
            error = _text(await client.call_tool("search", invalid), error=True)
            assert error.startswith("no_search_providers:") and not sends
            await check(first, a, "PaperAlias")
            request = _quota_request("tavily")
            failed = await send_request(paths.socket_file, request)
            assert isinstance(failed, ErrorResponse)
            assert failed.error is ErrorCode.ALL_PROVIDERS_FAILED
            assert sends == [0] and permits.call_count == 1
            async with asyncio.TaskGroup() as tasks:
                busy = tasks.create_task(send_request(paths.socket_file, request))
                try:
                    await clock.wait_until_sleeping(20)
                    assert len(first._active_workflows) == 1
                    await check(first, a, "PaperAlias")
                    assert not busy.done()
                finally:
                    await clock.advance_to(20)
            assert isinstance(busy.result(), SuccessResponse)
            assert sends == [0, 20] and permits.call_count == 2
            assert first.ids == 3 and a.store.get(normalize_url("https://article.test/page"))
            await check(first, a, "PaperAlias")
            # Three business requests, and six rounds of three explicit status calls.
            assert len(first.received) == 3 + 6 * 3

            await first.stop_for_test()
            assert not paths.socket_file.exists()
            await _status_clients(mcp_home, client, None, None)
            assert not paths.socket_file.exists()
            paths.config_file.write_text(config_b)
            b = await _status_runtime(paths, respond)
            second = _StatusDaemon(paths, b)
            async with _running_daemon(second):
                assert not second.received
                await check(second, b, "NewAlias")
                listing.assert_called_once()
                assert (await client.list_tools()).tools == tools
                assert len(second.received) == 3
            assert client.session is session
            assert listing.call_count == 2
            notifications.assert_not_called()
            assert sends == [0, 20] and permits.call_count == 2
    assert not clock.sleepers and not paths.socket_file.exists()


async def test_status_and_stop_with_missing_socket_never_build_a_runtime(
    mcp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths.from_home(mcp_home)

    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("No replacement Runtime should be created")

    monkeypatch.setattr(Runtime, "build", unexpected)
    assert await _filtering_cli(paths, ["status"]) == (1, "[info] daemon not running\n", "")
    assert await _filtering_cli(paths, ["stop"]) == (0, "Daemon is not running.\n", "")
    assert not paths.socket_file.exists()


def _quota_request(provider: str) -> SearchRequest:
    return SearchRequest(
        keywords=(provider,),
        question=provider,
        providers={provider: (SearchEntry(instance="search" if provider == "tavily" else "web"),)},
    )


async def test_cancelled_quota_waiter_leaves_the_retry_owner_running(
    mcp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths.from_home(mcp_home)
    clock = QuotaClock(monkeypatch)
    traffic = QuotaTraffic(clock)
    env = {"KEY_A": "shared", "KEY_B": "shared", "KEY_C": "independent"}
    async with asyncio.timeout(8), traffic.runtime(mcp_home, env) as runtime:
        daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
        async with _running_daemon(daemon), asyncio.TaskGroup() as tasks:
            owner = tasks.create_task(send_request(paths.socket_file, _quota_request("deepseek")))
            await clock.wait_until_sleeping(1)
            active = daemon._active_workflows.copy()
            waiting = tasks.create_task(daemon._dispatch(_quota_request("deepseek_llm")))
            await clock.wait_until_sleeping(30)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
            assert daemon._active_workflows == active and not owner.done()
            assert list(clock.sleepers.values()) == [1]
            await clock.advance_to(1)
            response = await owner
            assert isinstance(response, SuccessResponse)
            assert Path(response.text).read_bytes() == b""
    assert traffic.times == {"A": [0, 1], "B": [], "C": []}
    assert not clock.sleepers and not paths.socket_file.exists()


async def test_sigterm_joins_retry_and_same_key_waiter_before_shutdown(
    mcp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths.from_home(mcp_home)
    clock = QuotaClock(monkeypatch)
    traffic = QuotaTraffic(clock)
    env = {"KEY_A": "shared", "KEY_B": "shared", "KEY_C": "independent"}
    draining = asyncio.Event()
    expire = asyncio.Event()

    async def grace_period(active: tuple[asyncio.Task[object], ...], timeout: float) -> None:
        assert len(active) == 2
        draining.set()
        await expire.wait()
        raise TimeoutError

    async def search(provider: str) -> None:
        with pytest.raises(ProtocolFailure, match="ended before newline"):
            await send_request(paths.socket_file, _quota_request(provider))

    # Drive the CLI's own handler without installing or sending a process signal.
    loop = asyncio.get_running_loop()
    handlers: dict[int, Callable[[], None]] = {}
    monkeypatch.setattr(loop, "add_signal_handler", handlers.__setitem__)
    monkeypatch.setattr(loop, "remove_signal_handler", handlers.pop)
    async with (
        asyncio.timeout(8),
        traffic.runtime(mcp_home, env) as runtime,
        asyncio.TaskGroup() as tasks,
    ):
        daemon = ForegroundDaemon(
            paths, runtime_factory=lambda: runtime, shutdown_waiter=grace_period
        )
        start = tasks.create_task(
            run_command(
                build_parser().parse_args(["start"]),
                paths,
                daemon_factory=lambda *_args, **_kwargs: daemon,
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
        )
        try:
            await daemon.ready.wait()
            tasks.create_task(search("deepseek"))
            await clock.wait_until_sleeping(1)
            tasks.create_task(search("deepseek_llm"))
            await clock.wait_until_sleeping(30)
            handlers[signal.SIGTERM]()
            await draining.wait()
            assert daemon.shutting_down and not start.done()
            rejected = await send_request(paths.socket_file, SearchRequest(keywords=("new",)))
            assert rejected == ErrorResponse(
                ErrorCode.DAEMON_SHUTTING_DOWN, "Daemon is shutting down"
            )
        finally:
            expire.set()
        assert await start == 128 + signal.SIGTERM
        assert not daemon._active_workflows and not daemon._request_ids._active
        assert not clock.sleepers
        assert not paths.socket_file.exists() and not handlers
    assert traffic.times == {"A": [0], "B": [], "C": []}
    assert not list(paths.results_dir.glob("search-*.jsonl"))


async def test_shutdown_preserves_a_replacement_socket(mcp_home: Path) -> None:
    paths = RuntimePaths.from_home(mcp_home)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as replacement:
        async with asyncio.timeout(5), _web_daemon(paths):
            paths.socket_file.rename(mcp_home / "original.sock")
            replacement.bind(str(paths.socket_file))
            identity = paths.socket_file.stat()
        assert paths.socket_file.stat().st_ino == identity.st_ino


async def test_omitted_limits_admit_all_three_entrypoints_before_release(mcp_home: Path) -> None:
    queries = [f"{source}-{i}" for source in ("cli", "stdio", "http") for i in range(4)]
    upstream = _SearchBarrier(queries)
    async with (
        _scheduled_gateway(mcp_home, upstream) as (_, stdio, http),
        asyncio.TaskGroup() as tasks,
    ):
        for source, client in (("cli", None), ("stdio", stdio), ("http", http)):
            for i in range(4):
                tasks.create_task(_keyword_call(mcp_home, client, f"{source}-{i}"))
        arrivals = [await upstream.arrivals.get() for _ in queries]
        assert sorted(arrivals) == sorted(queries)
        assert upstream.in_flight == len(queries)
        upstream.release.set()
    assert upstream.in_flight == 0
    assert sorted(upstream.sends) == sorted((query, "firecrawl.test") for query in queries)


async def test_daemon_restart_preserves_clients_and_fetches_again(
    mcp_home: Path,
) -> None:
    paths = RuntimePaths.from_home(mcp_home)
    fetch = {"url": "https://example.test/article"}
    prepared = ["fetch", "judge", "content_clean", "safety"]
    with captured_stdio(mcp_home) as capture:
        async with asyncio.timeout(25), capture.client as stdio, http_frontend(mcp_home) as http:
            online = {"running": True, "providers": {"tavily": _TAVILY_STATUS}}
            async with _web_daemon(paths) as first:
                for client in (stdio, http):
                    assert json.loads(_text(await client.call_tool("status"))) == online
                assert first == []
                text = await _search_file_text(stdio, paths, keywords=["article"])
                assert json.loads(text)["url"] == fetch["url"]
                assert _text(await http.call_tool("fetch", fetch)) == _ARTICLE
                assert first == ["search", *prepared]
            assert not paths.socket_file.exists()

            for client in (stdio, http):
                offline = await client.call_tool("status", {})
                assert json.loads(_text(offline)) == {"running": False, "providers": {}}
                missing = _text(await client.call_tool("fetch", fetch), error=True)
                assert "agent-search-gateway start" in missing and str(mcp_home) not in missing
            assert not paths.socket_file.exists()

            async with _web_daemon(paths) as second:
                for client in (stdio, http):
                    assert json.loads(_text(await client.call_tool("status"))) == online
                assert second == []
                for client in (stdio, http):
                    assert _text(await client.call_tool("fetch", fetch)) == _ARTICLE
                    assert second == prepared
                text = await _search_file_text(http, paths, keywords=["article"])
                assert json.loads(text) == {
                    "type": "web",
                    "url": fetch["url"],
                    "abstract": "Keyword abstract",
                }
                assert _text(await stdio.call_tool("fetch", fetch)) == _ARTICLE
                assert second == [*prepared, "search"]


@pytest.mark.parametrize("close_first", ["stdio", "http"])
async def test_independent_lifecycle_keeps_other_frontend_and_cli_live(
    mcp_home: Path, close_first: str
) -> None:
    paths = RuntimePaths.from_home(mcp_home)
    runtime = build_acceptance_runtime(paths)
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
    async with asyncio.timeout(25), _running_daemon(daemon) as running:
        with captured_stdio(mcp_home) as capture:
            http = http_frontend(mcp_home)
            survivor, closing = (
                (http, capture.client) if close_first == "stdio" else (capture.client, http)
            )
            async with survivor as live:
                async with closing as client:
                    text = await _search_file_text(
                        client,
                        paths,
                        keywords=[close_first],
                        providers={"keyword": [{"instance": "search"}]},
                    )
                    url = json.loads(text)["url"]
                if close_first == "stdio":
                    assert capture.process is not None and capture.process.get_returncode() == 0
                assert _text(await live.call_tool("fetch", {"url": url})) == "Full article content"
                assert await _filtering_cli(paths, ["fetch", url]) == (
                    0,
                    "Full article content\n",
                    "",
                )
        output = _successful_path(
            await _filtering_cli(
                paths,
                [
                    "search",
                    "--keywords",
                    "after both closed",
                    "--providers",
                    '{"keyword":[{"instance":"search"}]}',
                ],
            )
        )
        assert json.loads(output.read_bytes())["url"] == url
        assert not running.done() and not daemon.shutting_down and runtime.close_calls == 0
    assert runtime.close_calls == 1


async def test_cancel_after_upstream_send_closes_socket_without_replay(
    mcp_home: Path, frontend: Frontend, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths.from_home(mcp_home)
    upstream = _SearchBarrier(["abandoned"])
    received: list[Request] = []
    readers: dict[asyncio.Task[object], asyncio.StreamReader] = {}
    dispatch = ForegroundDaemon._dispatch
    handle_connection = ForegroundDaemon._handle_connection

    async def observe_connection(
        daemon: ForegroundDaemon, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        connection = asyncio.current_task()
        assert connection is not None
        readers[connection] = reader
        await handle_connection(daemon, reader, writer)

    async def observe(daemon: ForegroundDaemon, request: Request) -> Response:
        # Each request now runs in a child task of the socket handler.
        received.append(request)
        return await dispatch(daemon, request)

    monkeypatch.setattr(ForegroundDaemon, "_dispatch", observe)
    monkeypatch.setattr(ForegroundDaemon, "_handle_connection", observe_connection)
    async with (
        asyncio.timeout(25),
        _gateway(paths, httpx.MockTransport(upstream.respond), web=("firecrawl",)),
    ):
        try:
            async with frontend("legacy") as client, asyncio.TaskGroup() as tasks:
                abandoned = tasks.create_task(
                    client.call_tool("search", {"keywords": ["abandoned"]})
                )
                assert await upstream.arrivals.get() == "abandoned"
                abandoned.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await abandoned
                (connection,) = readers
                assert received == [SearchRequest(keywords=("abandoned",))]
                # Observe peer EOF before frontend teardown or releasing the held dispatch.
                assert await asyncio.wait_for(readers[connection].read(1), timeout=5) == b""
                assert not connection.done()
                assert upstream.in_flight == 1 and not upstream.release.is_set()
        finally:
            upstream.release.set()

        await asyncio.wait_for(asyncio.shield(connection), timeout=5)
        (original,) = paths.results_dir.glob("search-*.jsonl")
        written = original.read_bytes()
        assert json.loads(written)["url"] == "https://article.test/abandoned"

        await _keyword_call(mcp_home, None, "independent")
        assert original.read_bytes() == written
        assert len(list(paths.results_dir.glob("search-*.jsonl"))) == 2
        assert received == [
            SearchRequest(keywords=("abandoned",)),
            SearchRequest(keywords=("independent",)),
        ]
        assert upstream.sends == [
            ("abandoned", "firecrawl.test"),
            ("independent", "firecrawl.test"),
        ]


async def test_http_concurrent_sessions_survive_call_error_and_session_close(
    mcp_home: Path,
) -> None:
    paths = RuntimePaths.from_home(mcp_home)
    upstream = _SearchBarrier(["held"])
    app = create_http_app(create_server(GatewayAdapter(paths)), "127.0.0.1")
    async with (
        asyncio.timeout(25),
        _gateway(paths, httpx.MockTransport(upstream.respond), web=("firecrawl",)),
        running_http(app) as url,
        http_session(url, "legacy") as first,
        http_session(url, "legacy") as second,
        asyncio.TaskGroup() as tasks,
    ):
        held = tasks.create_task(_keyword_call(mcp_home, first, "held"))
        try:
            assert await upstream.arrivals.get() == "held"
            async with http_session(url, "legacy") as closing:
                result = await closing.call_tool("fetch", {"url": "https:///missing-host"})
                assert ErrorCode.INVALID_URL.value in _text(result, error=True)
            await _keyword_call(mcp_home, second, "after-close")
            assert not held.done() and upstream.in_flight == 1
        finally:
            upstream.release.set()
        await held
        await _keyword_call(mcp_home, first, "after-release")
        assert upstream.sends == [
            ("held", "firecrawl.test"),
            ("after-close", "firecrawl.test"),
            ("after-release", "firecrawl.test"),
        ]


@pytest.mark.parametrize("transport", ["stdio", "streamable-http"])
async def test_four_families_mcp_to_cli_fetch(mcp_home: Path, transport: str) -> None:
    import sys

    from mcp.client.stdio import StdioServerParameters, stdio_client

    # The pipe-capture helper observes every subprocess, including the Agent child.
    # Use the SDK directly here so both children can run at the same time.
    @asynccontextmanager
    async def connect() -> AsyncIterator[Client]:
        if transport == "stdio":
            params = StdioServerParameters(
                command=sys.executable,
                args=["-I", "-B", "-m", "agent_search_gateway.mcp"],
                cwd=mcp_home,
                env={"HOME": str(mcp_home)},
            )
            async with Client(stdio_client(params), cache=None) as client:
                yield client
        else:
            async with http_frontend(mcp_home) as client:
                yield client

    async with unified_gateway(mcp_home) as scenario, connect() as client:

        async def search() -> str:
            return _text(await client.call_tool("search", scenario.request))

        result = await scenario.collect(search(), LATE_LAST)
        scenario.check_result(result, UNION, mcp=True)
        await scenario.check_fetch(lambda: cli(mcp_home, "asg", "fetch", PAPER))


async def test_overlapping_cli_and_mcp_preserve_native_entries_across_retries(
    mcp_home: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    entered = asyncio.Event()
    release = asyncio.Event()
    attempts: list[tuple[str, str | None, dict[str, object]]] = []
    stages: list[dict[str, object]] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.host == "main.test":
            stages.append(body)
            return _completion(request)
        attempts.append((request.url.host, current_request_id(), body))
        if body["filters"]["region"] != "private-cli":
            return httpx.Response(200, json=[])
        if request.url.host == "east.test":
            entered.set()
            await release.wait()
            return httpx.Response(503, json={"error": body})
        return httpx.Response(
            200,
            json=[
                {"url": "https://example.org/rejected?q=private-query"},
                {"url": PAPER, "snippet": "Study", "raw_content": "Raw", "content": "Body"},
            ],
        )

    first = {"mode": "index", "filters": {"region": "private-cli"}}
    sibling = {"filters": {"region": "private-sibling"}}
    providers = {
        "ochre": [
            {"instance": "search", "extra_body": first},
            {"instance": "search", "extra_body": sibling},
        ]
    }
    concurrent = {"filters": {"region": "private-mcp"}}
    request = {
        "question": "concurrent",
        "providers": {"ochre": [{"instance": "search", "extra_body": concurrent}]},
    }
    with gateway_events() as trace:
        async with (
            asyncio.timeout(20),
            extension_gateway(mcp_home, respond),
            http_frontend(mcp_home) as client,
        ):
            async with asyncio.TaskGroup() as tasks:
                search = tasks.create_task(
                    cli(
                        mcp_home,
                        "asg",
                        "search",
                        "--keywords",
                        "a",
                        "b",
                        "--question",
                        "sibling",
                        "--providers",
                        json.dumps(providers),
                    )
                )
                try:
                    await entered.wait()
                    assert _text(await client.call_tool("search", request)) == ""
                    assert not search.done()
                finally:
                    release.set()

            path = Path(search.result())
            assert json.loads(path.read_bytes()) == {
                "type": "web",
                "url": PAPER,
                "abstract": "Study",
            }
            assert _text(await client.call_tool("fetch", {"url": PAPER})) == "Body"
            assert [body["model"] for body in stages] == ["judge", "safety"]
            assert "private-" not in repr(stages) and all("filters" not in body for body in stages)
            plain = {"question": "later", "providers": {"ochre": [{"instance": "search"}]}}
            assert _text(await client.call_tool("search", plain)) == ""

    cli_id = path.stem.removeprefix("search-")
    mcp_id, later_id = (rid for _, rid, _ in attempts if rid != cli_id)
    assert None not in (mcp_id, later_id) and mcp_id != later_id
    assert [item for item in attempts if item[1] == cli_id] == [
        ("east.test", cli_id, {"query": "a b", **first}),
        ("west.test", cli_id, {"query": "sibling", "mode": "flexible", **sibling}),
        ("east.test", cli_id, {"query": "a b", **first}),
        ("west.test", cli_id, {"query": "a b", **first}),
    ]
    assert [body for _, rid, body in attempts if rid != cli_id] == [
        {"query": "concurrent", "mode": "flexible", **concurrent},
        {"query": "later", "mode": "flexible", "filters": {"region": "all"}},
    ]

    assert "private-" not in repr(trace)
    assert Counter(
        (rid, fields["interface"], fields["provider"], fields["ordinal"], fields["outcome"])
        for rid, name, fields in trace
        if name == "search_call_finished"
    ) == Counter(
        [
            (cli_id, "web", "ochre", 0, "success"),
            (cli_id, "web", "ochre", 1, "empty"),
            (mcp_id, "web", "ochre", 0, "empty"),
            (later_id, "web", "ochre", 0, "empty"),
        ]
    )
    events = [(name, fields) for _, name, fields in trace if fields.get("provider") == "ochre"]
    counts = Counter(name for name, _ in events)
    assert counts["provider_started"] == counts["search_call_finished"] == 4
    assert counts["http_attempt_started"] == counts["rate_gate_acquired"] == 6
    assert counts["http_retrying"] == counts["credential_fallback"] == 1
    assert all(
        fields["elapsed_ms"] >= 0
        for name, fields in events
        if name in {"provider_completed", "http_attempt_completed", "http_retrying"}
    )
    [summary] = [f for name, f in events if name == "provider_candidates_summary" and f["received"]]
    assert summary["accepted"] == summary["rejected"] == 1
    assert summary["rejection_counts"] == {"empty_abstract": 1}


async def test_configured_extension_keeps_only_its_own_search_previews_private(
    mcp_home: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_search_gateway.observability import KeyValueFormatter, SecretRedactor

    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    monkeypatch.setattr(caplog.handler, "formatter", KeyValueFormatter(SecretRedactor([])))

    async def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[])

    with gateway_events() as trace:
        async with extension_gateway(mcp_home, respond), http_frontend(mcp_home) as client:
            for alias in ("ochre", "first"):
                request = {
                    "question": "visible-follow-up",
                    "providers": {alias: [{"instance": "search"}]},
                }
                assert _text(await client.call_tool("search", request)) == ""

    private, public = [fields for _, name, fields in trace if name == "upstream_body_preview"]
    assert private["request_body_preview"] is None
    assert private["response_body_preview"] is None
    assert "visible-follow-up" in str(public["request_body_preview"])
    assert public["response_body_preview"] is not None


async def test_private_reflection_stays_out_of_socket_and_mcp_errors(mcp_home: Path) -> None:
    paths = RuntimePaths.from_home(mcp_home)
    attempts: list[dict[str, object]] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        attempts.append(body)
        if body["query"] == "recover":
            return httpx.Response(200, json=[{"url": PAPER, "snippet": body["private-feature"]}])
        return httpx.Response(400, json={"message": request.content.decode()})

    options: dict[str, object] = {"private-feature": "private-value"}
    providers = {"ochre": [{"instance": "search", "extra_body": options}]}
    async with extension_gateway(mcp_home, respond), http_frontend(mcp_home) as client:
        response = await send_request(
            paths.socket_file,
            SearchRequest(
                question="private-input",
                providers={"ochre": (SearchEntry(extra_body=options, instance="search"),)},
            ),
        )
        assert response == ErrorResponse(
            ErrorCode.ALL_PROVIDERS_FAILED, "All search providers failed"
        )
        args = {"question": "private-input", "providers": providers}
        rejected = await client.call_tool("search", args)
        assert _text(rejected, error=True) == (
            "all_providers_failed: All relevant providers failed. Consult the daemon logs."
        )
        assert not list(paths.results_dir.glob("*"))
        assert len(attempts) == 4
        assert all(item["private-feature"] == "private-value" for item in attempts)
        recovered = await client.call_tool("search", {**args, "question": "recover"})
        assert json.loads(_text(recovered)) == {
            "type": "web",
            "url": PAPER,
            "abstract": "private-value",
        }
