"""Offline CLI -> Unix socket -> Runtime -> executable Agent acceptance."""

import asyncio
import json
import tomllib
from collections import Counter
from collections.abc import Mapping, Sequence
from contextlib import aclosing
from io import StringIO
from pathlib import Path
from time import monotonic

import httpx
import pytest

from agent_search_gateway.cli.commands import run_command
from agent_search_gateway.cli.parser import build_parser
from agent_search_gateway.config import load_toml, resolve_config
from agent_search_gateway.contracts import requests
from agent_search_gateway.contracts.execution import AgentInvocation, ChatMessage
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest
from agent_search_gateway.contracts.results import PaperSearchHit, SearchRecord
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.errors import InputFailure, ParserFailure
from agent_search_gateway.providers.agent.runner import AntigravityRunner
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime import Runtime, build_bindings
from agent_search_gateway.search.execution import run_generated
from agent_search_gateway.search.plan import AgentCall, prepare_plan
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.url_normalization import normalize_url
from tests.acceptance.test_gateway_workflows import _running_daemon
from tests.runtime.conftest import configured_capacity
from tests.support.acceptance import build_acceptance_runtime
from tests.support.agent_cli import write_fake_cli
from tests.support.agent_search import VALID_BLOCK, agent_orchestrator, web_markdown
from tests.support.http import recording_response_transport
from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML
from tests.support.unified_search import CALLS, PAPER, UNION, cli, frame, unified_gateway


async def test_antigravity_uses_the_selected_search_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    evidence = tmp_path / "calls.jsonl"
    command = write_fake_cli(
        tmp_path,
        f"""
        with Path({str(evidence)!r}).open("a") as output:
            print(json.dumps(sys.argv[1:]), file=output)
        paper = "## Paper" in sys.argv[2]
        if "wrong grammar" in sys.argv[2]:
            paper = not paper
        answer = {VALID_BLOCK!r} if paper else {web_markdown()!r}
        print(json.dumps({{"status": "SUCCESS", "response": answer}}))
        """,
    )
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    data["providers"]["antigravity"] = {
        "credentials": [{"command": str(command)}],
        "instances": [
            {"name": "web", "enabled": True, "interface": "academic", "model": "same"},
            {"interface": "web", "name": "academic", "enabled": True, "model": "same"},
            {"interface": "web", "name": "other", "enabled": True, "model": "same"},
            {"interface": "web", "name": "unpinned", "enabled": True},
        ],
    }
    config = resolve_config(data, builtin_definitions(), {"POST_KEY": "synthetic"})
    transport, sent = recording_response_transport(500, b"")

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport)

    async with aclosing(await build_bindings(config, http_client_factory=factory)) as views:
        skipped = prepare_plan(requests.SearchRequest(keywords=("K",)), views.search_view)
        assert not skipped.calls
        assert [item.key.instance for item in skipped.skipped] == [
            "academic",
            "other",
            "unpinned",
            "web",
        ]
        for body in ({}, {"model": "other"}, {"temperature": 0}):
            entry = requests.SearchEntry("web", dict(body))
            with pytest.raises(InputFailure, match="Invalid provider options"):
                prepare_plan(
                    requests.SearchRequest(keywords=("K",), providers={"antigravity": (entry,)}),
                    views.search_view,
                )
        assert not evidence.exists()

        def select(name: str, question: str) -> AgentCall:
            request = requests.SearchRequest(
                question=question, providers={"antigravity": (requests.SearchEntry(name),)}
            )
            (call,) = prepare_plan(request, views.search_view).require_calls()
            assert isinstance(call, AgentCall) and call.key.instance == name
            return call

        for count, name in enumerate(("web", "academic"), 1):
            with pytest.raises(ParserFailure):
                await run_generated(select(name, "wrong grammar"))
            assert len(evidence.read_text().splitlines()) == count

        question = "  Which studies?  "
        for count, name in enumerate(("web", "academic", "other", "unpinned"), 3):
            (record,) = await run_generated(select(name, question))
            calls = evidence.read_text().splitlines()
            assert len(calls) == count
            args = json.loads(calls[-1])
            assert args[0] == "-p" and args[1].endswith("[USER]\n" + question)
            assert args[6:] == ([] if name == "unpinned" else ["--model", "same"])
            if name == "web":
                assert "## Paper" in args[1] and "## Result" not in args[1]
                assert isinstance(record, PaperSearchHit)
                assert record.source == "agent:antigravity"
            else:
                assert "## Result" in args[1] and "## Paper" not in args[1]
                assert record == SearchRecord(
                    normalize_url("https://example.test/web"), "Agent result"
                )
    assert not sent


_OPENALEX_ROW = {
    "type": "paper",
    "title": "Shared Paper",
    "authors": [],
    "abstract": "Paper abstract",
    "identifiers": {
        "doi": "",
        "arxiv_id": "",
        "semantic_scholar_id": "",
        "openalex_id": "W123456",
        "dblp_key": "",
        "core_id": "",
    },
    "published_date": None,
    "updated_date": None,
    "url": "https://example.test/paper",
    "pdf_url": "https://example.test/metadata.pdf",
    "venue": "",
    "topics": [],
    "citation_counts": {},
    "is_open_access": None,
    "oa_status": "",
    "license": "",
    "sources": ["openalex"],
}


def assert_results(path: Path, *rows: Mapping[str, object]) -> None:
    assert path.name.startswith("search-") and path.suffix == ".jsonl"
    assert len(path.stem.removeprefix("search-")) == 8
    expected = "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in rows)
    assert path.read_bytes() == expected.encode()


def assert_fetch_calls(calls: list[httpx.Request], url: str, content: str) -> None:
    extract, judge, safety = calls
    assert extract.url.host == "fetch.example.test"
    assert json.loads(extract.content) == {"url": url}
    for call in (judge, safety):
        assert call.url.host == "llm.example.test"
        assert json.loads(call.content)["model"] == "fetch-model"
    assert [json.loads(call.content)["messages"][-1]["content"] for call in (judge, safety)] == [
        f"Candidate content:\n{content}",
        f"Final content:\n{content}",
    ]


async def build_agent_acceptance(
    directory: Path,
    model: str | None = None,
    *,
    allow_pin: bool = True,
    additional: Sequence[str] = (),
) -> tuple[RuntimePaths, Runtime, Path, list[httpx.Request]]:
    paths = RuntimePaths(
        directory / "config.toml", directory / "gateway.sock", directory / "results"
    )
    evidence = directory / "calls.jsonl"
    command = write_fake_cli(
        directory,
        f"""
        argv = sys.argv[1:]
        if not {allow_pin!r} and "--model" in argv:
            sys.exit(12)
        model = argv[argv.index("--model") + 1] if "--model" in argv else "harness-default"
        paper = "## Paper" in argv[1]
        query = argv[1].split("[USER]\\n", 1)[1]
        with Path({str(evidence)!r}).open("a") as target:
            target.write(json.dumps({{"alias": "antigravity", "model": model, "pid": os.getpid(),
                "prompt_bytes": len(argv[1].encode()), "has_tail": query.endswith("END"),
                "clipped": "[... truncated ...]" in query,
                "dropped_middle": "DroppedMiddle" not in query,
                "branch": "paper" if paper else "web"}}) + "\\n")
        if query == "failure":
            sys.exit(3)
        if query.startswith("EMPTY"):
            response = {web_markdown(abstract="")!r}
        else:
            response = {web_markdown()!r}.replace("Agent result", model)
        print(json.dumps({{"status": "SUCCESS", "response": response}}))
    """,
        name="agy-antigravity",
    )
    agent_block = (
        "[[providers.antigravity.credentials]]\n"
        f"command = {json.dumps(str(command))}\n"
        "max_concurrency = 2\ntimeout_seconds = 5\n"
        '[[providers.antigravity.instances]]\nname = "web"\ninterface = "web"\nenabled = true\n'
        + ("" if model is None else "model = " + json.dumps(model) + "\n")
    )
    for name in additional:
        agent_block += (
            "[[providers.antigravity.instances]]\ninterface = 'web'\n"
            f"name = {json.dumps(name)}\nmodel = {json.dumps(name)}\nenabled = true\n"
        )
    config = (
        """
[providers.jina]
[[providers.jina.instances]]
name = "reader"
interface = "fetch"
endpoint = "reader"
enabled = true
[[providers.jina.credentials]]
api_url = "https://fetch.example.test"

[providers.openalex]
[[providers.openalex.instances]]
name = "works"
interface = "academic"
endpoint = "works"
enabled = true
[[providers.openalex.credentials]]
api_url = "https://academic.example.test"
api_key_env = "ENV_A"

[providers.fetch]
type = "llm"
[[providers.fetch.credentials]]
api_url = "https://llm.example.test"
api_key_env = "ENV_D"

[[providers.fetch.instances]]
protocol = "openai"
endpoint = "chat_completions"
name = "web"
interface = "web"
enabled = true
model = "lookup"

[[providers.fetch.instances]]
protocol = "openai"
endpoint = "chat_completions"
name = "processor"
interface = "processing"
enabled = true
model = "fetch-model"

[[fetch_llm.providers]]
provider = "fetch"
instance = "processor"

[retry]
max_attempts = 1
"""
        + agent_block
    )
    paths.config_file.write_text(config)
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.host == "academic.example.test":
            if request.url.params["search"] in {"partial", "failure"}:
                return httpx.Response(200, json={"results": "invalid"})
            paper = {
                "id": "https://openalex.org/W123456",
                "title": "Shared Paper",
                "abstract_inverted_index": {"abstract": [1], "Paper": [0]},
                "primary_location": {
                    "landing_page_url": "https://example.test/paper",
                    "pdf_url": "https://example.test/metadata.pdf",
                },
            }
            return httpx.Response(200, json={"results": [paper]})
        if request.url.host == "fetch.example.test":
            target = json.loads(request.content)["url"]
            if target == "https://example.test/metadata.pdf":
                return httpx.Response(200, text="Readable body extracted from the PDF")
            return httpx.Response(200, text="Full fetched article")
        assert request.url.host == "llm.example.test"
        payload = json.loads(request.content)
        if payload["model"] == "lookup":
            query = payload["messages"][1]["content"]
            assert "## Paper" not in payload["messages"][0]["content"]
            output = web_markdown(abstract="") if query.startswith("EMPTY") else web_markdown()
            return httpx.Response(200, json={"choices": [{"message": {"content": output}}]})
        assert payload["model"] == "fetch-model"
        content = (
            json.dumps({"ok": True})
            if payload["messages"][0]["content"].startswith("Decide ")
            else "Focused fetched article"
        )
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    runtime = await Runtime.build(
        resolve_config(
            load_toml(paths.config_file),
            builtin_definitions(),
            {"ENV_D": "offline-llm", "ENV_A": "offline-academic"},
        ),
        paths,
        http_client_factory=lambda **kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(handler), **kwargs
        ),
    )
    return paths, runtime, evidence, calls


async def invoke(paths: RuntimePaths, argv: list[str]) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    code = await run_command(build_parser().parse_args(argv), paths, stdout=stdout, stderr=stderr)
    return code, stdout.getvalue(), stderr.getvalue()


async def _named_agent_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[RuntimePaths, Runtime, Path]:
    from tests.support.http import llm_text_response

    monkeypatch.setenv("AGENT_TEST_ENV", "passed")
    paths = RuntimePaths(tmp_path / "config.toml", tmp_path / "gateway.sock", tmp_path / "results")
    evidence = tmp_path / "launches.jsonl"
    command = write_fake_cli(
        tmp_path,
        f"""
        with Path({str(evidence)!r}).open("a") as output:
            print(json.dumps(sys.argv[1:]), file=output)
        assert os.environ["AGENT_TEST_ENV"] == "passed"
        if "## Content" in sys.argv[2]:
            answer = "## Content\\nDefault reader"
        else:
            answer = {web_markdown()!r}.replace("Agent result", sys.argv[-1])
        print(json.dumps({{"status": "SUCCESS", "response": answer}}))
        """,
    )
    paths.config_file.write_text(
        PROCESSOR_TOML
        + PUBLIC_POOL_TOML
        + f"""
        [input_limits]
        agent_prompt_bytes = 512
        [providers.antigravity]
        instances = [
            {{name = "off", interface = "web", enabled = false, model = "disabled"}},
            {{name = "other", interface = "web", model = "unused"}},
            {{name = "Quick", interface = "web", model = "Model A"}},
            {{name = "fallback", interface = "fetch", model = "backup"}},
            {{name = "Reader", interface = "fetch"}},
        ]
        [[providers.antigravity.credentials]]
        command = {json.dumps(str(command))}
        pass_env = ["AGENT_TEST_ENV"]
        max_concurrency = 1
        timeout_seconds = 5
        [[fetch.order]]
        provider = "antigravity"
        instance = "Reader"
        """
    )

    def decision(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "post.test"
        return llm_text_response(request, '{"ok":true}')

    runtime = await Runtime.build(
        resolve_config(
            load_toml(paths.config_file), builtin_definitions(), {"POST_KEY": "offline"}
        ),
        paths,
        http_client_factory=lambda **kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(decision), **kwargs
        ),
    )
    return paths, runtime, evidence


async def test_named_agent_only_spawns_selected_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, runtime, evidence = await _named_agent_runtime(tmp_path, monkeypatch)
    async with _running_daemon(ForegroundDaemon(paths, runtime_factory=lambda: runtime)):
        code, status, err = await invoke(paths, ["status"])
        assert code == 0 and not err
        prefix = '  provider="antigravity" type=agent instance='
        rows = [
            line.removeprefix(prefix) for line in status.splitlines() if line.startswith(prefix)
        ]
        assert rows == [
            '"other" interface=web model="unused"',
            '"Quick" interface=web model="Model A"',
            '"fallback" interface=fetch model="backup"',
            '"Reader" interface=fetch',
        ]
        assert not evidence.exists()
        url = "https://example.test/web"
        selected = '{"antigravity":[{"instance":"Quick"}]}'
        query = "界" * 300 + "🙂" * 100
        code, out, err = await invoke(
            paths, ["search", "--question", query, "--providers", selected]
        )
        assert code == 0 and not err
        assert_results(Path(out.strip()), {"type": "web", "url": url, "abstract": "Model A"})
        search = json.loads(evidence.read_text())
        flags = ["--output-format", "json", "--print-timeout", "5s"]
        assert search[0] == "-p" and len(search[1].encode()) <= 512
        system, sent = search[1].split("\n\n[USER]\n")
        assert "## Result" in system
        head, tail = sent.split("[... truncated ...]")
        assert head and tail and set(head) == {"界"} and set(tail) == {"🙂"}
        assert search[2:] == [*flags, "--model", "Model A"]

        assert await invoke(paths, ["fetch", url]) == (0, "Default reader\n", "")
        first, fetch = map(json.loads, evidence.read_text().splitlines())
        assert first == search
        assert fetch[0] == "-p" and fetch[1].endswith("[USER]\n" + url)
        assert fetch[2:] == flags


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(
            ["search", "--question", "q", "--providers", '{"antigravity":[{"instance":"off"}]}'],
            id="disabled",
        ),
        pytest.param(
            [
                "search",
                "--question",
                "q",
                "--providers",
                '{"antigravity":[{"instance":"Quick"},{"instance":"other","extra_body":{}}]}',
            ],
            id="invalid-last-search-entry",
        ),
        pytest.param(
            [
                "fetch",
                "https://example.test/web",
                "--options",
                '{"antigravity":{"instances":{"Reader":{"extra_body":{}}}}}',
            ],
            id="invalid-fetch-options",
        ),
    ],
)
async def test_invalid_named_agent_selection_never_spawns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    paths, runtime, evidence = await _named_agent_runtime(tmp_path, monkeypatch)
    async with _running_daemon(ForegroundDaemon(paths, runtime_factory=lambda: runtime)):
        code, out, err = await invoke(paths, argv)
        assert code == 1 and not out and "asg status" in err
        assert not evidence.exists()


async def test_named_agent_never_truncates_a_required_fetch_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_search_gateway.credentials.rate_limit import SelectionBudget
    from agent_search_gateway.errors import ExecutionFailure

    _, runtime, evidence = await _named_agent_runtime(tmp_path, monkeypatch)
    async with aclosing(runtime):
        bound = runtime.bindings.fetch_view[InstanceKey("antigravity", "Reader")]
        provider = bound.fetch_provider()
        ticket = await provider.try_reserve_fetch()
        assert ticket is not None
        url = normalize_url("https://example.test/PRIVATE/" + "a" * 400)
        assert len(url.encode()) < 512
        with pytest.raises(ExecutionFailure) as caught:
            await provider.fetch_reserved(url, ticket, SelectionBudget(1))
        assert caught.value.reason == "input_budget_unfit"
        assert "PRIVATE" not in repr(caught.value) + repr(vars(caught.value))
        assert not evidence.exists()
        assert isinstance(bound.target, AntigravityRunner)
        gate = configured_capacity(bound.target)
        assert gate.max_observed_in_use == 1 and gate.in_use == 0


async def test_agent_cli_receives_response_after_old_socket_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise real socket timers without spending twenty minutes waiting."""
    paths = RuntimePaths(tmp_path / "config.toml", tmp_path / "gateway.sock", tmp_path / "results")
    runtime = build_acceptance_runtime(paths)
    loop = asyncio.get_running_loop()
    real_time = loop.time
    clock_offset = 0.0
    runner_done = asyncio.Event()

    async def runner(model: str | None, messages: Sequence[ChatMessage]) -> str:
        nonlocal clock_offset
        assert model is None and messages
        clock_offset = 1201.0
        # Let the old socket timeout callback run before producing a response.
        await asyncio.sleep(0.001)
        runner_done.set()
        return web_markdown()

    runtime.search_orchestrator = agent_orchestrator(
        paths.results_dir, [AgentInvocation("a")], {"a": runner}
    )

    async def exercise() -> tuple[int, str, str]:
        outcome = await invoke(
            paths, ["search", "--question", "q", "--providers", '{"a":[{"instance":"web"}]}']
        )
        await runner_done.wait()
        return outcome

    async def watchdog() -> None:
        deadline = monotonic() + 2
        while monotonic() < deadline:
            await asyncio.sleep(0.01)
        pytest.fail("Agent CLI did not finish within the real-time watchdog")

    async with _running_daemon(ForegroundDaemon(paths, runtime_factory=lambda: runtime)):
        with monkeypatch.context() as clock_patch:
            clock_patch.setattr(loop, "time", lambda: real_time() + clock_offset)
            cli_task = asyncio.create_task(exercise())
            guard = asyncio.create_task(watchdog())
            try:
                done, _ = await asyncio.wait((cli_task, guard), return_when=asyncio.FIRST_COMPLETED)
                if guard in done:
                    await guard
                code, out, err = await cli_task
            finally:
                cli_task.cancel()
                guard.cancel()
                await asyncio.gather(cli_task, guard, return_exceptions=True)

    assert clock_offset == 1201.0
    assert code == 0, err
    assert err == ""
    path = Path(out.strip())
    assert path.is_absolute() and out == f"{path}\n"
    assert path.parent == paths.results_dir
    assert_results(
        path, {"type": "web", "url": "https://example.test/web", "abstract": "Agent result"}
    )


@pytest.mark.parametrize(
    "providers",
    [
        pytest.param({"antigravity": [{"instance": "web"}]}, id="agent"),
        pytest.param({"openalex": [{"instance": "works"}]}, id="academic"),
        pytest.param(
            {"antigravity": [{"instance": "web"}], "openalex": [{"instance": "works"}]},
            id="mixed",
        ),
    ],
)
async def test_agent_cli_socket_to_fake_cli_and_followup_fetch(
    tmp_path: Path, providers: dict[str, list[dict[str, str]]]
) -> None:
    paths, runtime, evidence, http_calls = await build_agent_acceptance(tmp_path, allow_pin=False)
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
    async with _running_daemon(daemon):
        code, out, err = await invoke(
            paths, ["search", "--question", "q", "--providers", json.dumps(providers)]
        )
        assert code == 0 and err == "", err
        path = Path(out.strip())
        assert path.is_absolute() and out == str(path) + "\n"
        assert path.parent == paths.results_dir
        expected: list[Mapping[str, object]] = []
        if "antigravity" in providers:
            expected.append(
                {"type": "web", "url": "https://example.test/web", "abstract": "harness-default"}
            )
            observation = json.loads(evidence.read_text())
            assert (
                observation["alias"] == "antigravity" and observation["model"] == "harness-default"
            )
            assert observation["branch"] == "web"
        else:
            assert not evidence.exists()
        if "openalex" in providers:
            expected.append(_OPENALEX_ROW)
            (academic,) = http_calls
            assert academic.url.host == "academic.example.test"
            assert academic.url.path == "/works" and academic.url.params["search"] == "q"
        else:
            assert not http_calls
        assert_results(path, *expected)
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        for row in rows:
            landing = runtime.store.get(normalize_url(row["url"]))
            assert landing is not None and landing.abstract == row["abstract"]
            if "pdf_url" in row:
                assert row["pdf_url"] == "https://example.test/metadata.pdf"
                assert runtime.store.get(normalize_url(row["pdf_url"])) is None
            before = len(http_calls)
            assert await invoke(paths, ["fetch", row["url"]]) == (
                0,
                "Full fetched article\n",
                "",
            )
            assert_fetch_calls(http_calls[before:], row["url"], "Full fetched article")
        before = len(http_calls)
        assert await invoke(paths, ["fetch", rows[0]["url"], "focus"]) == (
            0,
            "Focused fetched article\n",
            "",
        )
        (summary,) = http_calls[before:]
        assert summary.url.host == "llm.example.test"
        assert json.loads(summary.content)["model"] == "fetch-model"
        if "openalex" in providers:
            pdf_url = rows[-1]["pdf_url"]
            before = len(http_calls)
            assert await invoke(paths, ["fetch", pdf_url]) == (
                0,
                "Readable body extracted from the PDF\n",
                "",
            )
            assert_fetch_calls(http_calls[before:], pdf_url, "Readable body extracted from the PDF")
        runner = runtime.bindings.search_view[InstanceKey("antigravity", "web")].target
        assert isinstance(runner, AntigravityRunner)
        assert configured_capacity(runner).in_use == 0
    assert not paths.socket_file.exists()


@pytest.mark.parametrize("kind", ["llm", "agent"])
@pytest.mark.parametrize(
    "mixed, empty",
    [(False, False), (True, False), (False, True)],
    ids=["web", "mixed", "empty"],
)
async def test_large_search_preserves_selected_schema_and_empty_success(
    tmp_path: Path, kind: str, mixed: bool, empty: bool
) -> None:
    paths, runtime, evidence, calls = await build_agent_acceptance(tmp_path, "selected")
    cap, provider, model = (
        (131072, "fetch", "lookup") if kind == "llm" else (98304, "antigravity", "selected")
    )
    query = (
        ("EMPTY" if empty else "LOOKUP") + "x" * cap + "DroppedMiddle" + "y" * (cap // 3) + "END"
    )
    providers = {provider: [{"instance": "web"}]}
    if mixed:
        providers["openalex"] = [{"instance": "works"}]
    async with _running_daemon(ForegroundDaemon(paths, runtime_factory=lambda: runtime)):
        code, out, err = await invoke(
            paths,
            [
                "search",
                "--question",
                query,
                "--keywords",
                "topic",
                "--providers",
                json.dumps(providers),
            ],
        )
        assert code == 0 and err == "", err
        path = Path(out.strip())
        if empty:
            assert_results(path)
        else:
            abstract = "Agent result" if kind == "llm" else "selected"
            web = {"type": "web", "url": "https://example.test/web", "abstract": abstract}
            assert_results(path, web, *([_OPENALEX_ROW] if mixed else []))
    academic = [call for call in calls if call.url.host == "academic.example.test"]
    assert [call.url.params["search"] for call in academic] == (["topic"] if mixed else [])
    if kind == "agent":
        assert calls == academic
        observed = json.loads(evidence.read_text())
        assert observed["alias"] == provider and observed["model"] == model
        assert observed["branch"] == "web" and observed["prompt_bytes"] <= cap
        assert observed["clipped"] and observed["has_tail"] and observed["dropped_middle"]
    else:
        assert not evidence.exists()
        (request,) = [call for call in calls if call.url.host != "academic.example.test"]
        assert request.url.host == "llm.example.test"
        assert len(request.content) <= cap and b"DroppedMiddle" not in request.content
        payload = json.loads(request.content)
        assert payload["model"] == model
        retained = payload["messages"][1]["content"]
        assert "[... truncated ...]" in retained and retained.endswith("END")


async def test_cancel_large_agent_search_workflow_reaps_process_and_releases_quota(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_search_gateway.providers.agent import antigravity_cli
    from tests.doctor._support import environment_name, write_instance_config
    from tests.providers.agent.test_antigravity_lifecycle import assert_clean, hanging_cli
    from tests.support.agent_cli import force_cleanup, wait_for_json

    command, ready = hanging_cli(
        tmp_path, ignore_term=True, model_reply=("pin", web_markdown(abstract="Recovered"))
    )
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    raw = load_toml(paths.config_file)
    providers = raw["providers"]
    assert isinstance(providers, dict)
    providers["antigravity"] = {
        "credentials": [{"command": str(command), "max_concurrency": 1}],
        "instances": [
            {"interface": "web", "enabled": True, "name": "web"},
            {"interface": "web", "name": "retry", "model": "pin"},
        ],
    }

    def unexpected_http(request: httpx.Request) -> httpx.Response:
        raise AssertionError("Agent search must use its CLI")

    runtime = await Runtime.build(
        resolve_config(raw, builtin_definitions(), {environment_name(): "offline"}),
        paths,
        http_client_factory=lambda **kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(unexpected_http), **kwargs
        ),
    )
    monkeypatch.setattr(antigravity_cli, "_TERMINATE_GRACE_SECONDS", 0.05)
    state: dict[str, object] = {}
    task = asyncio.create_task(
        runtime.search_orchestrator.search(
            SearchRequest(
                question="x" * 100000, providers={"antigravity": (SearchEntry(instance="web"),)}
            ),
            request_id="abcd1234",
        )
    )
    try:
        state = await wait_for_json(ready)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        runner = runtime.bindings.search_view[InstanceKey("antigravity", "web")].target
        assert isinstance(runner, AntigravityRunner)
        gate = configured_capacity(runner)
        assert_clean(state, gate)
        assert not list(paths.results_dir.glob("*.jsonl"))

        assert runtime.bindings.search_view[InstanceKey("antigravity", "retry")].target is runner
        async with asyncio.timeout(2):
            result = await runtime.search_orchestrator.search(
                SearchRequest(question="again", providers={"antigravity": (SearchEntry("retry"),)}),
                request_id="abcd1235",
            )
        assert_results(
            Path(result),
            {"type": "web", "url": "https://example.test/web", "abstract": "Recovered"},
        )
        assert gate.in_use == 0 and gate.max_observed_in_use == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if state:
            force_cleanup(state)
        await runtime.aclose()


@pytest.mark.parametrize(
    "argv",
    [
        ["agent-search", "q"],
        ["search", "--question", "q", "--model", "harness-default"],
        ["search", "--question", "q", "--scope", "paper"],
    ],
)
async def test_retired_agent_arguments_start_no_process(
    tmp_path: Path, argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    paths, runtime, evidence, calls = await build_agent_acceptance(tmp_path, allow_pin=False)
    async with _running_daemon(ForegroundDaemon(paths, runtime_factory=lambda: runtime)):
        with pytest.raises(SystemExit) as caught:
            await invoke(paths, argv)
        assert caught.value.code == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.endswith("error: Invalid arguments. See --help for usage.\n")
        assert "harness-default" not in captured.err
        assert not evidence.exists() and not calls and not list(paths.results_dir.iterdir())


async def test_agent_pinned_selection_duplicate_entries_and_followup_are_independent(
    tmp_path: Path,
) -> None:
    paths, runtime, evidence, calls = await build_agent_acceptance(
        tmp_path, additional=("m1", "m2")
    )
    base = ["search", "--question", "q", "--providers"]
    repeated = [{"instance": "web"}, {"instance": "web"}, {"instance": "m1"}]
    async with _running_daemon(ForegroundDaemon(paths, runtime_factory=lambda: runtime)):
        first = await invoke(paths, [*base, '{"antigravity":[{"instance":"m2"}]}'])
        assert first[0] == 0 and first[2] == ""
        observations = [json.loads(line) for line in evidence.read_text().splitlines()]
        assert [(r["alias"], r["model"]) for r in observations] == [("antigravity", "m2")]
        assert_results(
            Path(first[1].strip()),
            {"type": "web", "url": "https://example.test/web", "abstract": "m2"},
        )
        outcomes = await asyncio.gather(
            invoke(paths, [*base, json.dumps({"antigravity": repeated})]),
            invoke(paths, [*base, '{"antigravity":[{"instance":"m2"}]}']),
        )
        assert all(code == 0 and err == "" for code, _, err in outcomes)
        both = json.dumps({"antigravity": [*repeated, {"instance": "m2"}]})
        assert (await invoke(paths, [*base, both]))[0] == 0
        observations = [json.loads(line) for line in evidence.read_text().splitlines()]
        assert len(observations) == len({r["pid"] for r in observations}) == 9
        assert Counter((r["alias"], r["model"]) for r in observations) == {
            ("antigravity", "harness-default"): 4,
            ("antigravity", "m1"): 2,
            ("antigravity", "m2"): 3,
        }
        assert all(r["branch"] == "web" for r in observations)
        assert not calls

        code, _, err = await invoke(
            paths,
            [
                "search",
                "--question",
                "q",
                "--include-others",
                "--providers",
                '{"antigravity":[{"instance":"web"},{"instance":"m2"}]}',
            ],
        )
        assert code == 0 and err == "", err
        later = [json.loads(line) for line in evidence.read_text().splitlines()[9:]]
        assert sorted((r["alias"], r["model"]) for r in later) == [
            ("antigravity", "harness-default"),
            ("antigravity", "m2"),
        ]
        assert sorted(call.url.host for call in calls) == [
            "academic.example.test",
            "llm.example.test",
        ]
        (llm,) = [call for call in calls if call.url.host == "llm.example.test"]
        assert json.loads(llm.content)["model"] == "lookup"

        calls.clear()
        code, _, err = await invoke(paths, ["search", "--question", "q"])
        assert code == 0 and err == "", err
        defaults = [json.loads(line) for line in evidence.read_text().splitlines()[11:]]
        assert sorted((item["alias"], item["model"]) for item in defaults) == [
            ("antigravity", "harness-default"),
            ("antigravity", "m1"),
            ("antigravity", "m2"),
        ]
        assert sorted(call.url.host for call in calls) == [
            "academic.example.test",
            "llm.example.test",
        ]


async def test_agent_partial_success_and_all_failure_write_only_valid_results(
    tmp_path: Path,
) -> None:
    paths, runtime, evidence, calls = await build_agent_acceptance(tmp_path)
    targets = [
        "--providers",
        '{"antigravity":[{"instance":"web"}],"openalex":[{"instance":"works"}]}',
    ]
    async with _running_daemon(ForegroundDaemon(paths, runtime_factory=lambda: runtime)):
        code, out, err = await invoke(paths, ["search", "--question", "partial", *targets])
        assert code == 0 and err == "", err
        assert_results(
            Path(out.strip()),
            {"type": "web", "url": "https://example.test/web", "abstract": "harness-default"},
        )
        files = set(paths.results_dir.iterdir())
        assert await invoke(paths, ["search", "--question", "failure", *targets]) == (
            1,
            "",
            "All search providers failed\n",
        )
        assert set(paths.results_dir.iterdir()) == files
        assert [call.url.params["search"] for call in calls] == ["partial", "failure"]
        observations = [json.loads(line) for line in evidence.read_text().splitlines()]
        assert [row["branch"] for row in observations] == ["web", "web"]


async def test_agent_child_finishes_after_all_six_other_invocations() -> None:
    async with unified_gateway() as scenario:
        search = frame(scenario.paths, "search", scenario.request)
        result = await scenario.collect(search, CALLS)
        scenario.check_result(result, UNION)
        await scenario.check_fetch(lambda: cli(scenario.home, "asg", "fetch", PAPER))
