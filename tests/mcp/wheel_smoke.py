"""Exercise one installed wheel using its tool environment's Python and exposed scripts."""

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
from contextlib import aclosing
from functools import partial
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

_CLI = "agent-search-gateway"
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
        (["--help"], 0, "keyword-search"),
        (["--version"], 0, f"{_CLI} {version(_CLI)}"),
        (["start", "--help"], 0, "--debug"),
        (["keyword-search", "--help"], 0, "--provider"),
        (["keyword-search"], 2, "query"),
        (["keyword-search", "wheel smoke"], 1, f"{_CLI} start"),
    ]:
        canonical = _run(home, str(cli), *flags)
        short = _run(home, str(alias), *flags)
        assert (short.returncode, short.stdout, short.stderr) == (
            canonical.returncode,
            canonical.stdout,
            canonical.stderr,
        ), flags
        assert canonical.returncode == status, canonical.stderr
        output, empty = (
            (canonical.stdout, canonical.stderr)
            if status == 0
            else (canonical.stderr, canonical.stdout)
        )
        assert _CLI in output and expected in output and not empty, flags


async def _check_keyword_search(cli: Path, alias: Path, home: Path) -> None:
    import httpx

    from agent_search_gateway.config import resolve_config
    from agent_search_gateway.daemon import ForegroundDaemon
    from agent_search_gateway.paths import RuntimePaths
    from agent_search_gateway.providers.defaults import build_default_registry
    from agent_search_gateway.runtime import Runtime

    query = "wheel smoke"
    article = {"url": "https://example.test/article", "name": "Article", "snippet": "Abstract"}
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.method == "POST"
        assert str(request.url) == "https://api.langsearch.com/v1/web-search"
        assert json.loads(request.content) == {"query": query, "count": 10}
        return httpx.Response(200, json={"code": 200, "data": {"webPages": {"value": [article]}}})

    # A second enabled provider makes a dropped --provider selector observable.
    registry = build_default_registry()
    config = resolve_config(
        {
            "web_providers": {
                name: {
                    "enable_search": True,
                    "enable_fetch": False,
                    "credentials": [{"api_url": endpoint, "api_key_env": "WHEEL_TEST"}],
                }
                for name, endpoint in (
                    ("langsearch", "https://api.langsearch.com"),
                    ("tavily", "https://tavily.invalid"),
                )
            },
            "llm_providers": {
                "chat": {
                    "protocol": "openai",
                    "api_endpoint": "chat_completions",
                    "credentials": [
                        {"api_url": "https://llm.invalid", "api_key_env": "WHEEL_TEST"}
                    ],
                }
            },
            "global_default_llm": {"provider": "chat", "model": "offline"},
            "fetch_llm": {"judge": {}, "safety": {}, "content_clean": {}, "focus_summary": {}},
            "retry": {"max_attempts": 1},
        },
        registry,
        {"WHEEL_TEST": "fixture"},
    )
    paths = RuntimePaths.from_home(home)
    factory = partial(httpx.AsyncClient, transport=httpx.MockTransport(respond))
    runtime = await Runtime.build(config, paths, registry=registry, http_client_factory=factory)
    async with aclosing(runtime), asyncio.TaskGroup() as tasks:
        daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime, environ={})
        serving = tasks.create_task(daemon.start())
        await asyncio.wait_for(daemon.ready.wait(), timeout=5)
        try:
            for executable in (cli, alias):
                seen.clear()
                result = await asyncio.to_thread(
                    _run, home, str(executable), "keyword-search", query, "--provider", "langsearch"
                )
                assert result.returncode == 0 and not result.stderr, result.stderr
                assert len(seen) == 1
                (filename,) = result.stdout.splitlines()
                path = Path(filename)
                assert path.is_absolute() and path.resolve().parent == paths.results_dir.resolve()
                assert re.fullmatch(r"keyword-[0-9a-f]{8}\.jsonl", path.name)
                rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
                assert rows == [{"url": article["url"], "abstract": article["snippet"]}]
        finally:
            async with asyncio.timeout(5):
                await daemon.stop_for_test()
                await serving


async def _check_mcp(executable: Path, home: Path) -> None:
    from mcp import types
    from mcp.client import Client
    from mcp.client.stdio import StdioServerParameters

    assert Path(types.__file__).resolve().is_relative_to(Path(sysconfig.get_path("purelib")))
    params = StdioServerParameters(command=str(executable), cwd=home, env={"HOME": str(home)})
    async with asyncio.timeout(25), Client(params, cache=None) as client:
        assert client.protocol_version
        tools = (await client.list_tools()).tools
        assert sorted(tool.name for tool in tools) == [
            "agent_search",
            "keyword_search",
            "llm_search",
            "paper_search",
            "url_fetch",
        ]
        result = await client.call_tool("keyword_search", {"query": "wheel smoke"})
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
        _check_cli_parity(cli, alias, home)
        asyncio.run(_check_keyword_search(cli, alias, home))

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
