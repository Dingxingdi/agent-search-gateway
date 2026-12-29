"""CLI and MCP business outcomes across the Agent and Fetch selection boundaries."""

import asyncio
import json
import logging
import os
from collections.abc import Iterator
from functools import partial
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
import pytest

from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.doctor import run_doctor
from agent_search_gateway.errors import UNAVAILABLE_MESSAGE, ConfigFailure
from agent_search_gateway.observability import DiagnosticText, configure_debug_logging
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.url_store import URLStatus
from agent_search_gateway.url_normalization import normalize_url
from tests.acceptance.test_gateway_workflows import _filtering_cli, _running_daemon
from tests.acceptance.test_search_cost_arxiv_proxy_cli import (
    _completion,
    _gateway,
    web_fetch_instances,
)
from tests.support.agent_cli import process_is_alive, write_fake_cli
from tests.support.agent_search import web_markdown
from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML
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
            (published,) = set(paths.results_dir.glob("*")) - before
            assert path == published.resolve()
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


def _check_channel(channel: str, content: str) -> None:
    # Report only the channel and the category, even when pytest rewrites assertions.
    for label, marker in {
        "key": "synthetic-key",
        "contact": "synthetic-contact",
        "proxy": "synthetic-proxy",
        "query": "synthetic-query",
        "executable": "synthetic-command",
        "argument": "72.987s",
        "member A": "synthetic-first",
        "member B": "synthetic-second",
        "environment": "MEMBER_ONLY_",
        "echo": "synthetic-echo",
        "unknown": "synthetic-unknown",
        "control": "\nforged-line",
        "options": "synthetic-option",
        "model": "synthetic-model",
        "prompt": "synthetic-prompt",
    }.items():
        if marker in content:
            pytest.fail(f"Leaked {label} in {channel}", pytrace=False)


def _mixed_configuration(home: Path) -> str:
    for member in ("A", "B"):
        write_fake_cli(
            home,
            f"""
            member = {member!r}
            names = [k for k in os.environ if k.startswith("MEMBER_ONLY_")]
            own = "MEMBER_ONLY_" + member
            with Path({str(home / "launches")!r}).open("a") as log:
                print(json.dumps([member, names == [own], os.getpid(), os.getcwd()]), file=log)
            value = os.environ[own]
            if member == "A":
                sys.stderr.write("synthetic-echo " + repr(sys.argv))
                message = "invalid " + " ".join(sys.argv[5:7]) + " " + value
                print(json.dumps({{"status": "ERROR", "error": {{"message": message}}}}))
            else:
                print(json.dumps({{"status": "SUCCESS", "response": {web_markdown()!r},
                    "details": value + " synthetic-key synthetic-contact@example.test",
                    "url": "https://user:synthetic-proxy@doi.test/?q=synthetic-query"}}))
            """,
            name=f"synthetic-command-{member}",
        )
    return (
        PROCESSOR_TOML
        + PUBLIC_POOL_TOML
        + """
    [retry]
    max_attempts = 1
    [[providers.local.instances]]
    name = "online"
    interface = "web"
    protocol = "openai"
    endpoint = "chat_completions"
    model = "public"
    extra_body = {user = "synthetic-option"}
    [[providers.unpaywall.credentials]]
    contact_email_env = "CONTACT"
    api_url = "https://doi.test/?q=synthetic-query"
    [[providers.unpaywall.instances]]
    name = "doi"
    interface = "resolve"
    endpoint = "doi"
    [providers.antigravity]
    credential_strategy = "fill_first"
    [[providers.antigravity.credentials]]
    command = "synthetic-command-A"
    timeout_seconds = 72.987
    pass_env = ["MEMBER_ONLY_A"]
    [[providers.antigravity.credentials]]
    command = "synthetic-command-B"
    timeout_seconds = 5
    pass_env = ["MEMBER_ONLY_B"]
    [[providers.antigravity.instances]]
    name = "web"
    interface = "web"
    [[providers.antigravity.instances]]
    name = "hidden\\nforged-line"
    interface = "web"
    enabled = false
    """
    )


async def _check_mixed_frontends(home: Path, paths: RuntimePaths) -> None:
    from mcp import types
    from mcp.shared.exceptions import MCPError

    from tests.mcp._support import http_frontend
    from tests.mcp.test_stdio import _text

    async with http_frontend(home) as client:
        code, out, err = await _filtering_cli(paths, ["status"])
        _check_channel("CLI status", out + err)
        assert code == 0 and not err
        assert 'provider="antigravity" type=agent instance="web" interface=web\n' in out
        assert not any(s in out for s in ("credential", "command", "pass_env", "timeout_seconds"))
        status = await client.call_tool("status")
        _check_channel("MCP status", repr(status))
        public = json.loads(_text(status))["providers"]
        assert public["antigravity"] == {
            "type": "agent",
            "instances": {"web": {"interface": "web"}},
        }
        assert not (home / "launches").exists()
        code, out, err = await _filtering_cli(paths, ["search", "--question", "graph"])
        _check_channel("CLI search", out + err)
        assert code == 0 and not err
        row = Path(out.strip()).read_text()
        _check_channel("CLI result", row)
        result = await client.call_tool("search", {"question": "graph"})
        _check_channel("MCP search", repr(result))
        assert _text(result) == row
        assert json.loads(row)["abstract"] == "Agent result"

        entry = {"instance": "web", "extra_body": {"model": "synthetic-model"}}
        bad = {"antigravity": [entry]}
        args = {"question": "synthetic-prompt", "providers": bad}
        argv = ["search", "--question", "synthetic-prompt", "--providers", json.dumps(bad)]
        code, out, err = await _filtering_cli(paths, argv)
        _check_channel("CLI rejection", out + err)
        assert code == 1 and not out
        with pytest.raises(MCPError) as rejected:
            await client.call_tool("search", args)
        _check_channel("MCP rejection", repr(rejected.value))
        if rejected.value.__cause__ is not None or rejected.value.__context__ is not None:
            pytest.fail("MCP error retained an exception chain", pytrace=False)
        assert rejected.value.code == types.INVALID_PARAMS


async def test_mixed_debug_start_never_exposes_member_settings(
    home: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    pytest.importorskip("mcp")
    paths = RuntimePaths.from_home(home)
    paths.config_file.parent.mkdir(parents=True)
    source = _mixed_configuration(home)
    env = {
        "HOME": str(home),
        "PATH": str(home),
        "POST_KEY": "synthetic-key",
        "CONTACT": "synthetic-contact@example.test",
        "HTTPS_PROXY": "http://user:synthetic-proxy@proxy.test",
        "MEMBER_ONLY_A": "synthetic-first",
        "MEMBER_ONLY_B": "synthetic-second",
    }
    clients: list[httpx.AsyncClient] = []
    requests: list[bool] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content)["user"] == "synthetic-option")
        return httpx.Response(400, json={"error": {"message": request.content.decode()}})

    def factory(**kwargs: object) -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False)
        clients.append(client)
        return client

    logger = logging.getLogger("agent_search_gateway")
    stream = StringIO()
    session = configure_debug_logging(paths.debug_log_file, stderr=stream)
    logger.addHandler(caplog.handler)
    try:
        with patch.dict(os.environ, env, clear=True):
            paths.config_file.write_text(source + "\nsynthetic-unknown = true\n")
            with pytest.raises(ConfigFailure) as failure:
                async with asyncio.timeout(5):
                    await ForegroundDaemon(paths, environ=env).start()
            error = failure.value
            _check_channel("startup", str(error))
            if error.__cause__ is not None or error.__context__ is not None:
                pytest.fail("Startup failure retained an exception chain", pytrace=False)
            assert "providers.antigravity.instances[1]" in error.message
            paths.config_file.write_text(source)
            report = await run_doctor(paths, environ=env)
            _check_channel("report", repr(report))
            assert report.exit_code == 0
            for argv in (["doctor"], ["doctor", "--verbose"]):
                code, out, err = await _filtering_cli(paths, argv)
                _check_channel("doctor", out + err)
                assert code == 0 and not err
            assert r"name=hidden\nforged-line, enabled=false" in out
            assert "providers.antigravity.credentials[1]" in out
            assert "environment variable CONTACT is set" in out
            daemon = ForegroundDaemon(paths, environ=env, debug=True, logging_session=session)
            build = partial(Runtime.build, http_client_factory=factory)
            with patch.object(Runtime, "build", build):
                async with _running_daemon(daemon):
                    await _check_mixed_frontends(home, paths)
    finally:
        logger.removeHandler(caplog.handler)
        session.close()

    for key in ("MEMBER_ONLY_A", "MEMBER_ONLY_B"):
        if session._redactor.redact(env[key]) != env[key]:
            pytest.fail("Member environment retained in the daemon redactor", pytrace=False)
    _check_channel("debug log", paths.debug_log_file.read_text())
    _check_channel("debug stream", stream.getvalue())
    stdout, stderr = capsys.readouterr()
    _check_channel("stdout", stdout)
    _check_channel("stderr", stderr)
    events = [
        (vars(record)["gateway_event"], vars(record)["gateway_fields"])
        for record in caplog.records
        if hasattr(record, "gateway_event")
    ]
    for event, fields in events:
        _check_channel(event, repr(fields))
        for field in fields.values():
            if isinstance(field, DiagnosticText):
                _check_channel(event, field.text)
    diagnostics = [fields for event, fields in events if event == "agent_process_diagnostic"]
    assert [(row["credential_index"], row["reason"]) for row in diagnostics] == [
        (0, "terminal_status_failure"),
        (1, "success"),
    ] * 2
    assert all(row["stage"] == "agent_process" and row["elapsed_ms"] >= 0 for row in diagnostics)
    assert all(row["provider"] == "antigravity" and row["instance"] == "web" for row in diagnostics)
    chosen = [
        fields["credential_index"]
        for event, fields in events
        if event == "credential_selected" and fields["provider"] == "antigravity"
    ]
    assert chosen == [0, 1] * 2
    assert [f["credential_index"] for e, f in events if e == "credential_fallback"] == [0, 0]
    previews = [fields for event, fields in events if event == "upstream_body_preview"]
    private = [fields for fields in previews if fields["provider"] == "local"]
    assert len(private) == 2
    assert all(p["request_body_preview"] is p["response_body_preview"] is None for p in private)
    replies = [p["response_body_preview"] for p in previews if p["provider"] == "antigravity"]
    assert [reply is None for reply in replies] == [True, False] * 2
    assert all("Agent result" in reply and "<redacted>" in reply for reply in replies[1::2])
    sessions = [event for event, _ in events if event.startswith("session_")]
    assert sessions == ["session_started", "session_stopped"]
    launches = [json.loads(line) for line in (home / "launches").read_text().splitlines()]
    assert [member for member, *_ in launches] == ["A", "B"] * 2
    for _, isolated, pid, cwd in launches:
        assert isolated and not process_is_alive(pid) and not Path(cwd).exists()
    assert requests == [True, True]
    assert clients and all(client.is_closed for client in clients)
    assert not paths.socket_file.exists()
