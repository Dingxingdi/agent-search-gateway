"""Exercise an installed wheel, sdist or checkout with its tool Python and exposed scripts."""

import argparse
import asyncio
import importlib.util
import json
import os
import platform
import re
import subprocess
import sys
import sysconfig
import tomllib
from contextlib import aclosing
from functools import partial
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

_CLI = "agent-search-gateway"
_FETCH_URL = "https://example.com/article"
_FETCH_TEXT = "Clean article for the wheel smoke test."
_FETCH_FOCUS = "publication date"
_FETCH_SUMMARY = "The article was published in December."
_SELECTION = {"langsearch": [{"instance": "preferred"}]}
_CONFIG = """
[providers.langsearch]
credentials = [{ api_url = "https://api.langsearch.com", api_key_env = "WHEEL_TEST" }]
[[providers.langsearch.instances]]
name = "preferred"
interface = "web"
endpoint = "web_search"
enabled = true

[[providers.langsearch.instances]]
name = "other"
interface = "web"
endpoint = "web_search"
enabled = true
extra_body = { count = 2 }


[providers.tavily]
credentials = [{ api_url = "https://tavily.invalid", api_key_env = "WHEEL_TEST" }]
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

[providers.chat]
type = "llm"
credentials = [{ api_url = "https://llm.invalid", api_key_env = "WHEEL_TEST" }]
[[providers.chat.instances]]
name = "judge"
interface = "processing"
protocol = "openai"
endpoint = "chat_completions"
model = "judge"
enabled = true
[[providers.chat.instances]]
name = "clean"
interface = "processing"
protocol = "openai"
endpoint = "chat_completions"
model = "content_clean"
enabled = true
[[providers.chat.instances]]
name = "safe"
interface = "processing"
protocol = "openai"
endpoint = "chat_completions"
model = "safety"
enabled = true
[[providers.chat.instances]]
name = "focus"
interface = "processing"
protocol = "openai"
endpoint = "chat_completions"
model = "focus_summary"
enabled = true

[fetch_llm]
judge.providers = [{ provider = "chat", instance = "judge" }]
content_clean.providers = [{ provider = "chat", instance = "clean" }]
safety.providers = [{ provider = "chat", instance = "safe" }]
focus_summary.providers = [{ provider = "chat", instance = "focus" }]

[retry]
max_attempts = 1
"""
_CLI_PROBE = """
import sys
import sysconfig
from pathlib import Path
from agent_search_gateway import cli

assert Path(cli.__file__).resolve().is_relative_to(Path(sysconfig.get_path("purelib")).resolve())
if sys.argv[1:]:
    try:
        status = cli.main(sys.argv[1:])
    except SystemExit as exc:
        status = exc.code
    assert status == 0
for name in ("agent_search_gateway.mcp", "mcp", "pydantic", "uvicorn"):
    assert name not in sys.modules, f"CLI loaded {name}"
"""


def _run(home: Path, *argv: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        env={"HOME": str(home), "PATH": os.defpath},
        cwd=home,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20,
    )


def _check_cli_parity(cli: Path, alias: Path, home: Path) -> None:
    for flags, status, expected in [
        (["--help"], 0, "search,fetch"),
        (["--version"], 0, f"{_CLI} {version(_CLI)}"),
        (["start", "--help"], 0, "--debug"),
        (["stop", "--help"], 0, "already stopped"),
        (["doctor", "--help"], 0, "open-webSearch"),
        (["status", "--help"], 0, "remaining quota"),
        (["status"], 1, "[info] daemon not running"),
        (["search", "--help"], 0, "--providers"),
        (["fetch", "--help"], 0, "--options"),
        (["search", "--keywords"], 2, "Invalid arguments"),
        (["search", "--keywords", "wheel smoke"], 1, f"{_CLI} start"),
    ]:
        canonical = _run(home, str(cli), *flags)
        short = _run(home, str(alias), *flags)
        assert (short.returncode, short.stdout, short.stderr) == (
            canonical.returncode,
            canonical.stdout,
            canonical.stderr,
        ), flags
        assert canonical.returncode == status, canonical.stderr
        if flags == ["status"]:
            assert canonical.stdout == expected + "\n" and not canonical.stderr
            continue
        output, empty = (
            (canonical.stdout, canonical.stderr)
            if status == 0
            else (canonical.stderr, canonical.stdout)
        )
        assert _CLI in output and expected in output and not empty, flags
        if flags == ["search", "--help"]:
            help_text = " ".join(output.split())
            assert "instance" in help_text and "extra charges" in help_text
        if status == 1:
            assert "Traceback" not in output and "/" not in output and "wheel smoke" not in output


async def _check_fetch(
    cli: Path, alias: Path, home: Path, socket_path: Path, events: list[str]
) -> None:
    for executable in (alias, cli):
        for focus, expected in [((), _FETCH_TEXT), ((_FETCH_FOCUS,), _FETCH_SUMMARY)]:
            result = await asyncio.to_thread(
                _run, home, str(executable), "fetch", _FETCH_URL, *focus
            )
            assert (result.returncode, result.stdout, result.stderr) == (0, expected + "\n", "")

    async with asyncio.timeout(5):
        reader, writer = await asyncio.open_unix_connection(socket_path)
        try:
            writer.write(b'{"type":"fetch","url":"https://example.com/article","focus":null}\n')
            await writer.drain()
            frame = await reader.readline()
            assert frame.endswith(b"\n") and json.loads(frame) == {"ok": True, "text": _FETCH_TEXT}
        finally:
            writer.close()
            await writer.wait_closed()
    assert events == [
        "extract",
        "judge",
        "content_clean",
        "safety",
        "focus_summary",
        "focus_summary",
    ]


async def _check_daemon_commands(
    cli: Path, alias: Path, home: Path, mcp: Path | None = None
) -> None:
    import httpx

    from agent_search_gateway.config import resolve_config
    from agent_search_gateway.daemon.server import ForegroundDaemon
    from agent_search_gateway.providers.native.registry import builtin_definitions
    from agent_search_gateway.runtime import Runtime
    from agent_search_gateway.storage.paths import RuntimePaths

    query = "wheel smoke"
    article = {"url": "https://example.test/article", "name": "Article", "snippet": "Abstract"}
    events: list[str] = []
    replies = {
        "judge": '{"ok":true}',
        "content_clean": _FETCH_TEXT,
        "safety": '{"ok":true}',
        "focus_summary": _FETCH_SUMMARY,
    }

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        payload = json.loads(request.content)
        if str(request.url) == "https://api.langsearch.com/v1/web-search":
            events.append("search")
            assert payload == {"query": query}
            return httpx.Response(
                200, json={"code": 200, "data": {"webPages": {"value": [article]}}}
            )
        if request.url.host == "tavily.invalid":
            events.append("extract")
            assert request.url.path == "/extract" and payload["urls"] == [_FETCH_URL]
            hit = {
                "url": _FETCH_URL,
                "raw_content": "Raw article body supplied by the wheel smoke test.",
            }
            return httpx.Response(200, json={"results": [hit]})
        assert request.url.host == "llm.invalid"
        stage = payload["model"]
        events.append(stage)
        if stage == "focus_summary":
            assert _FETCH_FOCUS in payload["messages"][-1]["content"]
        return httpx.Response(200, json={"choices": [{"message": {"content": replies[stage]}}]})

    # Additional instances and providers make either kind of dropped selector observable.
    config = resolve_config(
        tomllib.loads(_CONFIG), builtin_definitions(), {"WHEEL_TEST": "fixture"}
    )
    paths = RuntimePaths.from_home(home)
    factory = partial(httpx.AsyncClient, transport=httpx.MockTransport(respond))
    runtime = await Runtime.build(config, paths, http_client_factory=factory)
    async with aclosing(runtime), asyncio.TaskGroup() as tasks:
        daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime, environ={})
        serving = tasks.create_task(daemon.start())
        await asyncio.wait_for(daemon.ready.wait(), timeout=5)
        try:
            for executable in (cli, alias):
                result = await asyncio.to_thread(_run, home, str(executable), "status")
                assert (result.returncode, result.stderr) == (0, "")
                assert result.stdout == (
                    "[ok] daemon running\nEnabled public instances:\n"
                    '  provider="langsearch" type=native instance="preferred" interface=web '
                    'endpoint="web_search"\n'
                    '  provider="langsearch" type=native instance="other" interface=web '
                    'endpoint="web_search"\n'
                    '  provider="tavily" type=native instance="search" interface=web '
                    'endpoint="search"\n'
                    '  provider="tavily" type=native instance="extract" interface=fetch '
                    'endpoint="extract"\n'
                    "Read-only snapshot. Restart after configuration changes. "
                    "This list does not indicate health or remaining quota.\n"
                )
                assert not events
            for executable in (cli, alias):
                events.clear()
                result = await asyncio.to_thread(
                    _run,
                    home,
                    str(executable),
                    "search",
                    "--keywords",
                    query,
                    "--providers",
                    json.dumps(_SELECTION),
                )
                assert result.returncode == 0 and not result.stderr, result.stderr
                assert events == ["search"]
                (filename,) = result.stdout.splitlines()
                path = Path(filename)
                assert path.is_absolute() and path.resolve().parent == paths.results_dir.resolve()
                assert re.fullmatch(r"search-[0-9a-f]{8}\.jsonl", path.name)
                rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
                assert rows == [
                    {"type": "web", "url": article["url"], "abstract": article["snippet"]}
                ]
            events.clear()
            await _check_fetch(cli, alias, home, paths.socket_file, events)
            if mcp is not None:
                events.clear()
                await _check_mcp(mcp, home, serving=True)
                assert events == ["search"]
        finally:
            async with asyncio.timeout(5):
                await daemon.stop_for_test()
                await serving


async def _check_mcp(executable: Path, home: Path, *, serving: bool = False) -> None:
    from mcp import types
    from mcp.client import Client
    from mcp.client.stdio import StdioServerParameters

    assert Path(types.__file__).resolve().is_relative_to(Path(sysconfig.get_path("purelib")))
    params = StdioServerParameters(command=str(executable), cwd=home, env={"HOME": str(home)})
    async with asyncio.timeout(25), Client(params, cache=None) as client:
        assert client.protocol_version
        tools = (await client.list_tools()).tools
        assert sorted(tool.name for tool in tools) == ["fetch", "search", "status"]
        search = next(tool for tool in tools if tool.name == "search")
        assert "cost extra" in (search.description or "")
        schema = search.input_schema
        items = schema["properties"]["providers"]["additionalProperties"]["items"]
        entry = schema["$defs"][items["$ref"].split("/")[-1]]
        assert set(entry["properties"]) == {"instance", "extra_body"}
        assert entry["properties"]["instance"]["type"] == "string"
        status = await client.call_tool("status", {})
        assert not status.is_error and status.structured_content is None
        (block,) = status.content
        assert isinstance(block, types.TextContent)
        observed = json.loads(block.text)
        expected = (
            {
                "langsearch": {
                    "type": "native",
                    "instances": {
                        "preferred": {"interface": "web", "endpoint": "web_search"},
                        "other": {"interface": "web", "endpoint": "web_search"},
                    },
                },
                "tavily": {
                    "type": "native",
                    "instances": {
                        "search": {"interface": "web", "endpoint": "search"},
                        "extract": {"interface": "fetch", "endpoint": "extract"},
                    },
                },
            }
            if serving
            else {}
        )
        assert observed == {"running": serving, "providers": expected}
        assert list(observed["providers"]) == list(expected)
        if serving:
            result = await client.call_tool(
                "search",
                {"keywords": ["wheel smoke"], "providers": _SELECTION},
            )
            assert not result.is_error and result.structured_content is None
            (message,) = result.content
            assert isinstance(message, types.TextContent)
            assert message.text.endswith("\n")
            assert json.loads(message.text) == {
                "type": "web",
                "url": "https://example.test/article",
                "abstract": "Abstract",
            }
            return
        result = await client.call_tool("search", {"keywords": ["wheel smoke"]})
        assert result.is_error and result.structured_content is None
        (message,) = result.content
        assert isinstance(message, types.TextContent)
        assert "agent-search-gateway start" in message.text
        assert "Traceback" not in message.text and "/" not in message.text


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("base", "mcp"), required=True)
    parser.add_argument("--bin-dir", type=Path, required=True)
    args = parser.parse_args()
    cli = (args.bin_dir / _CLI).absolute()
    mcp = cli.with_name(f"{_CLI}-mcp")
    scripts = Path(sysconfig.get_path("scripts"))
    alias = cli.with_name("asg")
    for executable in (cli, mcp, alias):
        assert executable.is_file(), f"missing installed command: {executable.name}"
        assert executable.samefile(scripts / executable.name), f"wrong installation: {executable}"

    with TemporaryDirectory(dir="/tmp", prefix="asg-") as directory:
        home = Path(directory)
        from agent_search_gateway.storage.paths import RuntimePaths

        offline_home = home / "offline"
        config = RuntimePaths.from_home(offline_home).config_file
        config.parent.mkdir(parents=True)
        config.write_text("invalid [", encoding="utf-8")
        _check_cli_parity(cli, alias, offline_home)
        asyncio.run(_check_daemon_commands(cli, alias, home, mcp if args.mode == "mcp" else None))

        for flags in ([], ["--version"]):
            probe = _run(home, sys.executable, "-I", "-c", _CLI_PROBE, *flags)
            assert probe.returncode == 0, probe.stderr

        if args.mode == "base":
            assert importlib.util.find_spec("mcp") is None, "base install includes the MCP SDK"
            help_result = _run(home, str(mcp), "--help")
            help_result.check_returncode()
            assert "--transport" in help_result.stdout and not help_result.stderr
            missing = _run(home, str(mcp))
            assert missing.returncode != 0 and missing.stdout == ""
            assert "source directory" in missing.stderr
            assert "uv tool install '.[mcp]'" in missing.stderr
            assert "Traceback" not in missing.stderr and "/" not in missing.stderr
            sdk = "absent"
        else:
            asyncio.run(_check_mcp(mcp, home))
            # The SDK owns session cleanup. Check the executable's exit status on STDIO EOF too.
            eof = _run(home, str(mcp))
            eof.check_returncode()
            assert eof.stdout == "" and "Traceback" not in eof.stderr
            sdk = version("mcp")

    print(
        f"{args.mode} wheel smoke passed on {platform.system()} {platform.machine()}, "
        f"Python {platform.python_version()}, MCP SDK {sdk}"
    )


if __name__ == "__main__":
    # Ignore the caller's PYTHONPATH, user site, and checkout when importing the installed SDK.
    if not sys.flags.isolated:
        os.execv(sys.executable, [sys.executable, "-I", *sys.argv])
    main()
