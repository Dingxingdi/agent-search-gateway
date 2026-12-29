"""CLI and MCP business outcomes across the Agent and Fetch selection boundaries."""

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
import pytest

from agent_search_gateway.errors import UNAVAILABLE_MESSAGE
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.url_store import URLStatus
from agent_search_gateway.url_normalization import normalize_url
from tests.acceptance.test_gateway_workflows import _filtering_cli
from tests.acceptance.test_search_cost_arxiv_proxy_cli import (
    _completion,
    _gateway,
    web_fetch_instances,
)
from tests.support.agent_cli import write_fake_cli
from tests.support.unified_search import cli

_URL = "https://example.test/article"
_AGENT = {"antigravity": [{"instance": "web"}]}


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    with TemporaryDirectory(dir="/tmp", prefix="asg-") as directory:
        monkeypatch.setenv("HOME", directory)
        yield Path(directory)


def _agents(home: Path, *, search: str | None, fetch: str | None) -> dict[str, object]:
    """Member A returns the selected terminal response. B records any retry and fails."""
    credentials = []
    for member in ("A", "B"):
        command = write_fake_cli(
            home,
            f"""
            member = Path(sys.argv[0]).name
            model = sys.argv[-1]
            with Path({str(home / "launches")!r}).open("a") as log:
                print(member, model, file=log)
            answer = {search!r} if model == "search" else {fetch!r}
            if member == "B" or answer is None:
                sys.exit(3)
            print(json.dumps({{"status": "SUCCESS", "response": answer}}))
            """,
            name=member,
        )
        credentials.append({"command": str(command), "timeout_seconds": 5})
    return {
        "providers": {
            "chat": {
                "type": "llm",
                "credentials": [{"api_url": "https://llm.test", "api_key_env": "TEST_KEY"}],
            },
            "antigravity": {
                "credentials": credentials,
                "credential_strategy": "fill_first",
                "instances": [
                    {"name": "web", "interface": "web", "model": "search"},
                    {"name": "reader", "interface": "fetch", "model": "fetch"},
                ],
            },
        }
    }


@pytest.mark.parametrize("execution_failure", [False, True], ids=["rejection", "execution-failure"])
@pytest.mark.parametrize("frontend", ["cli", "mcp"])
async def test_agent_business_rejection_never_reopens_the_pool(
    home: Path, frontend: str, execution_failure: bool
) -> None:
    pytest.importorskip("mcp")
    from tests.mcp._support import http_frontend
    from tests.mcp.test_stdio import _text

    paths = RuntimePaths.from_home(home)
    launches = home / "launches"
    events: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.host == "jina.test":
            assert body == {"url": _URL}
            events.append("reader")
            return httpx.Response(200, text="Fallback article")
        prompt = body["messages"][-1]["content"]
        events.append(prompt)
        return _completion(request, '{"ok":false}' if "Rejected article" in prompt else None)

    config = _agents(
        home,
        search=None if execution_failure else "Invalid Markdown",
        fetch=None if execution_failure else "## Content\nRejected article",
    )
    async with (
        asyncio.timeout(20),
        _gateway(
            paths,
            httpx.MockTransport(respond),
            web=("jina",),
            web_options={"jina": {"credentials": [{"api_url": "https://jina.test"}]}},
            overrides=config,
            fetch_order=["antigravity", "jina"],
        ) as runtime,
        http_frontend(home) as client,
    ):
        before = set(paths.results_dir.glob("*"))
        if frontend == "cli":
            argv = ["search", "--question", "graph", "--providers", json.dumps(_AGENT)]
            error = await cli(home, "asg", *argv, error=True)
            assert error == "All search providers failed\n"
        else:
            args = {"question": "graph", "providers": _AGENT}
            result = await client.call_tool("search", args)
            assert _text(result, error=True).startswith("all_providers_failed:")
        searches = ["A search", "B search"] if execution_failure else ["A search"]
        assert launches.read_text().splitlines() == searches
        assert set(paths.results_dir.glob("*")) == before
        assert not events

        if frontend == "cli":
            assert await cli(home, "asg", "fetch", _URL) == "Fallback article"
        else:
            assert _text(await client.call_tool("fetch", {"url": _URL})) == "Fallback article"
        fetches = ["A fetch", "B fetch"] if execution_failure else ["A fetch"]
        assert launches.read_text().splitlines() == searches + fetches
        rejected = [] if execution_failure else ["Candidate content:\nRejected article"]
        assert events == [
            *rejected,
            "reader",
            "Candidate content:\nFallback article",
            "Final content:\nFallback article",
        ]
        ready = runtime.store.get(normalize_url(_URL))
        assert ready is not None and ready.status is URLStatus.READY
        assert ready.content == "Fallback article"
        if frontend == "cli":
            assert _text(await client.call_tool("fetch", {"url": _URL})) == ready.content
        else:
            assert await cli(home, "asg", "fetch", _URL) == ready.content
        assert runtime.store.get(ready.url) is ready
        assert launches.read_text().splitlines() == searches + fetches
        assert len(events) == len(rejected) + 3


async def test_context_selector_and_mixed_search_publish_only_valid_batches(home: Path) -> None:
    pytest.importorskip("mcp")
    from tests.mcp._support import http_frontend
    from tests.mcp.test_shared_daemon import _search_file_text
    from tests.mcp.test_stdio import _text

    paths = RuntimePaths.from_home(home)
    launches = home / "launches"
    calls: list[tuple[str, object]] = []
    context = {
        "credentials": [{"api_url": "https://context.test", "api_key_env": "TEST_KEY"}],
        "instances": [{"name": "web_search", "interface": "web", "endpoint": "search"}],
    }

    def respond(request: httpx.Request) -> httpx.Response:
        query = json.loads(request.content)
        calls.append((str(request.url), query))
        hit = {"url": _URL, "title": "Graph", "description": "Graph theory"}
        rows = [] if query["query"] == "empty" else [hit]
        return httpx.Response(200, json={"results": rows})

    selected = {"context_dev": [{"instance": "web_search"}]}
    async with (
        asyncio.timeout(25),
        _gateway(
            paths,
            httpx.MockTransport(respond),
            web=("context_dev",),
            web_options={"context_dev": context},
            overrides=_agents(home, search="", fetch=None),
        ),
        http_frontend(home) as client,
    ):
        for query, selectors in (
            ("graph", selected),
            ("empty", selected),
            ("graph", selected | _AGENT),
        ):
            args: dict[str, object] = {"keywords": [query], "providers": selectors}
            argv = ["search", "--keywords", query, "--providers", json.dumps(selectors)]
            if "antigravity" in selectors:
                args["question"] = "graph"
                argv.extend(["--question", "graph"])
            before = set(paths.results_dir.glob("*"))
            path = Path(await cli(home, "asg", *argv))
            assert set(paths.results_dir.glob("*")) - before == {path}
            text = await _search_file_text(client, paths, **args)
            assert text == path.read_text()
            if query == "empty":
                assert text == ""
            else:
                assert json.loads(text) == {"type": "web", "url": _URL, "abstract": "Graph theory"}
            assert calls == [("https://context.test/v1/search", {"query": query})] * 2
            calls.clear()
            if "antigravity" not in selectors:
                assert not launches.exists()

        exhausted = ["A search", "B search"] * 2
        assert launches.read_text().splitlines() == exhausted
        before = set(paths.results_dir.glob("*"))
        result = await client.call_tool("search", {"question": "graph", "providers": _AGENT})
        assert _text(result, error=True).startswith("all_providers_failed:")
        assert launches.read_text().splitlines() == exhausted + ["A search", "B search"]
        assert set(paths.results_dir.glob("*")) == before and not calls


async def test_agent_options_fail_before_selection_or_cached_fetch(home: Path) -> None:
    pytest.importorskip("mcp")
    from tests.mcp._support import http_frontend
    from tests.mcp.test_stdio import _text

    paths = RuntimePaths.from_home(home)
    calls: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return _completion(request)

    async with (
        asyncio.timeout(20),
        _gateway(
            paths,
            httpx.MockTransport(respond),
            overrides=_agents(home, search=None, fetch="## Content\nReady article"),
        ) as runtime,
        http_frontend(home) as client,
    ):
        argv = ["search", "--keywords", "graph", "--providers", json.dumps(_AGENT)]
        assert await _filtering_cli(paths, argv) == (
            1,
            "",
            "No enabled search provider can use the supplied inputs and selection.\n",
        )
        result = await client.call_tool("search", {"keywords": ["graph"], "providers": _AGENT})
        assert _text(result, error=True).startswith("no_search_providers:")

        for bad_entry in (
            {"instance": "reader"},
            {"instance": "web", "extra_body": {"command": "other"}},
            {"instance": "web", "extra_body": {"credentials": [{"command": "other"}]}},
        ):
            selectors = {"antigravity": [{"instance": "web"}, bad_entry]}
            argv = ["search", "--question", "graph", "--providers", json.dumps(selectors)]
            code, out, err = await _filtering_cli(paths, argv)
            assert code == 1 and not out and "asg status" in err
            result = await client.call_tool("search", {"question": "graph", "providers": selectors})
            assert _text(result, error=True).startswith("bad_request:")
        assert not (home / "launches").exists() and not calls
        assert not list(paths.results_dir.glob("*"))

        assert await cli(home, "asg", "fetch", _URL) == "Ready article"
        ready = runtime.store.get(normalize_url(_URL))
        assert ready is not None and ready.status is URLStatus.READY
        options = {"antigravity": {"extra_body": {"command": "other", "credentials": []}}}
        with (
            patch.object(runtime.fetch_orchestrator._request_singleflight, "do") as join,
            patch.object(runtime.store, "get_or_create") as lookup,
        ):
            argv = ["fetch", _URL, "--options", json.dumps(options)]
            code, out, err = await _filtering_cli(paths, argv)
            assert code == 1 and not out and "Invalid provider options" in err
            result = await client.call_tool("fetch", {"url": _URL, "options": options})
            assert _text(result, error=True).startswith("bad_request:")
            join.assert_not_called()
            lookup.assert_not_called()
        assert runtime.store.get(ready.url) is ready
        assert (home / "launches").read_text().splitlines() == ["A fetch"]
        assert [json.loads(r.content)["model"] for r in calls] == ["judge", "safety"]


@pytest.mark.parametrize("rejected", [False, True], ids=["transient", "unavailable"])
async def test_only_content_rejection_marks_the_url_unavailable(home: Path, rejected: bool) -> None:
    pytest.importorskip("mcp")
    from tests.mcp._support import http_frontend
    from tests.mcp.test_stdio import _text

    paths = RuntimePaths.from_home(home)
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host == "jina.test":
            calls.append("reader")
            if calls.count("reader") == 1:
                return httpx.Response(503)
            return httpx.Response(200, text="Recovered article")
        calls.append(json.loads(request.content)["model"])
        return _completion(request, '{"ok":false}' if rejected else None)

    config = _agents(home, search=None, fetch="## Content\nRejected article" if rejected else None)
    async with (
        asyncio.timeout(20),
        _gateway(
            paths,
            httpx.MockTransport(respond),
            web=("jina",),
            web_options={"jina": {"credentials": [{"api_url": "https://jina.test"}]}},
            overrides=config,
            fetch_order=["antigravity", "jina"],
        ) as runtime,
        http_frontend(home) as client,
    ):
        result = await client.call_tool("fetch", {"url": _URL})
        record = runtime.store.get(normalize_url(_URL))
        assert record is not None and record.raw_content == record.content == ""
        launches = home / "launches"
        if rejected:
            assert _text(result) == UNAVAILABLE_MESSAGE
            assert record.status is URLStatus.UNAVAILABLE
            assert await cli(home, "asg", "fetch", _URL) == UNAVAILABLE_MESSAGE
            assert runtime.store.get(record.url) is record
            assert launches.read_text().splitlines() == ["A fetch"]
            assert calls == ["judge", "reader"]
        else:
            assert _text(result, error=True).startswith("all_providers_failed:")
            assert record.status is URLStatus.NEED_FETCH
            assert launches.read_text().splitlines() == ["A fetch", "B fetch"]
            assert calls == ["reader"]
            assert await cli(home, "asg", "fetch", _URL) == "Recovered article"
            ready = runtime.store.get(record.url)
            assert ready is not None and ready.status is URLStatus.READY
            assert ready.content == "Recovered article"
            assert launches.read_text().splitlines() == ["A fetch", "B fetch"] * 2
            assert calls == ["reader", "reader", "judge", "safety"]


async def test_search_only_body_resumes_at_safety_and_keeps_focus_request_local(home: Path) -> None:
    pytest.importorskip("mcp")
    from tests.mcp._support import http_frontend
    from tests.mcp.test_shared_daemon import _search_file_text
    from tests.mcp.test_stdio import _text

    paths = RuntimePaths.from_home(home)
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host == "tavily.test":
            calls.append(request.url.path)
            hit = {"url": _URL, "content": "Abstract", "raw_content": "Natural article"}
            return httpx.Response(200, json={"results": [hit]})
        body = json.loads(request.content)
        stage = body["model"]
        if stage == "focus_summary":
            prompt = body["messages"][-1]["content"]
            assert prompt == "Focus: topic\n\nPage content:\nClean article"
        calls.append(stage)
        if stage == "safety" and calls.count(stage) == 1:
            return httpx.Response(503)
        return _completion(request)

    search_only = web_fetch_instances("search", "extract", fetch=False)
    async with (
        asyncio.timeout(20),
        _gateway(
            paths,
            httpx.MockTransport(respond),
            web=("tavily",),
            web_options={"tavily": {"instances": search_only}},
        ) as runtime,
        http_frontend(home) as client,
    ):
        miss = _URL + "/missing"
        result = await client.call_tool("fetch", {"url": miss})
        assert _text(result, error=True).startswith("no_url_fetch_providers:")
        assert await cli(home, "asg", "fetch", miss, error=True) == (
            "No fetch provider supports this URL\n"
        )
        missing = runtime.store.get(normalize_url(miss))
        assert missing is not None and missing.status is URLStatus.NEED_FETCH
        assert not calls

        row = await _search_file_text(client, paths, keywords=["graph"])
        assert json.loads(row) == {"type": "web", "url": _URL, "abstract": "Abstract"}
        key = normalize_url(_URL)
        candidate = runtime.store.get(key)
        assert candidate is not None and candidate.status is URLStatus.NEED_JUDGE
        assert calls == ["/search"]

        result = await client.call_tool("fetch", {"url": _URL, "focus": "topic"})
        assert _text(result, error=True).startswith("llm_stage_failed:")
        pending = runtime.store.get(key)
        assert pending is not None and pending.status is URLStatus.NEED_SAFETY
        assert (pending.raw_content, pending.content) == ("Natural article", "Clean article")
        assert calls == ["/search", "judge", "content_clean", "safety"]

        assert await cli(home, "asg", "fetch", _URL, "topic") == "Focused summary"
        ready = runtime.store.get(key)
        assert ready is not None and ready.status is URLStatus.READY
        assert _text(await client.call_tool("fetch", {"url": _URL})) == "Clean article"
        assert runtime.store.get(key) is ready
        assert calls == ["/search", "judge", "content_clean", "safety", "safety", "focus_summary"]
