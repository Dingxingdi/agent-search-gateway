import asyncio
import json
import os
import shlex
from collections.abc import Iterator, Mapping
from io import StringIO
from pathlib import Path
from typing import Literal, Never, TextIO, cast

import httpx
import pytest

from agent_search_gateway import __version__
from agent_search_gateway.cli import _request_from_args, build_parser, main, run_command
from agent_search_gateway.contracts.results import ErrorResponse, Response, SuccessResponse
from agent_search_gateway.doctor import DoctorCheck, DoctorReport, DoctorStatus
from agent_search_gateway.errors import ConfigFailure, DaemonUnavailable, ErrorCode, ProtocolFailure
from agent_search_gateway.models import (
    Request,
    SearchEntry,
    SearchRequest,
    ShutdownRequest,
    URLFetchRequest,
)
from agent_search_gateway.observability import DebugLoggingSession
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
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
        ["search", "--keywords", "query", "-v"],
        ["search", "--question", "question", "--version"],
        ["fetch", "https://example.com", "-v"],
    ],
)
def test_cli_version_does_not_change_required_command_or_child_flags(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        build_parser().parse_args(argv)
    assert caught.value.code == 2


def test_search_help_explains_absolute_jsonl_path(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        build_parser().parse_args(["search", "--help"])
    assert caught.value.code == 0
    assert "Print the absolute JSONL result file path." in " ".join(capsys.readouterr().out.split())


@pytest.mark.parametrize(
    ("command", "detail"),
    [
        ("start", "Keep diagnostic output private."),
        ("stop", "An already stopped daemon also counts as success."),
        ("doctor", "An enabled open-webSearch dependency may receive a health check."),
        ("status", "Takes no arguments. Makes no upstream calls."),
        ("search", "An empty file means no results."),
        ("fetch", "A URL can also return an unavailable message."),
    ],
)
def test_command_help_before_runtime_access(
    command: str, detail: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail_runtime() -> RuntimePaths:
        raise AssertionError("Help must not access runtime paths")

    monkeypatch.setattr(RuntimePaths, "default", fail_runtime)
    with pytest.raises(SystemExit) as caught:
        main([command, "--help"])
    assert caught.value.code == 0
    output = capsys.readouterr()
    assert output.err == ""
    assert detail in " ".join(output.out.split())


def test_help_examples_build_documented_requests(capsys: pytest.CaptureFixture[str]) -> None:
    parser = build_parser()
    requests = []
    for command in ("search", "fetch"):
        with pytest.raises(SystemExit) as caught:
            parser.parse_args([command, "--help"])
        assert caught.value.code == 0
        for line in capsys.readouterr().out.splitlines():
            if line.strip().startswith("asg "):
                argv = shlex.split(line)
                assert argv[:2] == ["asg", command]
                requests.append(_request_from_args(parser.parse_args(argv[1:])))

    url = "https://example.org/"
    assert requests == [
        SearchRequest(
            keywords=("graph neural networks", "molecules"),
            question="How do graph models predict molecular properties?",
        ),
        SearchRequest(
            keywords=("databases",),
            providers={"dblp": (SearchEntry(interface="academic", extra_body={"h": 5}),)},
        ),
        URLFetchRequest(url),
        URLFetchRequest(url, "What is this domain used for?"),
        URLFetchRequest(url, options={"decodo": {"main_content": True}}),
    ]
    search = requests[1]
    assert isinstance(search, SearchRequest) and search.providers is not None
    extra = search.providers["dblp"][0].extra_body
    assert extra is not None and type(extra["h"]) is int
    assert isinstance(requests[-1], URLFetchRequest)
    assert requests[-1].options["decodo"]["main_content"] is True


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


async def test_cli_search_forwards_terms_question_and_invocations_once(tmp_path: Path) -> None:
    argv = [
        "search",
        "--keywords",
        " GRPO ",
        "DAPO",
        "--question",
        " Compare their evidence ",
        "--providers",
        '{"tavily":[{"interface":"web","extra_body":{"max_results":8}}],"arxiv":[{"interface":"academic"}],'
        '"main":[{"interface":"web","model":"small"},{"interface":"web","model":"large"}]}',
        "--include-others",
    ]
    expected = SearchRequest(
        keywords=("GRPO", "DAPO"),
        question="Compare their evidence",
        providers={
            "tavily": (SearchEntry(extra_body={"max_results": 8}, interface="web"),),
            "arxiv": (SearchEntry(interface="academic"),),
            "main": (
                SearchEntry(model="small", interface="web"),
                SearchEntry(model="large", interface="web"),
            ),
        },
        include_others=True,
    )
    assert await _invoke_selector_cli(tmp_path, argv) == (0, "/tmp/result.jsonl\n", "", [expected])


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--keywords=-literal"], SearchRequest(keywords=("-literal",))),
        (["--keywords", ' "exact phrase" '], SearchRequest(keywords=('"exact phrase"',))),
        (["--keywords", " one  expression "], SearchRequest(keywords=("one  expression",))),
        (["--question", " question "], SearchRequest(question="question")),
        (
            [
                "--providers",
                '{"semantic_scholar":[{"interface":"academic","extra_body":{"limit":5}}]}',
                "--keywords",
                " topic ",
            ],
            SearchRequest(
                keywords=("topic",),
                providers={
                    "semantic_scholar": (
                        SearchEntry(extra_body={"limit": 5}, interface="academic"),
                    )
                },
            ),
        ),
        (
            [
                "--question",
                " topic ",
                '--providers={"Main":[{"interface":"web","model":" Model ",'
                '"extra_body":{"temperature":0.2}}]}',
            ],
            SearchRequest(
                question="topic",
                providers={
                    "Main": (
                        SearchEntry(
                            model=" Model ", extra_body={"temperature": 0.2}, interface="web"
                        ),
                    )
                },
            ),
        ),
        (
            [
                "--question",
                "topic",
                '--providers={"Main":[{"interface":"web","extra_body":{"Main":{"native":true}}}]}',
            ],
            SearchRequest(
                question="topic",
                providers={
                    "Main": (SearchEntry(extra_body={"Main": {"native": True}}, interface="web"),)
                },
            ),
        ),
        (
            [
                "--keywords",
                "topic",
                "--providers",
                '{"parallel":[{"interface":"web","extra_body":{"mode":"fast"}}],'
                '"tavily":[{"interface":"web","extra_body":{"max_results":5}}]}',
            ],
            SearchRequest(
                keywords=("topic",),
                providers={
                    "parallel": (SearchEntry(extra_body={"mode": "fast"}, interface="web"),),
                    "tavily": (SearchEntry(extra_body={"max_results": 5}, interface="web"),),
                },
            ),
        ),
        (
            [
                "--keywords",
                "topic",
                '--providers={"parallel":[{"interface":"web","extra_body":{}}]}',
            ],
            SearchRequest(
                keywords=("topic",),
                providers={"parallel": (SearchEntry(extra_body={}, interface="web"),)},
            ),
        ),
        (
            [
                "--keywords",
                "topic",
                "--providers",
                '{"parallel":[{"interface":"web","extra_body":{"settings":{"native":true}}}]}',
            ],
            SearchRequest(
                keywords=("topic",),
                providers={
                    "parallel": (
                        SearchEntry(extra_body={"settings": {"native": True}}, interface="web"),
                    )
                },
            ),
        ),
    ],
    ids=[
        "dash",
        "quotes",
        "expression",
        "question",
        "paper",
        "model",
        "wrapped",
        "multiple",
        "single",
        "nested",
    ],
)
async def test_options_preserve_selection_and_positionals(
    tmp_path: Path, argv: list[str], expected: SearchRequest
) -> None:
    assert await _invoke_selector_cli(tmp_path, ["search", *argv]) == (
        0,
        "/tmp/result.jsonl\n",
        "",
        [expected],
    )


async def test_fetch_focus_before_options(tmp_path: Path) -> None:
    assert await _invoke_selector_cli(
        tmp_path,
        [
            "fetch",
            " https://EXAMPLE.com/a ",
            " focus ",
            '--options={"firecrawl":{"parsers":["pdf"]}}',
        ],
    ) == (
        0,
        "/tmp/result.jsonl\n",
        "",
        [
            URLFetchRequest(
                "https://example.com/a", "focus", options={"firecrawl": {"parsers": ["pdf"]}}
            )
        ],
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
    assert await _invoke_selector_cli(tmp_path, ["fetch", url, *arguments]) == (
        0,
        "/tmp/result.jsonl\n",
        "",
        [URLFetchRequest(url, focus, options={"firecrawl": {}})],
    )


@pytest.mark.parametrize(
    "argv",
    [
        ["search", "--keywords", "q", "--providers", "{}", "--providers=private-marker"],
        ["search", "--question", "q", "--providers=private-marker", "--providers", "{}"],
        ["search", "--keywords", "private-marker", "--providers"],
        ["search", "--question"],
        ["search", "--keywords"],
        ["search", "private-marker"],
        ["search", "--keywords", "q", "--provider", "private-marker"],
        ["search", "--keywords", "q", "--prov=private-marker"],
        ["search", "--keywords", "q", "--mod", "private-marker"],
        ["search", "--keywords", "q", "--scope", "private-marker"],
        ["search", "--keywords", "q", "--model=private-marker"],
        ["search", "--question", "q", "--options", "private-marker"],
        ["search", "--question", "q", "--options=private-marker"],
        ["search", "--question", "q", "--include-o", "private-marker"],
        ["search", "--question", "q", "--providers", "{}", "private-marker"],
        ["fetch", "https://example.com", "--options"],
        ["fetch", "https://example.com", "--options={}", "focus", "--options=private-marker"],
        ["fetch", "https://example.com", "--options={}", "focus", "private-marker"],
        ["fetch", "https://example.com", "--opt=private-marker"],
        ["fetch", "https://example.com", "--o", "private-marker"],
        ["fetch", "--option", "private-marker", "url"],
        ["--opt=private-marker", "doctor"],
        ["status", "--options-private-marker"],
        ["stop", "--", "--options", "private-marker"],
        ["start", "--options", "private-marker"],
        ["stop", "--options=private-marker"],
        ["doctor", "--options", "private-marker"],
        ["status", "--options=private-marker"],
        ["--options", "private-marker", "search", "--keywords", "query"],
        ["private-marker"],
        *[
            [command, "private-marker"]
            for command in (
                "keyword-search",
                "paper-search",
                "llm-search",
                "agent-search",
                "url-fetch",
            )
        ],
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


@pytest.mark.parametrize("program", ["asg", "agent-search-gateway"])
@pytest.mark.parametrize(
    "extra", [["--options", "private-marker"], ["--provider", "private-marker"], ["private-marker"]]
)
def test_status_usage_is_safe_before_runtime_access(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    program: str,
    extra: list[str],
) -> None:
    def forbidden() -> None:
        pytest.fail("invalid status arguments must fail before resolving the socket path")

    monkeypatch.setattr(RuntimePaths, "default", forbidden)
    monkeypatch.setattr("sys.argv", [program, "status", *extra])
    with pytest.raises(SystemExit) as caught:
        main()
    captured = capsys.readouterr()
    assert caught.value.code == 2
    assert captured.out == ""
    assert "usage:" in captured.err
    assert "Invalid arguments. See --help for usage." in captured.err
    assert "private-marker" not in captured.err


@pytest.mark.parametrize(
    "raw",
    [
        '{"private-marker":',
        r'{"a":[{"interface":"web","extra_body":{"private-marker":0,"\u0070rivate-marker":1}}]}',
        '{"a":[{"extra_body":{"private-marker":' + "[" * 32 + "]" * 32 + "}}]}",
        r'{"a":[{"interface":"academic","extra_body":{"private-marker":"\ud800"}}]}',
        "null",
        '["private-marker"]',
        '{"a":{"private-marker":1}}',
        '{"a":"private-marker"}',
        '{"a":[{"interface":"web"}],"private-marker":{}}',
        '{"a":[{"interface":"web","extra_body":{"private-marker":1e999}}]}',
        '{"a":[{"interface":"web","private-marker":1}]}',
        '{"a":[{"interface":"web","extra_body":null}]}',
        '{"a":[{"interface":"web","model":null}]}',
        '{"a":[]}',
        '{"web:private-marker":[{}]}',
        '{"a":[{"interface":"fetch"}]}',
        '{"a":[{"interface":null}]}',
        "{}",
    ],
    ids=[
        "syntax",
        "duplicate",
        "depth",
        "surrogate",
        "null",
        "array",
        "model-shorthand",
        "scalar-wrapper",
        "mixed-wrapper",
        "nonfinite",
        "entry-shorthand",
        "null-body",
        "null-model",
        "empty-array",
        "old-prefix",
        "non-search-interface",
        "null-interface",
        "empty-map",
    ],
)
async def test_options_rejected_before_socket(tmp_path: Path, raw: str) -> None:
    code, stdout, stderr, calls = await _invoke_selector_cli(
        tmp_path, ["search", "--keywords", "q", "--providers", raw]
    )
    assert (code, stdout, calls) == (1, "", [])
    assert stderr.startswith("Invalid ")
    assert "private-marker" not in stderr


@pytest.mark.parametrize(
    "raw",
    [
        '["private-marker"]',
        '{"objective":"private-marker"}',
        '{"private-marker":',
        '{"a":{"private-marker":0,"private-marker":1}}',
    ],
)
async def test_fetch_options_rejected_before_socket(tmp_path: Path, raw: str) -> None:
    code, stdout, stderr, calls = await _invoke_selector_cli(
        tmp_path, ["fetch", "https://example.com", "--options", raw]
    )
    assert (code, stdout, calls) == (1, "", [])
    assert stderr.startswith("Invalid --options: ")
    assert "private-marker" not in stderr


@pytest.mark.parametrize("command", ["search", "fetch"])
def test_options_help(command: str, capsys: pytest.CaptureFixture[str]) -> None:
    parser = build_parser()
    assert "{start,stop,doctor,status,search,fetch}" in parser.format_help()
    with pytest.raises(SystemExit) as caught:
        parser.parse_args([command, "--help"])
    assert caught.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "secrets" in help_text
    if command == "fetch":
        assert "--options JSON" in help_text
        assert '{"name":{"field":1}}' in help_text
        assert "native or LLM" in help_text and "provider name" in help_text
        assert "does not select providers" in help_text
        assert "map only" in help_text
        assert "--provider" not in help_text
    else:
        for flag in ("--keywords", "--question", "--providers JSON", "--include-others"):
            assert flag in help_text
        assert "--options" not in help_text
        assert '{"name":[{"interface":"web"}]}' in help_text
        assert "extra charges" in help_text


@pytest.mark.parametrize(
    ("selector", "interface", "model"),
    [
        ("MixedCase", "web", None),
        ("MixedCase", "academic", None),
        ("OpenAI_Main", "web", None),
        ("AgY", "web", None),
        ("OpenAI_Main", "web", "  Model-Name  "),
        ("AgY", "web", "  Pinned-Model  "),
        ("OpenAI_Main", "web", "new-model"),
        ("AgY", "web", "new-model"),
    ],
)
async def test_cli_selector_combinations(
    tmp_path: Path, selector: str, interface: Literal["web", "academic"], model: str | None
) -> None:
    selection = {selector: [{"interface": interface, **({"model": model} if model else {})}]}
    entry = SearchEntry(model=model, interface=interface)
    argv = ["search", "--question", "  prompt  ", "--providers", json.dumps(selection)]
    code, stdout, stderr, calls = await _invoke_selector_cli(tmp_path, argv)
    assert (code, stdout, stderr) == (0, "/tmp/result.jsonl\n", "")
    assert calls == [SearchRequest(question="prompt", providers={selector: (entry,)})]


@pytest.mark.parametrize("selector", [None, "main", "helper"])
@pytest.mark.parametrize("blank", ["", "   ", "\t"])
async def test_cli_rejects_blank_selector_before_socket(
    tmp_path: Path, selector: str | None, blank: str
) -> None:
    raw = json.dumps({blank: [{}]} if selector is None else {selector: [{"model": blank}]})
    assert await _invoke_selector_cli(
        tmp_path, ["search", "--question", "text", "--providers", raw]
    ) == (
        1,
        "",
        "Invalid search providers\n",
        [],
    )


@pytest.mark.parametrize("flag", ["--keywords", "--question"])
async def test_empty_query_precedes_empty_selector(tmp_path: Path, flag: str) -> None:
    assert await _invoke_selector_cli(
        tmp_path, ["search", flag, " ", "--providers", '{" ":[{}]}']
    ) == (
        1,
        "",
        "Search text must be a nonblank UTF-8 string\n",
        [],
    )


@pytest.mark.parametrize("flag", ["--provider", "--model", "--providers", "--include-others"])
@pytest.mark.parametrize("command", ["start", "stop", "doctor", "status", "fetch"])
def test_selectors_are_not_global_cli_flags(command: str, flag: str) -> None:
    argv = [command, "https://example.com"] if command == "fetch" else [command]
    with pytest.raises(SystemExit) as error:
        build_parser().parse_args([*argv, flag, "p"])
    assert error.value.code == 2


async def test_search_cli_reports_daemon_failure_on_stderr(tmp_path: Path) -> None:
    async def client(path: Path, request: Request) -> Response:
        return ErrorResponse(ErrorCode.NO_SEARCH_PROVIDERS, "No search providers are configured")

    out, err = StringIO(), StringIO()
    code = await run_command(
        build_parser().parse_args(["search", "--question", "q"]),
        RuntimePaths.from_home(tmp_path),
        client=client,
        stdout=out,
        stderr=err,
    )
    assert (code, out.getvalue(), err.getvalue()) == (
        1,
        "",
        "No search providers are configured\n",
    )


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
        ["search", "--keywords", "query"],
        ["search", "--question", "prompt"],
        ["fetch", "https://example.com"],
        ["fetch", "https://example.com", "focus"],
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
    assert await invoke(["search"]) == (1, "", "Provide keywords or a question\n")
    for flag in ("--keywords", "--question"):
        assert await invoke(["search", flag, "   "]) == (
            1,
            "",
            "Search text must be a nonblank UTF-8 string\n",
        )
    assert await invoke(["fetch", "ftp://example.com"]) == (
        1,
        "",
        "URL must be a valid HTTP or HTTPS URL\n",
    )
    assert len(calls) == before

    missing = True
    assert await invoke(["search", "--keywords", "query"]) == (
        1,
        "",
        "Start the daemon with: agent-search-gateway start\n",
    )
    assert await invoke(["stop"]) == (0, "Daemon is not running.\n", "")
    missing = False

    response = SuccessResponse("/tmp/results.jsonl")
    assert await invoke(["search", "--keywords", "  query  "]) == (
        0,
        "/tmp/results.jsonl\n",
        "",
    )
    assert calls[-1] == SearchRequest(keywords=("query",))

    response = SuccessResponse("/tmp/papers.jsonl")
    assert await invoke(
        [
            "search",
            "--keywords",
            "  papers  ",
            "--providers",
            '{"arxiv":[{"interface":"academic"}]}',
        ]
    ) == (
        0,
        "/tmp/papers.jsonl\n",
        "",
    )
    assert calls[-1] == SearchRequest(
        keywords=("papers",), providers={"arxiv": (SearchEntry(interface="academic"),)}
    )

    response = SuccessResponse("/tmp/model.jsonl")
    assert await invoke(["search", "--question", "  prompt  "]) == (0, "/tmp/model.jsonl\n", "")
    assert calls[-1] == SearchRequest(question="prompt")

    response = SuccessResponse("content")
    assert await invoke(["fetch", " https://EXAMPLE.com/a ", "   "]) == (
        0,
        "content\n",
        "",
    )
    fetch_request = calls[-1]
    assert isinstance(fetch_request, URLFetchRequest)
    assert fetch_request.url == "https://example.com/a"
    assert fetch_request.focus is None

    response = ErrorResponse(ErrorCode.ALL_PROVIDERS_FAILED, "provider failure")
    assert await invoke(["search", "--keywords", "query"]) == (
        1,
        "",
        "provider failure\n",
    )

    protocol_failure = True
    assert await invoke(["search", "--keywords", "query"]) == (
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
        ["search", "--keywords", "query", "--debug"],
        ["search", "--question", "prompt", "--debug"],
        ["fetch", "https://example.com", "--debug"],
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
    from agent_search_gateway import cli, config, doctor
    from agent_search_gateway.daemon import server as daemon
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
    from agent_search_gateway.daemon.socket_probe import SocketProbeResult, SocketState
    from agent_search_gateway.status import StatusObservation, run_status

    paths = RuntimePaths.from_home(tmp_path)
    calls: list[Path] = []

    async def invalid_reader(socket_file: Path) -> StatusObservation:
        calls.append(socket_file)
        return StatusObservation(SocketProbeResult(cast(SocketState, "unsupported")), None)

    async def status_runner(socket_file: Path, *, stdout: TextIO) -> int:
        return await run_status(socket_file, stdout=stdout, status_reader=invalid_reader)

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
