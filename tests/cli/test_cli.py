import asyncio
import json
import os
import shlex
from collections.abc import Iterator, Mapping
from io import StringIO
from pathlib import Path
from typing import Never, TextIO, cast

import httpx
import pytest

from agent_search_gateway import __version__
from agent_search_gateway.cli.commands import main, run_command
from agent_search_gateway.cli.parser import build_parser, request_from_args
from agent_search_gateway.contracts.requests import (
    FetchInstanceOverride,
    FetchOverrides,
    Request,
    SearchEntry,
    SearchRequest,
    ShutdownRequest,
    URLFetchRequest,
)
from agent_search_gateway.contracts.results import ErrorResponse, Response, SuccessResponse
from agent_search_gateway.doctor import DoctorCheck, DoctorReport, DoctorStatus
from agent_search_gateway.errors import ConfigFailure, DaemonUnavailable, ErrorCode, ProtocolFailure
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
        ("doctor", "--verbose"),
        ("doctor", "asg status"),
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
                requests.append(request_from_args(parser.parse_args(argv[1:])))

    url = "https://example.org/"
    assert requests == [
        SearchRequest(
            keywords=("graph neural networks", "molecules"),
            question="How do graph models predict molecular properties?",
        ),
        SearchRequest(
            question="Which studies evaluate retrieval?",
            providers={"tavily": (SearchEntry(instance="deep", extra_body={"max_results": 5}),)},
        ),
        URLFetchRequest(url),
        URLFetchRequest(url, "What is this domain used for?"),
        URLFetchRequest(
            "https://example.org/article",
            options={
                "tavily": FetchOverrides(
                    extra_body={"format": "markdown"},
                    instances={"advanced": FetchInstanceOverride({"format": "text"})},
                )
            },
        ),
    ]
    search = requests[1]
    assert isinstance(search, SearchRequest) and search.providers is not None
    extra = search.providers["tavily"][0].extra_body
    assert extra is not None and type(extra["max_results"]) is int


def test_status_help_explains_instance_selection_and_upgrade(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as caught:
        build_parser().parse_args(["status", "--help"])
    assert caught.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    for phrase in (
        "web or academic",
        "fetch instances",
        "multiple paid calls",
        "protocol, endpoint and model",
        "Agent",
        "enabled = false",
        "restart",
    ):
        assert phrase in help_text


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


@pytest.mark.parametrize("field", ["model", "interface", "protocol", "endpoint"])
async def test_cli_rejects_status_display_fields_before_socket(
    tmp_path: Path, field: str, capsys: pytest.CaptureFixture[str]
) -> None:
    search = ["search", "--question", "q"]
    fetch = ["fetch", "https://example.test/"]
    for command in (search, fetch):
        with pytest.raises(SystemExit) as error:
            build_parser().parse_args([*command, f"--{field}", "private-marker"])
        assert error.value.code == 2
        assert "private-marker" not in capsys.readouterr().err

    display = {field: "private-marker"}
    for argv in (
        [*search, "--providers", json.dumps({"P": [display]})],
        [*fetch, "--options", json.dumps({"P": display})],
        [*fetch, "--options", json.dumps({"P": {"instances": {"page": display}}})],
    ):
        code, stdout, stderr, calls = await _invoke_selector_cli(tmp_path, argv)
        assert (code, stdout, calls) == (1, "", [])
        assert "asg status" in stderr and "private-marker" not in stderr


async def test_cli_search_forwards_terms_question_and_invocations_once(tmp_path: Path) -> None:
    argv = [
        "search",
        "--keywords",
        " GRPO ",
        "DAPO",
        "--question",
        " Compare their evidence ",
        "--providers",
        '{"tavily":[{"instance":"deep","extra_body":{"max_results":8}}],"arxiv":[{"instance":"papers"}],'
        '"main":[{"instance":"small"},{"instance":"large"}]}',
        "--include-others",
    ]
    expected = SearchRequest(
        keywords=("GRPO", "DAPO"),
        question=" Compare their evidence ",
        providers={
            "tavily": (SearchEntry(extra_body={"max_results": 8}, instance="deep"),),
            "arxiv": (SearchEntry(instance="papers"),),
            "main": (
                SearchEntry(instance="small"),
                SearchEntry(instance="large"),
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
        (["--question", " question "], SearchRequest(question=" question ")),
        (
            [
                "--providers",
                '{"semantic_scholar":[{"instance":"papers","extra_body":{"limit":5}}]}',
                "--keywords",
                " topic ",
            ],
            SearchRequest(
                keywords=("topic",),
                providers={
                    "semantic_scholar": (SearchEntry(extra_body={"limit": 5}, instance="papers"),)
                },
            ),
        ),
        (
            [
                "--question",
                " topic ",
                '--providers={"Main":[{"instance":" Model ","extra_body":{"temperature":0.2}}]}',
            ],
            SearchRequest(
                question=" topic ",
                providers={
                    "Main": (SearchEntry(instance=" Model ", extra_body={"temperature": 0.2}),)
                },
            ),
        ),
        (
            [
                "--question",
                "topic",
                '--providers={"Main":[{"instance":"deep","extra_body":{"Main":{"native":true}}}]}',
            ],
            SearchRequest(
                question="topic",
                providers={
                    "Main": (SearchEntry(extra_body={"Main": {"native": True}}, instance="deep"),)
                },
            ),
        ),
        (
            [
                "--keywords",
                "topic",
                "--providers",
                '{"parallel":[{"instance":"deep","extra_body":{"mode":"fast"}}],'
                '"tavily":[{"instance":"deep","extra_body":{"max_results":5}}]}',
            ],
            SearchRequest(
                keywords=("topic",),
                providers={
                    "parallel": (SearchEntry(extra_body={"mode": "fast"}, instance="deep"),),
                    "tavily": (SearchEntry(extra_body={"max_results": 5}, instance="deep"),),
                },
            ),
        ),
        (
            [
                "--keywords",
                "topic",
                '--providers={"parallel":[{"instance":"deep","extra_body":{}}]}',
            ],
            SearchRequest(
                keywords=("topic",),
                providers={"parallel": (SearchEntry(extra_body={}, instance="deep"),)},
            ),
        ),
        (
            [
                "--keywords",
                "topic",
                "--providers",
                '{"parallel":[{"instance":"deep","extra_body":{"settings":{"native":true}}}]}',
            ],
            SearchRequest(
                keywords=("topic",),
                providers={
                    "parallel": (
                        SearchEntry(extra_body={"settings": {"native": True}}, instance="deep"),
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
        "instance",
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


async def test_fetch_override_only_for_one_instance_before_url(tmp_path: Path) -> None:
    options = '{"tavily":{"instances":{"advanced":{"extra_body":{"format":"text"}}}}}'
    url = "https://example.org/article"
    code, _, stderr, calls = await _invoke_selector_cli(
        tmp_path, ["fetch", "--options", options, url, "focus"]
    )
    assert (code, stderr) == (0, "")
    assert calls == [
        URLFetchRequest(
            url,
            "focus",
            {
                "tavily": FetchOverrides(
                    instances={"advanced": FetchInstanceOverride({"format": "text"})}
                )
            },
        )
    ]


async def test_fetch_focus_before_options(tmp_path: Path) -> None:
    assert await _invoke_selector_cli(
        tmp_path,
        [
            "fetch",
            " https://EXAMPLE.com/a ",
            " focus ",
            '--options={"firecrawl":{"extra_body":{"parsers":["pdf"]}}}',
        ],
    ) == (
        0,
        "/tmp/result.jsonl\n",
        "",
        [
            URLFetchRequest(
                "https://example.com/a",
                "focus",
                options={"firecrawl": FetchOverrides({"parsers": ["pdf"]})},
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
        [URLFetchRequest(url, focus, options={"firecrawl": FetchOverrides()})],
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
        r'{"a":[{"instance":"deep","extra_body":{"private-marker":0,"\u0070rivate-marker":1}}]}',
        '{"a":[{"extra_body":{"private-marker":' + "[" * 32 + "]" * 32 + "}}]}",
        r'{"a":[{"instance":"papers","extra_body":{"private-marker":"\ud800"}}]}',
        "null",
        '["private-marker"]',
        '{"a":{"private-marker":1}}',
        '{"a":"private-marker"}',
        '{"a":[{"instance":"deep"}],"private-marker":{}}',
        '{"a":[{"instance":"deep","extra_body":{"private-marker":1e999}}]}',
        '{"a":[{"instance":"deep","private-marker":1}]}',
        '{"a":[{"instance":"deep","extra_body":null}]}',
        '{"a":[{"instance":null}]}',
        '{"a":[{"interface":"web"}]}',
        '{"a":[{"model":"private-marker"}]}',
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
        "null-instance",
        "legacy-interface",
        "legacy-model",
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
    if '"interface":' in raw or '"model":' in raw:
        assert "asg status" in stderr and "instance" in stderr
    assert "private-marker" not in stderr


@pytest.mark.parametrize(
    "raw",
    [
        '["private-marker"]',
        '{"objective":"private-marker"}',
        '{"private-marker":',
        '{"a":{"extra_body":{"private-marker":0,"private-marker":1}}}',
        '{"x":{"instances":{"private-marker":{"extra_body":null}}}}',
        '{"x":{"instances":{"private-marker":{"extra_body":{"limit":NaN}}}}}',
        '{"x":{"format":"private-marker"}}',
    ],
)
async def test_fetch_options_rejected_before_socket(tmp_path: Path, raw: str) -> None:
    code, stdout, stderr, calls = await _invoke_selector_cli(
        tmp_path, ["fetch", "https://example.com", "--options", raw]
    )
    assert (code, stdout, calls) == (1, "", [])
    assert stderr in (
        "Invalid --options JSON\n",
        "Invalid fetch options. Use extra_body or instances with names from 'asg status'.\n",
    )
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
    assert "asg status" in help_text and "exact" in help_text
    assert "protocol, endpoint and model" in help_text
    if command == "fetch":
        assert "--options JSON" in help_text
        assert "instances.<name>.extra_body" in help_text
        assert "native or LLM" in help_text and "provider name" in help_text
        assert "does not select providers" in help_text
        for phrase in (
            "in-flight work",
            "cached content",
            "earlier candidate",
            "priority",
            "instance only",
            "dependency failure",
        ):
            assert phrase in help_text
        assert "--provider" not in help_text
    else:
        for flag in ("--keywords", "--question", "--providers JSON", "--include-others"):
            assert flag in help_text
        assert "--options" not in help_text
        for phrase in (
            "unlisted providers",
            "Missing required input",
            "Repeated entries",
            "retry",
            "Omit instance",
        ):
            assert phrase in help_text
        assert '"interface":' not in help_text and '"model":' not in help_text
        assert "extra charges" in help_text
        assert "case-sensitive" in help_text and "display fields only" in help_text


@pytest.mark.parametrize(
    ("selector", "instance"),
    [
        ("MixedCase", None),
        ("MixedCase", "deep"),
        ("OpenAI_Main", "papers"),
        ("AgY", "fast"),
        ("OpenAI_Main", "  Model-Name  "),
        ("AgY", "  Pinned-Model  "),
        ("OpenAI_Main", "试\n:deep"),
        ("AgY", "new-model"),
    ],
)
async def test_cli_selector_combinations(
    tmp_path: Path, selector: str, instance: str | None
) -> None:
    selection = {selector: [{"instance": instance} if instance is not None else {}]}
    entry = SearchEntry(instance=instance)
    argv = ["search", "--question", "  prompt  ", "--providers", json.dumps(selection)]
    code, stdout, stderr, calls = await _invoke_selector_cli(tmp_path, argv)
    assert (code, stdout, stderr) == (0, "/tmp/result.jsonl\n", "")
    assert calls == [SearchRequest(question="  prompt  ", providers={selector: (entry,)})]


@pytest.mark.parametrize("selector", [None, "main", "helper"])
@pytest.mark.parametrize("blank", ["", "   ", "\t"])
async def test_cli_rejects_blank_selector_before_socket(
    tmp_path: Path, selector: str | None, blank: str
) -> None:
    raw = json.dumps({blank: [{}]} if selector is None else {selector: [{"instance": blank}]})
    assert await _invoke_selector_cli(
        tmp_path, ["search", "--question", "text", "--providers", raw]
    ) == (
        1,
        "",
        "Invalid search providers. Entries accept only instance and extra_body. "
        "Use 'asg status' to choose an instance.\n",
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
            '{"arxiv":[{"instance":"papers"}]}',
        ]
    ) == (
        0,
        "/tmp/papers.jsonl\n",
        "",
    )
    assert calls[-1] == SearchRequest(
        keywords=("papers",), providers={"arxiv": (SearchEntry(instance="papers"),)}
    )

    response = SuccessResponse("/tmp/model.jsonl")
    assert await invoke(["search", "--question", "  prompt  "]) == (0, "/tmp/model.jsonl\n", "")
    assert calls[-1] == SearchRequest(question="  prompt  ")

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
    from agent_search_gateway import config
    from agent_search_gateway.cli import commands as cli
    from agent_search_gateway.daemon import server as daemon
    from agent_search_gateway.doctor import checks as doctor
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

    monkeypatch.setattr(cli, "request_from_args", forbidden)
    for module in (config, daemon):
        monkeypatch.setattr(module, "load_toml", forbidden)
        monkeypatch.setattr(module, "resolve_config", forbidden)
    monkeypatch.setattr(doctor, "load_toml", forbidden)
    monkeypatch.setattr(doctor, "collect_config", forbidden)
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
    from agent_search_gateway.cli.commands import run_status
    from agent_search_gateway.daemon.socket_probe import SocketProbeResult, SocketState
    from agent_search_gateway.daemon.status import StatusObservation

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


def test_verbose_is_scoped_to_doctor() -> None:
    parser = build_parser()
    assert parser.parse_args(["doctor"]).verbose is False
    assert parser.parse_args(["doctor", "--verbose"]).verbose is True
    for argv in (
        ["start"],
        ["stop"],
        ["status"],
        ["search", "--keywords", "query"],
        ["fetch", "https://example.com"],
    ):
        with pytest.raises(SystemExit) as caught:
            parser.parse_args([*argv, "--verbose"])
        assert caught.value.code == 2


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
        parser.parse_args(["doctor", "--verbose"]),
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
        "[info] 1 check failed\n"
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
    assert stdout.getvalue() == "[ok] all checks passed\n"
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


async def test_help_example_selects_exactly_one_advertised_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_search_gateway.daemon.protocol import encode_request, encode_response

    monkeypatch.setenv("COLUMNS", "38")
    parser = build_parser()
    examples = {}
    for command, flag in (("search", "--providers"), ("fetch", "--options")):
        with pytest.raises(SystemExit) as caught:
            parser.parse_args([command, "--help"])
        assert caught.value.code == 0
        output = capsys.readouterr()
        assert output.err == ""
        lines = [line for line in output.out.splitlines() if line.strip().startswith("asg ")]
        [argv] = [shlex.split(line) for line in lines if flag in line]
        assert argv[:2] == ["asg", command]
        examples[command] = argv[1:]
    assert '"instance":"deep"' in examples["search"][-1]
    assert '"advanced"' in examples["fetch"][-1]

    name = '试\n"\x1b[2J'
    inventory = {
        "running": True,
        "providers": {
            "tavily": {
                "type": "native",
                "instances": {
                    "fast": {"interface": "web", "endpoint": "search"},
                    "deep": {"interface": "web", "endpoint": "search"},
                    "advanced": {"interface": "fetch", "endpoint": "extract"},
                },
            },
            name: {
                "type": "llm",
                "instances": {
                    name: {
                        "interface": "academic",
                        "protocol": "openai",
                        "endpoint": "responses",
                        "model": name,
                    }
                },
            },
        },
    }
    received = []

    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        received.append(json.loads(await reader.readline()))
        writer.write(encode_response(SuccessResponse(json.dumps(inventory))))
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    paths = RuntimePaths(tmp_path / "config", tmp_path / "gateway.sock", tmp_path / "results")
    stdout, stderr = StringIO(), StringIO()
    async with await asyncio.start_unix_server(respond, path=paths.socket_file):
        code = await run_command(parser.parse_args(["status"]), paths, stdout=stdout, stderr=stderr)
    assert (code, stderr.getvalue(), received) == (0, "", [{"type": "status"}])
    status = stdout.getvalue()
    assert status.isascii() and "\x1b" not in status
    assert status.count(json.dumps(name)) == 3
    assert f'protocol="openai" endpoint="responses" model={json.dumps(name)}' in status
    assert [line for line in status.splitlines() if 'provider="tavily"' in line] == [
        '  provider="tavily" type=native instance="fast" interface=web endpoint="search"',
        '  provider="tavily" type=native instance="deep" interface=web endpoint="search"',
        '  provider="tavily" type=native instance="advanced" interface=fetch endpoint="extract"',
    ]
    for command, expected in (
        (
            "search",
            {
                "type": "search",
                "question": "Which studies evaluate retrieval?",
                "providers": {"tavily": [{"instance": "deep", "extra_body": {"max_results": 5}}]},
            },
        ),
        (
            "fetch",
            {
                "type": "fetch",
                "url": "https://example.org/article",
                "focus": None,
                "options": {
                    "tavily": {
                        "extra_body": {"format": "markdown"},
                        "instances": {"advanced": {"extra_body": {"format": "text"}}},
                    }
                },
            },
        ),
    ):
        request = request_from_args(parser.parse_args(examples[command]))
        assert json.loads(encode_request(request)) == expected


@pytest.mark.parametrize(
    ("argv", "response", "diagnostic"),
    [
        (["search", "--question", "q"], "relative/private-marker", "Invalid daemon response"),
        (["search", "--question", "q"], "/result\nprivate-marker", "Invalid daemon response"),
        (["search", "--question", "q"], "/result\x00private-marker", "Invalid daemon response"),
        (["search", "--question", "q", "--providers", '{"x":[{}]}'], None, "asg status"),
        (["fetch", "https://example.org", "--options", '{"x":{}}'], None, "asg status"),
    ],
)
async def test_invalid_success_or_unknown_target_has_no_output(
    tmp_path: Path, argv: list[str], response: str | None, diagnostic: str
) -> None:
    async def client(path: Path, request: Request) -> Response:
        if response is None:
            return ErrorResponse(ErrorCode.BAD_REQUEST, "Invalid provider options")
        return SuccessResponse(response)

    stdout, stderr = StringIO(), StringIO()
    code = await run_command(
        build_parser().parse_args(argv),
        RuntimePaths.from_home(tmp_path),
        client=client,
        stdout=stdout,
        stderr=stderr,
    )
    assert (code, stdout.getvalue()) == (1, "")
    assert diagnostic in stderr.getvalue()
    assert "private-marker" not in stderr.getvalue()


@pytest.mark.parametrize("argv", [["search", "--question", "q"], ["fetch", "https://example.org"]])
async def test_cli_reports_connection_error_without_private_details(
    tmp_path: Path, argv: list[str]
) -> None:
    async def client(path: Path, request: Request) -> Response:
        raise ConnectionResetError("private-marker")

    stdout, stderr = StringIO(), StringIO()
    code = await run_command(
        build_parser().parse_args(argv),
        RuntimePaths.from_home(tmp_path),
        client=client,
        stdout=stdout,
        stderr=stderr,
    )
    assert (code, stdout.getvalue(), stderr.getvalue()) == (
        1,
        "",
        "Unable to communicate with the daemon.\n",
    )
