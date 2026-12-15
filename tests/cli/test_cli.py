import asyncio
import os
from collections.abc import Iterator, Mapping
from io import StringIO
from pathlib import Path
from typing import Never, TextIO, cast

import httpx
import pytest

from agent_search_gateway import __version__
from agent_search_gateway.cli import build_parser, main, run_command
from agent_search_gateway.doctor import DoctorCheck, DoctorReport, DoctorStatus
from agent_search_gateway.errors import ConfigFailure, DaemonUnavailable, ErrorCode, ProtocolFailure
from agent_search_gateway.models import (
    ErrorResponse,
    KeywordSearchRequest,
    LLMSearchRequest,
    PaperSearchRequest,
    Request,
    Response,
    ShutdownRequest,
    SuccessResponse,
    URLFetchRequest,
)
from agent_search_gateway.observability import DebugLoggingSession
from agent_search_gateway.paths import RuntimePaths
from agent_search_gateway.runtime import Runtime
from tests.support.provider_option_cases import MIGRATIONS, MigrationCase


@pytest.mark.parametrize("migration", MIGRATIONS, ids=lambda row: row.legacy)
@pytest.mark.parametrize("variant", ["alone", "equal", "conflict", "disabled"])
async def test_start_rejects_removed_provider_option_before_runtime(
    tmp_path: Path, migration: MigrationCase, variant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    original = migration.toml(variant)
    paths.config_file.write_bytes(original)
    stdout, stderr = StringIO(), StringIO()

    def unexpected_build(*args: object, **kwargs: object) -> None:
        pytest.fail("Invalid config reached Runtime assembly")

    monkeypatch.setattr(Runtime, "build", unexpected_build)
    code = await run_command(
        build_parser().parse_args(["start"]), paths, stdout=stdout, stderr=stderr
    )

    assert code == 1
    assert stdout.getvalue() == ""
    assert stderr.getvalue() == migration.hint + "\n"
    assert paths.config_file.read_bytes() == original
    assert not paths.socket_file.exists()


@pytest.mark.parametrize("flag", ["--version", "-v"])
def test_cli_version_flags_exit_before_runtime(
    flag: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail_runtime() -> RuntimePaths:
        raise AssertionError("Version output must not access runtime paths")

    monkeypatch.setattr(RuntimePaths, "default", fail_runtime)
    with pytest.raises(SystemExit) as caught:
        main([flag])

    captured = capsys.readouterr()
    assert caught.value.code == 0
    assert captured.out == f"agent-search-gateway {__version__}\n"
    assert captured.err == ""


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["start", "--version"],
        ["stop", "-v"],
        ["doctor", "--version"],
        ["status", "--version"],
        ["status", "-v"],
        ["keyword-search", "query", "-v"],
        ["paper-search", "query", "--version"],
        ["llm-search", "prompt", "-v"],
        ["agent-search", "prompt", "--version"],
        ["url-fetch", "https://example.com", "-v"],
    ],
)
def test_cli_version_does_not_change_required_command_or_child_flags(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        build_parser().parse_args(argv)
    assert caught.value.code == 2


def test_status_parser_accepts_standalone_command() -> None:
    parser = build_parser()
    try:
        args = parser.parse_args(["status"])
    except SystemExit:
        pytest.fail("status must be registered as a standalone CLI command")

    assert vars(args) == {"command": "status"}
    assert "status" in parser.format_help()


@pytest.mark.parametrize("argv", [["status", "extra"], ["status", "--json"]])
def test_status_parser_rejects_unsupported_arguments(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        build_parser().parse_args(argv)
    assert caught.value.code == 2


async def _invoke_selector_cli(
    tmp_path: Path, argv: list[str]
) -> tuple[int, str, str, list[Request]]:
    calls: list[Request] = []

    async def client(_socket_path: Path, request: Request) -> Response:
        calls.append(request)
        return SuccessResponse("/tmp/result.jsonl")

    stdout, stderr = StringIO(), StringIO()
    paths = RuntimePaths(
        config_file=tmp_path / "config.toml",
        socket_file=tmp_path / "gateway.sock",
        results_dir=tmp_path / "results",
    )
    code = await run_command(
        build_parser().parse_args(argv), paths, client=client, stdout=stdout, stderr=stderr
    )
    return code, stdout.getvalue(), stderr.getvalue(), calls


async def test_options_shorthand_sends_one_canonical_map(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as caught:
        build_parser().parse_args(["keyword-search", "--help"])
    assert caught.value.code == 0
    assert "--options JSON" in capsys.readouterr().out

    argv = ["keyword-search", " retrieval ", "--provider", " parallel "]
    expected = KeywordSearchRequest(
        "retrieval", provider="parallel", options={"parallel": {"objective": "Find reports"}}
    )
    for value in ('{"objective":"Find reports"}', '{"parallel":{"objective":"Find reports"}}'):
        assert await _invoke_selector_cli(tmp_path, [*argv, "--options", value]) == (
            0,
            "/tmp/result.jsonl\n",
            "",
            [expected],
        )


@pytest.mark.parametrize(
    ("argv", "raw", "expected"),
    [
        (
            ["paper-search", " topic ", "--provider", " semantic_scholar "],
            '{"limit":5}',
            PaperSearchRequest(
                "topic", provider="semantic_scholar", options={"semantic_scholar": {"limit": 5}}
            ),
        ),
        (
            ["llm-search", " topic ", "--scope", "paper", "--model", " Model "],
            '{"Main":{"temperature":0.2}}',
            LLMSearchRequest(
                "topic", "paper", model="Model", options={"Main": {"temperature": 0.2}}
            ),
        ),
        (
            ["llm-search", "topic", "--provider", " Main "],
            '{"Main":{"Main":{"native":true}}}',
            LLMSearchRequest(
                "topic", provider="Main", options={"Main": {"Main": {"native": True}}}
            ),
        ),
        (
            ["url-fetch", " https://EXAMPLE.com/a ", " focus "],
            '{"firecrawl":{"parsers":["pdf"]}}',
            URLFetchRequest(
                "https://example.com/a", "focus", options={"firecrawl": {"parsers": ["pdf"]}}
            ),
        ),
        (
            ["keyword-search", "topic"],
            '{"parallel":{"mode":"fast"},"tavily":{"max_results":5}}',
            KeywordSearchRequest(
                "topic", options={"parallel": {"mode": "fast"}, "tavily": {"max_results": 5}}
            ),
        ),
        (
            ["keyword-search", "topic"],
            '{"parallel":{}}',
            KeywordSearchRequest("topic", options={"parallel": {}}),
        ),
        (
            ["keyword-search", "topic", "--provider", "parallel"],
            '{"settings":{"native":true}}',
            KeywordSearchRequest(
                "topic", provider="parallel", options={"parallel": {"settings": {"native": True}}}
            ),
        ),
    ],
    ids=["paper", "model", "wrapped", "focus", "multiple", "single", "nested"],
)
async def test_options_preserve_selection_and_positionals(
    tmp_path: Path, argv: list[str], raw: str, expected: Request
) -> None:
    assert await _invoke_selector_cli(tmp_path, [*argv, f"--options={raw}"]) == (
        0,
        "/tmp/result.jsonl\n",
        "",
        [expected],
    )


@pytest.mark.parametrize(
    ("arguments", "focus"),
    [
        (["--options", '{"firecrawl":{}}', " focus "], "focus"),
        (['--options={"firecrawl":{}}', " focus "], "focus"),
        (["--options", '{"firecrawl":{}}'], None),
        (["--options", '{"firecrawl":{}}', "--", "--options=literal"], "--options=literal"),
    ],
)
async def test_fetch_options_after_url(
    tmp_path: Path, arguments: list[str], focus: str | None
) -> None:
    url = "https://example.com/a"
    assert await _invoke_selector_cli(tmp_path, ["url-fetch", url, *arguments]) == (
        0,
        "/tmp/result.jsonl\n",
        "",
        [URLFetchRequest(url, focus, options={"firecrawl": {}})],
    )


@pytest.mark.parametrize(
    "argv",
    [
        ["keyword-search", "query", "--options", "{}", "--options=private-marker"],
        ["llm-search", "prompt", "--options=private-marker", "--options", "{}"],
        ["url-fetch", "https://example.com", "--options"],
        ["url-fetch", "https://example.com", "--options={}", "focus", "--options=private-marker"],
        ["url-fetch", "https://example.com", "--options={}", "focus", "private-marker"],
        ["paper-search", "query", "--opt=private-marker"],
        ["keyword-search", "query", "--o", "private-marker"],
        ["agent-search", "--option", "private-marker", "prompt"],
        ["--opt=private-marker", "doctor"],
        ["status", "--options-private-marker"],
        ["stop", "--", "--options", "private-marker"],
        ["agent-search", "--options", "private-marker", "prompt"],
        ["agent-search", "prompt", "--options=private-marker"],
        ["start", "--options", "private-marker"],
        ["stop", "--options=private-marker"],
        ["doctor", "--options", "private-marker"],
        ["status", "--options=private-marker"],
        ["--options", "private-marker", "paper-search", "query"],
        ["keyword-search", "query", "--options", "{}", "private-marker"],
        ["llm-search", "q", "--options", "{}", "--scope", "private-marker"],
    ],
    ids=[
        "repeat",
        "repeat-first-attached",
        "missing",
        "fetch-repeat",
        "fetch-extra",
        "abbreviation",
        "shortest-prefix",
        "agent-prefix",
        "global-prefix",
        "malformed-flag",
        "after-separator",
        "agent-positional",
        "agent-attached",
        "start",
        "stop",
        "doctor",
        "status",
        "global",
        "extra",
        "scope",
    ],
)
def test_options_usage_is_safe(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        build_parser().parse_args(argv)
    captured = capsys.readouterr()
    assert caught.value.code == 2
    assert captured.out == ""
    assert "usage:" in captured.err
    assert "private-marker" not in captured.err


def test_parser_keeps_legacy_diagnostics_after_rejected_options(
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = build_parser()
    with pytest.raises(SystemExit) as caught:
        parser.parse_args(["--options", "private-marker", "doctor"])
    assert caught.value.code == 2
    assert "private-marker" not in capsys.readouterr().err

    for argv, detail in (
        (["keyword-search"], "required: query"),
        (["llm-search", "q", "--scope", "typo"], "invalid choice"),
        (["status", "--json"], "unrecognized arguments: --json"),
    ):
        with pytest.raises(SystemExit) as caught:
            parser.parse_args(argv)
        assert caught.value.code == 2
        assert detail in capsys.readouterr().err


def test_parser_keeps_legacy_flag_abbreviations() -> None:
    parser = build_parser()
    for command in ("keyword-search", "paper-search"):
        assert parser.parse_args([command, "q", "--prov", "p"]).provider == "p"
    args = parser.parse_args(["llm-search", "q", "--prov=p", "--sc", "paper", "--mod", "m"])
    assert (args.provider, args.scope, args.model) == ("p", "paper", "m")
    assert parser.parse_args(["keyword-search", "--", "--opt"]).query == "--opt"


def test_options_usage_is_safe_from_sys_argv(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.argv", ["asg", "status", "--options", "private-marker"])
    with pytest.raises(SystemExit) as caught:
        main()
    assert caught.value.code == 2
    assert "private-marker" not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("argv", "raw"),
    [
        (["keyword-search", "q"], '{"private-marker":'),
        (["keyword-search", "q"], r'{"a":{"private-marker":0,"\u0070rivate-marker":1}}'),
        (["keyword-search", "q"], '{"a":{"private-marker":' + "[" * 32 + "]" * 32 + "}}"),
        (["paper-search", "q"], r'{"a":{"private-marker":"\ud800"}}'),
        (["paper-search", "q"], "null"),
        (["url-fetch", "https://example.com"], '["private-marker"]'),
        (["url-fetch", "https://example.com"], '{"objective":"private-marker"}'),
        (["llm-search", "q", "--model", "m"], '{"private-marker":1}'),
        (["llm-search", "q", "--provider", "a"], '{"a":"private-marker"}'),
        (["llm-search", "q", "--provider", "a"], '{"a":{},"private-marker":{}}'),
        (["keyword-search", "q", "--provider", "a"], '{"private-marker":1e999}'),
    ],
    ids=[
        "syntax",
        "duplicate",
        "depth",
        "surrogate",
        "null",
        "array",
        "fetch-shorthand",
        "model-shorthand",
        "scalar-wrapper",
        "mixed-wrapper",
        "nonfinite",
    ],
)
async def test_options_rejected_before_socket(tmp_path: Path, argv: list[str], raw: str) -> None:
    code, stdout, stderr, calls = await _invoke_selector_cli(tmp_path, [*argv, "--options", raw])
    assert (code, stdout, calls) == (1, "", [])
    assert stderr.startswith("Invalid --options: ")
    assert "private-marker" not in stderr


@pytest.mark.parametrize("command", ["keyword-search", "paper-search", "llm-search", "url-fetch"])
def test_options_help(command: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        build_parser().parse_args([command, "--help"])
    assert caught.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "--options JSON" in help_text
    assert '{"alias":{"field":1}}' in help_text
    assert "does not select providers" in help_text
    assert "secrets" in help_text
    if command == "url-fetch":
        assert "map only" in help_text
        assert "--provider" not in help_text
    else:
        assert "--provider" in help_text
        assert """use '{"field":1}'""" in help_text


async def test_keyword_cli_forwards_trimmed_provider(tmp_path: Path) -> None:
    code, stdout, stderr, calls = await _invoke_selector_cli(
        tmp_path, ["keyword-search", "query", "--provider", "  exa  "]
    )
    assert (code, stdout, stderr) == (0, "/tmp/result.jsonl\n", "")
    assert calls == [KeywordSearchRequest("query", provider="exa")]


@pytest.mark.parametrize("command", ["keyword-search", "paper-search"])
@pytest.mark.parametrize("provider", [None, "  MixedCase  "])
async def test_discovery_cli_selector_values(
    tmp_path: Path, command: str, provider: str | None
) -> None:
    argv = [command, "  query  "]
    if provider is not None:
        argv += ["--provider", provider]
    code, _, stderr, calls = await _invoke_selector_cli(tmp_path, argv)
    request_type = KeywordSearchRequest if command == "keyword-search" else PaperSearchRequest
    assert code == 0 and stderr == ""
    assert calls == [
        request_type("query", provider=provider.strip() if provider is not None else None)
    ]


@pytest.mark.parametrize("scope", ["web", "paper", "all"])
@pytest.mark.parametrize("provider", [None, "  OpenAI_Main  "])
@pytest.mark.parametrize("model", [None, "  Model-Name  "])
async def test_llm_cli_selector_combinations(
    tmp_path: Path, scope: str, provider: str | None, model: str | None
) -> None:
    argv = ["llm-search", "  prompt  ", "--scope", scope]
    if provider is not None:
        argv += ["--provider", provider]
    if model is not None:
        argv += ["--model", model]
    code, _, stderr, calls = await _invoke_selector_cli(tmp_path, argv)
    assert code == 0 and stderr == ""
    request = calls[0]
    assert isinstance(request, LLMSearchRequest)
    assert (request.prompt, request.scope) == ("prompt", scope)
    assert request.provider == (provider.strip() if provider is not None else None)
    assert request.model == (model.strip() if model is not None else None)


@pytest.mark.parametrize(
    ("command", "flag", "message"),
    [
        ("keyword-search", "--provider", "Provider must not be empty"),
        ("paper-search", "--provider", "Provider must not be empty"),
        ("llm-search", "--provider", "Provider must not be empty"),
        ("llm-search", "--model", "Model must not be empty"),
        ("agent-search", "--provider", "Provider must not be empty"),
        ("agent-search", "--model", "Model must not be empty"),
    ],
)
@pytest.mark.parametrize("blank", ["", "   ", "\t"])
async def test_cli_rejects_blank_selector_before_socket(
    tmp_path: Path, command: str, flag: str, message: str, blank: str
) -> None:
    assert await _invoke_selector_cli(tmp_path, [command, "text", flag, blank]) == (
        1,
        "",
        message + "\n",
        [],
    )


@pytest.mark.parametrize(
    "command", ["keyword-search", "paper-search", "llm-search", "agent-search"]
)
async def test_empty_query_precedes_empty_selector(tmp_path: Path, command: str) -> None:
    message = "Prompt" if command in {"llm-search", "agent-search"} else "Query"
    assert await _invoke_selector_cli(tmp_path, [command, " ", "--provider", " "]) == (
        1,
        "",
        f"{message} must not be empty\n",
        [],
    )


@pytest.mark.parametrize(
    "argv",
    [
        ["url-fetch", "https://example.com", "--provider", "p"],
        ["url-fetch", "https://example.com", "--model", "m"],
        ["start", "--provider", "p"],
        ["start", "--model", "m"],
        ["stop", "--provider", "p"],
        ["stop", "--model", "m"],
        ["doctor", "--provider", "p"],
        ["doctor", "--model", "m"],
        ["status", "--provider", "p"],
        ["status", "--model", "m"],
        ["keyword-search", "query", "--model", "m"],
        ["paper-search", "query", "--model", "m"],
    ],
)
def test_selectors_are_not_global_cli_flags(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as error:
        build_parser().parse_args(argv)
    assert error.value.code == 2


async def test_agent_cli_builds_independent_request(tmp_path: Path) -> None:
    try:
        result = await _invoke_selector_cli(tmp_path, ["agent-search", "  topic  "])
    except SystemExit:
        pytest.fail("agent-search must be registered in the CLI")
    from agent_search_gateway.models import AgentSearchRequest

    assert result == (0, "/tmp/result.jsonl\n", "", [AgentSearchRequest("topic")])


@pytest.mark.parametrize("scope", ["web", "paper", "all"])
@pytest.mark.parametrize("provider", [None, "  AgY  "])
@pytest.mark.parametrize("model", [None, "  Pinned-Model  "])
async def test_agent_cli_selector_combinations(
    tmp_path: Path,
    scope: str,
    provider: str | None,
    model: str | None,
) -> None:
    from agent_search_gateway.models import AgentSearchRequest

    argv = ["agent-search", "  topic  ", "--scope", scope]
    if provider is not None:
        argv += ["--provider", provider]
    if model is not None:
        argv += ["--model", model]
    code, stdout, stderr, calls = await _invoke_selector_cli(tmp_path, argv)
    assert (code, stdout, stderr) == (0, "/tmp/result.jsonl\n", "")
    [request] = calls
    assert isinstance(request, AgentSearchRequest)
    assert (request.prompt, request.scope) == ("topic", scope)
    assert request.provider == (provider.strip() if provider is not None else None)
    assert request.model == (model.strip() if model is not None else None)


async def test_agent_cli_reports_daemon_failure_on_stderr(tmp_path: Path) -> None:
    async def client(path: Path, request: Request) -> Response:
        return ErrorResponse(
            ErrorCode.NO_AGENT_SEARCH_PROVIDERS, "No Agent search providers are configured"
        )

    out, err = StringIO(), StringIO()
    code = await run_command(
        build_parser().parse_args(["agent-search", "q"]),
        RuntimePaths.from_home(tmp_path),
        client=client,
        stdout=out,
        stderr=err,
    )
    assert (code, out.getvalue(), err.getvalue()) == (
        1,
        "",
        "No Agent search providers are configured\n",
    )


def test_agent_cli_rejects_invalid_scope() -> None:
    with pytest.raises(SystemExit) as caught:
        build_parser().parse_args(["agent-search", "q", "--scope", "invalid"])
    assert caught.value.code == 2


class _FakeDaemon:
    def __init__(self) -> None:
        self.start_calls = 0

    async def start(self) -> None:
        self.start_calls += 1


async def test_cli_renders_exact_stdout_stderr_and_exit_codes(tmp_path: Path) -> None:
    parser = build_parser()
    for argv in (
        ["start"],
        ["stop"],
        ["doctor"],
        ["status"],
        ["keyword-search", "query"],
        ["paper-search", "query"],
        ["llm-search", "prompt"],
        ["llm-search", "prompt", "--scope", "paper"],
        ["url-fetch", "https://example.com"],
        ["url-fetch", "https://example.com", "focus"],
    ):
        assert parser.parse_args(argv).command == argv[0]

    paths = RuntimePaths(
        config_file=tmp_path / "config.toml",
        socket_file=tmp_path / "gateway.sock",
        results_dir=tmp_path / "results",
    )
    calls: list[Request] = []
    response: Response = SuccessResponse("result text")
    missing = False
    protocol_failure = False

    async def client(_socket_path: Path, request: Request) -> Response:
        nonlocal response
        calls.append(request)
        if missing:
            raise DaemonUnavailable("missing")
        if protocol_failure:
            raise ProtocolFailure(ErrorCode.PROTOCOL_ERROR, "bad local protocol")
        return response

    async def invoke(argv: list[str]) -> tuple[int, str, str]:
        stdout = StringIO()
        stderr = StringIO()
        code = await run_command(
            parser.parse_args(argv),
            paths,
            client=client,
            daemon_factory=lambda _paths, **_kwargs: _FakeDaemon(),
            stdout=stdout,
            stderr=stderr,
        )
        return code, stdout.getvalue(), stderr.getvalue()

    before = len(calls)
    assert await invoke(["keyword-search", "   "]) == (
        1,
        "",
        "Query must not be empty\n",
    )
    assert await invoke(["paper-search", "   "]) == (
        1,
        "",
        "Query must not be empty\n",
    )
    assert await invoke(["llm-search", "\t "]) == (
        1,
        "",
        "Prompt must not be empty\n",
    )
    assert await invoke(["url-fetch", "ftp://example.com"]) == (
        1,
        "",
        "URL must be a valid HTTP or HTTPS URL\n",
    )
    assert len(calls) == before

    missing = True
    assert await invoke(["keyword-search", "query"]) == (
        1,
        "",
        "Start the daemon with: agent-search-gateway start\n",
    )
    assert await invoke(["stop"]) == (0, "Daemon is not running.\n", "")
    missing = False

    response = SuccessResponse("/tmp/results.jsonl")
    assert await invoke(["keyword-search", "  query  "]) == (
        0,
        "/tmp/results.jsonl\n",
        "",
    )
    keyword_request = calls[-1]
    assert isinstance(keyword_request, KeywordSearchRequest)
    assert keyword_request.query == "query"

    response = SuccessResponse("/tmp/papers.jsonl")
    assert await invoke(["paper-search", "  papers  "]) == (
        0,
        "/tmp/papers.jsonl\n",
        "",
    )
    paper_request = calls[-1]
    assert isinstance(paper_request, PaperSearchRequest)
    assert paper_request.query == "papers"

    response = SuccessResponse("llm result")
    assert await invoke(["llm-search", "  prompt  "]) == (0, "llm result\n", "")
    llm_request = calls[-1]
    assert isinstance(llm_request, LLMSearchRequest)
    assert llm_request.prompt == "prompt"
    assert llm_request.scope == "web"

    response = SuccessResponse("paper llm result")
    assert await invoke(["llm-search", "prompt", "--scope", "paper"]) == (
        0,
        "paper llm result\n",
        "",
    )
    scoped_request = calls[-1]
    assert isinstance(scoped_request, LLMSearchRequest)
    assert scoped_request == LLMSearchRequest("prompt", "paper")

    response = SuccessResponse("content")
    assert await invoke(["url-fetch", " https://EXAMPLE.com/a ", "   "]) == (
        0,
        "content\n",
        "",
    )
    fetch_request = calls[-1]
    assert isinstance(fetch_request, URLFetchRequest)
    assert fetch_request.url == "https://example.com/a"
    assert fetch_request.focus is None

    response = ErrorResponse(ErrorCode.ALL_PROVIDERS_FAILED, "provider failure")
    assert await invoke(["keyword-search", "query"]) == (
        1,
        "",
        "provider failure\n",
    )

    protocol_failure = True
    assert await invoke(["keyword-search", "query"]) == (
        1,
        "",
        "bad local protocol\n",
    )
    protocol_failure = False

    response = SuccessResponse("Daemon stopped.")
    assert await invoke(["stop"]) == (0, "Daemon stopped.\n", "")
    shutdown_request = calls[-1]
    assert isinstance(shutdown_request, ShutdownRequest)

    daemon = _FakeDaemon()
    stdout = StringIO()
    stderr = StringIO()
    code = await run_command(
        parser.parse_args(["start"]),
        paths,
        client=client,
        daemon_factory=lambda _paths, **_kwargs: daemon,
        stdout=stdout,
        stderr=stderr,
    )
    assert code == 0
    assert daemon.start_calls == 1
    assert stdout.getvalue() == ""
    assert stderr.getvalue() == ""


def test_start_debug_is_scoped_to_start_parser() -> None:
    parser = build_parser()

    assert parser.parse_args(["start"]).debug is False
    assert parser.parse_args(["start", "--debug"]).debug is True
    for argv in (
        ["stop", "--debug"],
        ["doctor", "--debug"],
        ["status", "--debug"],
        ["keyword-search", "query", "--debug"],
        ["llm-search", "prompt", "--debug"],
        ["url-fetch", "https://example.com", "--debug"],
    ):
        with pytest.raises(SystemExit) as caught:
            parser.parse_args(argv)
        assert caught.value.code == 2


async def test_start_debug_configures_before_factory_and_always_closes(tmp_path: Path) -> None:
    parser = build_parser()
    paths = RuntimePaths.from_home(tmp_path)
    events: list[str] = []

    class FakeSession:
        def close(self) -> None:
            events.append("close")

    session = cast(DebugLoggingSession, FakeSession())
    daemon = _FakeDaemon()

    def configure(log_file: Path, *, stderr: StringIO) -> DebugLoggingSession:
        assert log_file == paths.debug_log_file
        events.append("configure")
        return session

    def factory(
        received_paths: RuntimePaths,
        *,
        debug: bool,
        logging_session: DebugLoggingSession | None,
    ) -> _FakeDaemon:
        assert received_paths == paths
        assert debug is True
        assert logging_session is session
        events.append("factory")
        return daemon

    stdout = StringIO()
    stderr = StringIO()
    code = await run_command(
        parser.parse_args(["start", "--debug"]),
        paths,
        daemon_factory=factory,
        logging_configurer=configure,
        stdout=stdout,
        stderr=stderr,
    )

    assert code == 0
    assert daemon.start_calls == 1
    assert events == ["configure", "factory", "close"]
    assert stdout.getvalue() == ""
    assert stderr.getvalue() == ""


async def test_start_debug_bootstrap_failure_is_safe_and_normal_start_is_unaffected(
    tmp_path: Path,
) -> None:
    parser = build_parser()
    paths = RuntimePaths.from_home(tmp_path)
    factory_calls = 0
    configure_calls = 0

    def failing_configurer(log_file: Path, *, stderr: StringIO) -> DebugLoggingSession:
        nonlocal configure_calls
        configure_calls += 1
        raise ConfigFailure(ErrorCode.CONFIG_ERROR, "safe debug bootstrap failure")

    def factory(
        received_paths: RuntimePaths,
        *,
        debug: bool,
        logging_session: DebugLoggingSession | None,
    ) -> _FakeDaemon:
        nonlocal factory_calls
        factory_calls += 1
        return _FakeDaemon()

    debug_stdout = StringIO()
    debug_stderr = StringIO()
    debug_code = await run_command(
        parser.parse_args(["start", "--debug"]),
        paths,
        daemon_factory=factory,
        logging_configurer=failing_configurer,
        stdout=debug_stdout,
        stderr=debug_stderr,
    )
    assert debug_code == 1
    assert factory_calls == 0
    assert configure_calls == 1
    assert debug_stdout.getvalue() == ""
    assert debug_stderr.getvalue() == "safe debug bootstrap failure\n"

    normal_stdout = StringIO()
    normal_stderr = StringIO()
    normal_code = await run_command(
        parser.parse_args(["start"]),
        paths,
        daemon_factory=factory,
        logging_configurer=failing_configurer,
        stdout=normal_stdout,
        stderr=normal_stderr,
    )
    assert normal_code == 0
    assert factory_calls == 1
    assert configure_calls == 1
    assert not paths.debug_log_file.exists()


@pytest.mark.parametrize(
    ("exit_code", "line"),
    [(0, "[ok] daemon running\n"), (1, "[info] daemon not running\n")],
)
async def test_status_runs_locally_and_preserves_runner_result(
    tmp_path: Path, exit_code: int, line: str
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    stdout, stderr = StringIO(), StringIO()
    calls: list[tuple[Path, TextIO]] = []

    async def status_runner(socket_file: Path, *, stdout: TextIO) -> int:
        calls.append((socket_file, stdout))
        stdout.write(line)
        return exit_code

    def forbidden(*args: object, **kwargs: object) -> Never:
        pytest.fail("status must not call another CLI execution path")

    code = await run_command(
        build_parser().parse_args(["status"]),
        paths,
        client=forbidden,
        daemon_factory=forbidden,
        doctor_runner=forbidden,
        logging_configurer=forbidden,
        status_runner=status_runner,
        stdout=stdout,
        stderr=stderr,
    )

    assert len(calls) == 1
    socket_file, received_stdout = calls[0]
    assert socket_file is paths.socket_file
    assert received_stdout is stdout
    assert (code, stdout.getvalue(), stderr.getvalue()) == (exit_code, line, "")


@pytest.mark.parametrize("config_kind", ["missing", "malformed"])
@pytest.mark.parametrize("environ_kind", ["empty", "unreadable", "default"])
async def test_status_does_not_load_configuration_or_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config_kind: str,
    environ_kind: str,
) -> None:
    from agent_search_gateway import cli, config, daemon, doctor
    from agent_search_gateway.runtime import Runtime

    paths = RuntimePaths.from_home(tmp_path)
    if config_kind == "malformed":
        paths.config_file.parent.mkdir(parents=True)
        paths.config_file.write_text("[malformed\n", encoding="utf-8")
    entries_before = {
        path: path.read_bytes() if path.is_file() else None for path in tmp_path.rglob("*")
    }
    args = build_parser().parse_args(["status"])
    stdout, stderr = StringIO(), StringIO()

    def forbidden(*args: object, **kwargs: object) -> Never:
        pytest.fail("status must not access configuration, runtime, or another CLI execution path")

    class UnreadableEnvironment(Mapping[str, str]):
        def __getitem__(self, key: str) -> str:
            pytest.fail("status must not read environment values")

        def __iter__(self) -> Iterator[str]:
            pytest.fail("status must not iterate the environment")

        def __len__(self) -> int:
            pytest.fail("status must not inspect the environment")

    environ: Mapping[str, str] | None
    if environ_kind == "empty":
        environ = {}
    elif environ_kind == "unreadable":
        environ = UnreadableEnvironment()
    else:
        environ = None

    monkeypatch.setattr(cli, "_request_from_args", forbidden)
    for module in (config, daemon, doctor):
        monkeypatch.setattr(module, "load_toml", forbidden)
        monkeypatch.setattr(module, "resolve_config", forbidden)
    monkeypatch.setattr(httpx, "AsyncClient", forbidden)
    monkeypatch.setattr(httpx, "Client", forbidden)
    monkeypatch.setattr(Runtime, "build", forbidden)
    monkeypatch.setattr(doctor, "probe_directory_writable", forbidden)
    monkeypatch.setattr(doctor, "_probe_open_websearch_health", forbidden)

    with monkeypatch.context() as process_environment:
        process_environment.setattr(os, "environ", UnreadableEnvironment())
        code = await run_command(
            args,
            paths,
            client=forbidden,
            daemon_factory=forbidden,
            doctor_runner=forbidden,
            logging_configurer=forbidden,
            environ=environ,
            stdout=stdout,
            stderr=stderr,
        )

    assert (code, stdout.getvalue(), stderr.getvalue()) == (
        1,
        "[info] daemon not running\n",
        "",
    )
    assert {
        path: path.read_bytes() if path.is_file() else None for path in tmp_path.rglob("*")
    } == entries_before
    assert not paths.socket_file.parent.exists()
    assert not paths.results_dir.exists()
    assert not paths.logs_dir.exists()
    assert not paths.debug_log_file.exists()


async def test_status_internal_failure_is_concise(tmp_path: Path) -> None:
    async def broken_runner(socket_file: Path, *, stdout: TextIO) -> int:
        raise RuntimeError("synthetic-status-marker\nunexpected internal detail")

    stdout, stderr = StringIO(), StringIO()
    code = await run_command(
        build_parser().parse_args(["status"]),
        RuntimePaths.from_home(tmp_path),
        status_runner=broken_runner,
        stdout=stdout,
        stderr=stderr,
    )

    assert (code, stdout.getvalue(), stderr.getvalue()) == (
        1,
        "",
        "[fail] status internal error\n",
    )


async def test_status_unsupported_probe_state_is_an_internal_failure(tmp_path: Path) -> None:
    from agent_search_gateway.socket_probe import SocketProbeResult, SocketState
    from agent_search_gateway.status import run_status

    paths = RuntimePaths.from_home(tmp_path)
    calls: list[Path] = []

    async def invalid_probe(socket_file: Path) -> SocketProbeResult:
        calls.append(socket_file)
        return SocketProbeResult(cast(SocketState, "unsupported"))

    async def status_runner(socket_file: Path, *, stdout: TextIO) -> int:
        return await run_status(socket_file, stdout=stdout, socket_probe=invalid_probe)

    stdout, stderr = StringIO(), StringIO()
    code = await run_command(
        build_parser().parse_args(["status"]),
        paths,
        status_runner=status_runner,
        stdout=stdout,
        stderr=stderr,
    )

    assert calls == [paths.socket_file]
    assert (code, stdout.getvalue(), stderr.getvalue()) == (
        1,
        "",
        "[fail] status internal error\n",
    )


async def test_status_cancellation_propagates(tmp_path: Path) -> None:
    cancellation = asyncio.CancelledError("synthetic-status-cancellation")

    async def cancelled_runner(socket_file: Path, *, stdout: TextIO) -> int:
        raise cancellation

    stdout, stderr = StringIO(), StringIO()
    with pytest.raises(asyncio.CancelledError) as caught:
        await run_command(
            build_parser().parse_args(["status"]),
            RuntimePaths.from_home(tmp_path),
            status_runner=cancelled_runner,
            stdout=stdout,
            stderr=stderr,
        )

    assert caught.value is cancellation
    assert stdout.getvalue() == ""
    assert stderr.getvalue() == ""


async def test_doctor_runs_locally_renders_all_checks_and_uses_report_exit_code(
    tmp_path: Path,
) -> None:
    parser = build_parser()
    paths = RuntimePaths.from_home(tmp_path)
    expected_environ = {"DOCTOR_ENV_NAME": "present"}
    report = DoctorReport(
        (
            DoctorCheck(DoctorStatus.OK, "configuration valid"),
            DoctorCheck(DoctorStatus.INFO, "synthetic configuration note"),
            DoctorCheck(DoctorStatus.FAIL, "synthetic failure"),
        )
    )
    runner_calls = 0

    async def doctor_runner(
        received_paths: RuntimePaths,
        *,
        environ: dict[str, str],
    ) -> DoctorReport:
        nonlocal runner_calls
        runner_calls += 1
        assert received_paths == paths
        assert environ == expected_environ
        return report

    async def forbidden_client(_socket_path: Path, _request: Request) -> Response:
        raise AssertionError("doctor must not use socket client")

    def forbidden_daemon_factory(*args: object, **kwargs: object) -> _FakeDaemon:
        raise AssertionError("doctor must not construct daemon")

    stdout = StringIO()
    stderr = StringIO()
    code = await run_command(
        parser.parse_args(["doctor"]),
        paths,
        client=forbidden_client,
        daemon_factory=forbidden_daemon_factory,
        doctor_runner=doctor_runner,
        environ=expected_environ,
        stdout=stdout,
        stderr=stderr,
    )

    assert runner_calls == 1
    assert code == 1
    assert stdout.getvalue() == (
        "[ok] configuration valid\n[info] synthetic configuration note\n[fail] synthetic failure\n"
    )
    assert stderr.getvalue() == ""


async def test_doctor_uses_process_environ_by_default_without_mutation(tmp_path: Path) -> None:
    parser = build_parser()
    paths = RuntimePaths.from_home(tmp_path)
    original_environ = dict(os.environ)
    recorded_environ: dict[str, str] | None = None

    async def recording_runner(
        received_paths: RuntimePaths,
        *,
        environ: dict[str, str],
    ) -> DoctorReport:
        nonlocal recorded_environ
        assert received_paths == paths
        recorded_environ = dict(environ)
        return DoctorReport((DoctorCheck(DoctorStatus.OK, "configuration valid"),))

    stdout = StringIO()
    stderr = StringIO()
    code = await run_command(
        parser.parse_args(["doctor"]),
        paths,
        doctor_runner=recording_runner,
        stdout=stdout,
        stderr=stderr,
    )

    assert code == 0
    assert recorded_environ == original_environ
    assert dict(os.environ) == original_environ
    assert stdout.getvalue() == "[ok] configuration valid\n"
    assert stderr.getvalue() == ""


async def test_doctor_unexpected_internal_failure_is_concise(tmp_path: Path) -> None:
    parser = build_parser()
    paths = RuntimePaths.from_home(tmp_path)

    async def broken_runner(
        received_paths: RuntimePaths,
        *,
        environ: dict[str, str],
    ) -> DoctorReport:
        raise RuntimeError("sensitive internal detail")

    stdout = StringIO()
    stderr = StringIO()
    code = await run_command(
        parser.parse_args(["doctor"]),
        paths,
        doctor_runner=broken_runner,
        environ={},
        stdout=stdout,
        stderr=stderr,
    )

    assert code == 1
    assert stdout.getvalue() == ""
    assert stderr.getvalue() == "[fail] doctor internal error\n"
    assert "sensitive internal detail" not in stderr.getvalue()
