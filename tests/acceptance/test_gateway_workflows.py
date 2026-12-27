import asyncio
import io
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import quote

import httpx
import pytest

from agent_search_gateway.academic.aggregator import PaperAggregator
from agent_search_gateway.cli.commands import run_command
from agent_search_gateway.cli.parser import build_parser
from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.contracts.execution import (
    AgentInvocation,
    KeywordSearchProvider,
    LLMInvocation,
    URLFetchProvider,
)
from agent_search_gateway.contracts.requests import (
    FetchOverrides,
    SearchEntry,
    SearchRequest,
    ShutdownRequest,
    URLFetchRequest,
)
from agent_search_gateway.contracts.results import (
    ErrorResponse,
    PaperSearchHit,
    SuccessResponse,
    URLFetchCandidate,
)
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.daemon.protocol import parse_response_frame, send_request
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.errors import ErrorCode
from agent_search_gateway.observability import SecretValue, configure_debug_logging
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.brightdata.request import (
    BrightDataFetch,
    BrightDataSearch,
)
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.providers.native.scraperapi.google_search import ScraperAPIGoogleSearch
from agent_search_gateway.providers.native.tavily.extract import TavilyExtract
from agent_search_gateway.providers.native.yuanbao.search_pro import YuanbaoAdapter
from agent_search_gateway.search.execution import SearchExecutor
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.result_writer import ResultWriter
from agent_search_gateway.storage.url_store import URLStatus, URLStore
from agent_search_gateway.url_normalization import normalize_url
from tests.support.acceptance import (
    FilteringAcceptanceRuntime,
    build_acceptance_runtime,
    build_filtering_acceptance_runtime,
)
from tests.support.agent_search import RecordingRunner, web_markdown
from tests.support.fakes import (
    FakeAcademicSearchProvider,
    FakeKeywordSearchProvider,
    FakeLLMClient,
    FakeURLFetchProvider,
    pooled_web,
)
from tests.support.fetch_view import fetch_view, fetch_workflow
from tests.support.llm_stages import make_llm_stages, pooled_test_llm
from tests.support.logging import structured_test_logger
from tests.support.native_search import web_view
from tests.support.search_view import (
    agent_instance,
    llm_instance,
    paper_instance,
    search_view,
    web_instance,
)

_DAEMON_TIMEOUT_SECONDS = 2.0


async def _start_daemon(daemon: ForegroundDaemon) -> asyncio.Task[None]:
    """Start a daemon with a bounded readiness wait and surface startup failures."""
    daemon_task = asyncio.create_task(daemon.start())
    ready_task = asyncio.create_task(daemon.ready.wait())
    done, pending = await asyncio.wait(
        {daemon_task, ready_task},
        timeout=_DAEMON_TIMEOUT_SECONDS,
        return_when=asyncio.FIRST_COMPLETED,
    )
    if ready_task in done and daemon.ready.is_set():
        return daemon_task

    ready_task.cancel()
    await asyncio.gather(ready_task, return_exceptions=True)
    if daemon_task in done:
        await daemon_task
        raise AssertionError("daemon exited before becoming ready")

    for pending_task in pending:
        pending_task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    raise AssertionError("daemon did not become ready")


@asynccontextmanager
async def _running_daemon(daemon: ForegroundDaemon) -> AsyncIterator[asyncio.Task[None]]:
    """Run a daemon and guarantee bounded cleanup when an assertion fails."""
    daemon_task = await _start_daemon(daemon)
    try:
        yield daemon_task
    finally:
        if not daemon_task.done():
            await asyncio.wait_for(daemon.stop_for_test(), timeout=_DAEMON_TIMEOUT_SECONDS)
        await asyncio.wait_for(asyncio.shield(daemon_task), timeout=_DAEMON_TIMEOUT_SECONDS)


async def test_real_socket_workflows_match_public_contract_without_network(
    tmp_path: Path,
) -> None:
    paths = RuntimePaths(
        config_file=tmp_path / "config.toml",
        socket_file=tmp_path / "gateway.sock",
        results_dir=tmp_path / "results",
    )
    runtime = build_acceptance_runtime(paths)
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
    async with _running_daemon(daemon) as daemon_task:
        keyword = await send_request(
            paths.socket_file,
            SearchRequest(keywords=("find article",), providers={"keyword": (SearchEntry(),)}),
        )
        assert isinstance(keyword, SuccessResponse)
        keyword_path = Path(keyword.text)
        assert keyword_path.exists()
        keyword_lines = keyword_path.read_text(encoding="utf-8").splitlines()
        assert [json.loads(line) for line in keyword_lines] == [
            {"type": "web", "url": "https://example.com/article", "abstract": "Keyword abstract"}
        ]
        assert all(set(json.loads(line)) == {"type", "url", "abstract"} for line in keyword_lines)

        full = await send_request(
            paths.socket_file,
            URLFetchRequest("https://example.com/article", None),
        )
        assert full == SuccessResponse("Full article content")
        assert len(runtime.fetch_provider.calls) == 1

        focused = await send_request(
            paths.socket_file,
            URLFetchRequest("https://example.com/article", "pricing"),
        )
        assert focused == SuccessResponse("Focused summary: pricing")
        assert len(runtime.fetch_provider.calls) == 1

        llm = await send_request(
            paths.socket_file,
            SearchRequest(question="find llm result", providers={"llm": (SearchEntry(),)}),
        )
        assert isinstance(llm, SuccessResponse)
        llm_lines = Path(llm.text).read_text(encoding="utf-8").splitlines()
        assert [json.loads(line) for line in llm_lines] == [
            {"type": "web", "url": "https://example.com/llm", "abstract": "LLM abstract"}
        ]

        paper_stdout = io.StringIO()
        paper_stderr = io.StringIO()
        paper_args = build_parser().parse_args(
            [
                "search",
                "--keywords",
                "academic topic",
                "--providers",
                '{"openalex":[{"instance":"search"}],"crossref":[{"instance":"search"}],"core":[{"instance":"search"}]}',
            ]
        )
        assert (
            await run_command(
                paper_args,
                paths,
                stdout=paper_stdout,
                stderr=paper_stderr,
            )
            == 0
        )
        assert paper_stderr.getvalue() == ""
        paper_path = Path(paper_stdout.getvalue().strip())
        assert paper_path.name.startswith("search-")
        assert paper_path.name.endswith(".jsonl")
        assert len(paper_path.stem.removeprefix("search-")) == 8
        paper_lines = [
            json.loads(line) for line in paper_path.read_text(encoding="utf-8").splitlines()
        ]
        assert [line["title"] for line in paper_lines] == [
            "Direct Academic Paper",
            "Unique CORE Paper",
        ]
        assert all(line["type"] == "paper" for line in paper_lines)
        assert paper_lines[0]["sources"] == ["openalex", "core"]
        assert paper_lines[0]["pdf_url"] == "https://repository.example/paper.pdf"
        assert paper_lines[0]["is_open_access"] is True
        assert runtime.oa_resolver.calls == ["10.1000/acceptance-shared"]

        paper_fetch = await send_request(
            paths.socket_file,
            URLFetchRequest("https://example.com/paper", None),
        )
        assert paper_fetch == SuccessResponse("Full article content")
        assert [str(url) for url in runtime.fetch_provider.calls] == [
            "https://example.com/article",
            "https://example.com/paper",
        ]
        pdf_url = normalize_url(paper_lines[0]["pdf_url"])
        assert runtime.store.get(pdf_url) is None
        pdf_body = "Readable text extracted from the repository PDF"
        runtime.fetch_provider.result = URLFetchCandidate(raw_content=pdf_body, content=pdf_body)
        pdf_fetch = await send_request(paths.socket_file, URLFetchRequest(pdf_url, None))
        assert pdf_fetch == SuccessResponse(pdf_body)
        assert runtime.fetch_provider.calls == [
            normalize_url("https://example.com/article"),
            normalize_url("https://example.com/paper"),
            pdf_url,
        ]

        mixed_stdout = io.StringIO()
        mixed_stderr = io.StringIO()
        mixed_args = build_parser().parse_args(
            [
                "search",
                "--question",
                "find web and papers",
                "--providers",
                '{"openalex":[{"instance":"search"}],"llm":[{"instance":"web"}]}',
            ]
        )
        assert (
            await run_command(
                mixed_args,
                paths,
                stdout=mixed_stdout,
                stderr=mixed_stderr,
            )
            == 0
        )
        assert mixed_stderr.getvalue() == ""
        mixed_path = Path(mixed_stdout.getvalue().strip())
        assert mixed_path.name.startswith("search-")
        mixed_lines = [
            json.loads(line) for line in mixed_path.read_text(encoding="utf-8").splitlines()
        ]
        assert [line["type"] for line in mixed_lines] == ["web", "paper"]
        assert mixed_lines[0]["url"] == "https://example.com/llm"
        assert mixed_lines[1]["title"] == "Direct Academic Paper"

        assert await send_request(paths.socket_file, ShutdownRequest()) == SuccessResponse(
            "Daemon stopped."
        )
        await daemon_task
        assert not paths.socket_file.exists()

    fresh_runtime = build_acceptance_runtime(paths)
    fresh_daemon = ForegroundDaemon(paths, runtime_factory=lambda: fresh_runtime)
    async with _running_daemon(fresh_daemon) as fresh_task:
        article = normalize_url("https://example.com/article")
        assert fresh_runtime.store.get(article) is None
        after_restart = await send_request(paths.socket_file, URLFetchRequest(article, None))
        assert after_restart == SuccessResponse("Full article content")
        assert fresh_runtime.fetch_provider.calls == [article]

        assert await send_request(paths.socket_file, ShutdownRequest()) == SuccessResponse(
            "Daemon stopped."
        )
        await fresh_task
        assert not paths.socket_file.exists()


@pytest.mark.parametrize("debug", [True, False], ids=["debug", "normal"])
async def test_debug_gateway_rate_fallback_preserves_admitted_fetch_result(
    tmp_path: Path, debug: bool
) -> None:
    import re

    from agent_search_gateway.config import resolve_config
    from agent_search_gateway.runtime import Runtime

    paths = RuntimePaths.from_home(tmp_path)
    url = "https://example.test/article"
    body = "ARTICLE_HEAD" + "H" * 16000 + "DroppedMiddle" + "T" * 16000 + "ARTICLE_TAIL"
    cap = 1400
    calls: list[str] = []
    large_sends: dict[str, int] = {}
    config = {
        "providers": {
            "tavily": {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": True},
                    {
                        "name": "extract",
                        "interface": "fetch",
                        "endpoint": "extract",
                        "enabled": True,
                    },
                ],
                "credentials": [
                    {
                        "api_key_env": "TAVILY_KEY",
                        "api_url": "https://tavily.test",
                        "min_interval_seconds": 600,
                    }
                ],
            },
            "firecrawl": {
                "instances": [
                    {"name": "scrape", "interface": "fetch", "endpoint": "scrape", "enabled": True}
                ],
                "credentials": [{"api_key_env": "TEST_KEY", "api_url": "https://firecrawl.test"}],
            },
            "chat": {
                "type": "llm",
                "instances": [
                    {
                        "protocol": "openai",
                        "endpoint": "chat_completions",
                        "interface": "processing",
                        "name": stage,
                        "enabled": True,
                        "model": stage,
                    }
                    for stage in ("judge", "safety", "content_clean", "focus_summary")
                ],
                "credentials": [{"api_url": "https://llm.test", "api_key_env": "POSTPROCESSOR"}],
            },
        },
        "fetch_llm": {
            stage: {"providers": [{"provider": "chat", "instance": stage}]}
            for stage in ("judge", "safety", "content_clean", "focus_summary")
        },
        "retry": {"max_attempts": 1},
        "input_limits": {"llm_request_body_bytes": cap},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url.host))
        if request.url.host == "tavily.test":
            assert request.url.path == "/search"
            return httpx.Response(200, json={"results": [{"url": url, "content": "Abstract"}]})
        if request.url.host == "firecrawl.test":
            assert request.url.path == "/v2/scrape"
            return httpx.Response(200, json={"success": True, "data": {"rawHtml": body}})
        assert request.url.host == "llm.test"
        payload = json.loads(request.content)
        stage = payload["model"]
        if stage in {"judge", "content_clean"}:
            prompt = payload["messages"][1]["content"]
            assert all(
                marker in prompt
                for marker in ("ARTICLE_HEAD", "[... truncated ...]", "ARTICLE_TAIL")
            )
            assert "DroppedMiddle" not in prompt and len(request.content) <= cap
            large_sends[stage] = len(request.content)
        reply = {
            "judge": '{"ok":true}',
            "safety": '{"ok":true}',
            "content_clean": "Clean article",
            "focus_summary": "Focused article",
        }[stage]
        return httpx.Response(200, json={"choices": [{"message": {"content": reply}}]})

    log = io.StringIO()
    session = configure_debug_logging(paths.debug_log_file, stderr=log) if debug else None
    request_ids = iter(("aaaabbbb", "ccccdddd"))
    try:
        registry = builtin_definitions()
        runtime = await Runtime.build(
            resolve_config(
                config,
                registry,
                {
                    "TEST_KEY": "offline-credential",
                    "TAVILY_KEY": "offline-native",
                    "POSTPROCESSOR": "offline-llm",
                },
            ),
            paths,
            http_client_factory=lambda **_: httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            ),
        )
        daemon = ForegroundDaemon(
            paths,
            runtime_factory=lambda: runtime,
            debug=debug,
            logging_session=session,
            request_id_factory=lambda: next(request_ids),
        )
        async with _running_daemon(daemon):
            output = _successful_path(
                await _filtering_cli(paths, ["search", "--keywords", "article"])
            )
            assert json.loads(output.read_text()) == {
                "type": "web",
                "url": url,
                "abstract": "Abstract",
            }
            assert await _filtering_cli(paths, ["fetch", url, "subject"]) == (
                0,
                "Focused article\n",
                "",
            )
    finally:
        if session is not None:
            session.close()
    assert calls[:2] == ["tavily.test", "firecrawl.test"]
    assert calls[2:] == ["llm.test"] * 4
    assert set(large_sends) == {"judge", "content_clean"}
    if not debug:
        assert not paths.debug_log_file.exists()
        return

    for output_text in (log.getvalue(), paths.debug_log_file.read_text()):
        assert "DroppedMiddle" not in output_text
        lines = output_text.splitlines()
        assert all(
            re.match(r"^[A-Z]+ time=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z ", line)
            for line in lines
        )
        search = [line for line in lines if " request=aaaabbbb " in line]
        fetch = [line for line in lines if " request=ccccdddd " in line]
        for workflow in (search, fetch):
            assert sum(" event=workflow_started" in line for line in workflow) == 1
            assert sum(" event=workflow_completed" in line for line in workflow) == 1
        assert sum(" event=upstream_body_preview " in line for line in search) == 1
        assert any(
            "provider=tavily " in line and "event=upstream_body_preview " in line for line in search
        )
        assert any(
            "provider=firecrawl " in line and "event=candidate_accepted" in line for line in fetch
        )
        assert sum("event=llm_stage_completed " in line for line in fetch) == 4
        previews = [line for line in fetch if " event=upstream_body_preview " in line]
        assert len(previews) == len(calls) - 1
        clipped = [line for line in previews if "request_input_truncated=true" in line]
        assert len(clipped) == 2
        for stage, sent in large_sends.items():
            assert any(
                stage in line
                and f"request_body_sent_bytes={sent} " in line
                and "ARTICLE_HEAD" in line
                and "ARTICLE_TAIL" in line
                for line in clipped
            )


@pytest.mark.parametrize("wait", ["rate", "retry"])
@pytest.mark.parametrize("shutdown", [False, True], ids=["cancel", "shutdown"])
async def test_fetch_singleflight_cancellation_stops_pending_attempt(
    tmp_path: Path, wait: str, shutdown: bool, caplog: pytest.LogCaptureFixture
) -> None:
    from agent_search_gateway.credentials.rate_limit import RateGate, ResolvedRatePolicy

    sleeping, cancelled = asyncio.Event(), asyncio.Event()
    sends = 0

    async def blocked(delay: float) -> None:
        assert delay > 0
        sleeping.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def no_delay(delay: float) -> None:
        await asyncio.sleep(0)

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal sends
        sends += 1
        return httpx.Response(503)

    async def expire(tasks: tuple[asyncio.Task[object], ...], timeout: float) -> None:
        if tasks:
            assert len(tasks) == 2
            raise TimeoutError

    paths = RuntimePaths.from_home(tmp_path)
    runtime = build_acceptance_runtime(paths)
    capacity = CapacityGate(1)
    store = URLStore()
    url = normalize_url("https://example.test/workflow")
    store.admit(url, "Abstract")
    gate = (
        RateGate(ResolvedRatePolicy(min_interval_seconds=60), sleep=blocked)
        if wait == "rate"
        else None
    )
    invocation = LLMInvocation("llm", "model")
    stages = make_llm_stages(
        {"llm": FakeLLMClient("llm")},
        judge=invocation,
        safety=invocation,
        content_clean=invocation,
        focus_summary=invocation,
    )
    caplog.set_level("DEBUG", logger="agent_search_gateway.fetch.workflow")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        executor = HttpExecutor(
            client,
            RetryPolicy(2, 1, 1, 30),
            provider_name="tavily",
            rate_gate=gate,
            sleep=blocked if wait == "retry" else no_delay,
        )
        adapter = TavilyExtract(
            name="tavily",
            api_url="https://tavily.test",
            secret=SecretValue("offline"),
            http_executor=executor,
        )
        runtime.fetch_orchestrator = fetch_workflow(
            store,
            stages,
            pooled_web(
                adapter,
                capacity,
                gate,
                adapter_key=("extract", "fetch"),
                policies={"fetch": adapter.fetch_policy},
            ),
        )
        daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime, shutdown_waiter=expire)
        async with _running_daemon(daemon):
            async with asyncio.timeout(2):
                request = URLFetchRequest(str(url), None)
                leader = asyncio.create_task(daemon._dispatch(request))
                follower = asyncio.create_task(daemon._dispatch(request))
                try:
                    await sleeping.wait()
                    while not any(
                        getattr(r, "gateway_event", None) == "singleflight_joined"
                        for r in caplog.records
                    ):
                        await asyncio.sleep(0)
                    invalid = URLFetchRequest(
                        str(url),
                        "  ",
                        options={
                            "tavily": FetchOverrides(extra_body={"urls": ["https://other.test/"]})
                        },
                    )
                    assert await send_request(paths.socket_file, invalid) == ErrorResponse(
                        ErrorCode.BAD_REQUEST, "Invalid provider options"
                    )
                    assert not leader.done() and not follower.done() and not cancelled.is_set()
                    if shutdown:
                        assert await send_request(
                            paths.socket_file, ShutdownRequest()
                        ) == SuccessResponse("Daemon stopped.")
                    else:
                        leader.cancel()
                    for task in (leader, follower):
                        with pytest.raises(asyncio.CancelledError):
                            await task
                finally:
                    leader.cancel()
                    follower.cancel()
                    await asyncio.gather(leader, follower, return_exceptions=True)
    assert sends == 1 and cancelled.is_set()
    assert capacity.in_use == 0 and runtime.close_calls == 1
    snapshot = store.get(url)
    assert snapshot is not None and snapshot.status is URLStatus.NEED_FETCH
    assert (snapshot.raw_content, snapshot.content) == ("", "")


async def test_cli_waits_for_example_http_retry_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the socket open through three slow attempts using virtual elapsed time."""
    import httpx

    from agent_search_gateway.config import load_toml, resolve_retry_policy
    from agent_search_gateway.providers.http import HttpExecutor

    paths = RuntimePaths(
        config_file=tmp_path / "config.toml",
        socket_file=tmp_path / "gateway.sock",
        results_dir=tmp_path / "results",
    )
    policy = resolve_retry_policy(load_toml(Path(__file__).parents[2] / "config.example.toml"))
    runtime = build_acceptance_runtime(paths)
    search = runtime.search_orchestrator.search
    workflow_done = asyncio.Event()
    attempts = 0
    clock_offset = 0.0
    loop = asyncio.get_running_loop()
    real_time = loop.time

    async def advance_time(seconds: float) -> None:
        """Advance deadlines and let real socket and timeout callbacks run."""
        nonlocal clock_offset
        clock_offset += seconds
        await asyncio.sleep(0.001)

    async def handler(request: httpx.Request) -> httpx.Response:
        """Spend the configured timeout on each attempt, then recover on the last."""
        nonlocal attempts
        attempts += 1
        assert request.extensions["timeout"]["read"] == policy.request_timeout_seconds
        await advance_time(policy.request_timeout_seconds)
        if attempts < policy.max_attempts:
            raise httpx.ReadTimeout("simulated slow provider", request=request)
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        executor = HttpExecutor(client, policy, provider_name="slow", sleep=advance_time)

        async def slow_search(request: SearchRequest, *, request_id: str) -> str:
            """Exercise real HTTP retries before the normal acceptance pipeline."""
            try:
                await executor.request_json("GET", "https://provider.example.test", stage="search")
                return await search(request, request_id=request_id)
            finally:
                workflow_done.set()

        monkeypatch.setattr(runtime.search_orchestrator, "search", slow_search)
        daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
        stdout, stderr = io.StringIO(), io.StringIO()
        with monkeypatch.context() as clock_patch:
            clock_patch.setattr(loop, "time", lambda: real_time() + clock_offset)
            async with _running_daemon(daemon):
                code = await run_command(
                    build_parser().parse_args(
                        [
                            "search",
                            "--keywords",
                            "find article",
                            "--providers",
                            '{"keyword":[{"instance":"search"}]}',
                        ]
                    ),
                    paths,
                    stdout=stdout,
                    stderr=stderr,
                )
                # Let the server finish even when the old client deadline fires early.
                await asyncio.wait_for(workflow_done.wait(), timeout=2)

    assert attempts == 3
    assert clock_offset == pytest.approx(540.75)
    assert code == 0, stderr.getvalue()
    assert stderr.getvalue() == ""
    assert Path(stdout.getvalue().strip()).is_file()


async def _filtering_cli(paths: RuntimePaths, argv: list[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    code = await asyncio.wait_for(
        run_command(build_parser().parse_args(argv), paths, stdout=stdout, stderr=stderr),
        timeout=_DAEMON_TIMEOUT_SECONDS,
    )
    return code, stdout.getvalue(), stderr.getvalue()


def _successful_path(outcome: tuple[int, str, str]) -> Path:
    code, stdout, stderr = outcome
    assert code == 0 and stderr == ""
    path = Path(stdout.removesuffix("\n"))
    assert path.is_absolute() and path.is_file()
    assert stdout == f"{path}\n"
    return path


def _filtering_snapshot(
    runtime: FilteringAcceptanceRuntime, paths: RuntimePaths
) -> tuple[object, ...]:
    urls = [f"https://example.com/keyword/{p.name}" for p in runtime.keyword_providers]
    urls += [f"https://example.com/paper/{p.name}" for p in runtime.academic_providers]
    urls += [f"https://example.com/llm/{name}" for name in runtime.llm_clients]
    return (
        tuple(tuple(p.calls) for p in runtime.keyword_providers),
        tuple(tuple(p.calls) for p in runtime.academic_providers),
        tuple(
            (name, repr(client.text_calls), repr(client.json_calls))
            for name, client in runtime.llm_clients.items()
        ),
        tuple(runtime.oa_resolver.calls),
        tuple(runtime.fetch_provider.calls),
        tuple((p.name, p.read_bytes()) for p in sorted(paths.results_dir.glob("*.jsonl"))),
        tuple(repr(runtime.store.get(normalize_url(url))) for url in urls),
    )


async def test_cli_filters_keyword_and_paper_without_persisting_selection(tmp_path: Path) -> None:
    paths = RuntimePaths(
        config_file=tmp_path / "config.toml",
        socket_file=tmp_path / "gateway.sock",
        results_dir=tmp_path / "results",
    )
    runtime = build_filtering_acceptance_runtime(paths)
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
    async with _running_daemon(daemon):
        first = _successful_path(
            await _filtering_cli(
                paths,
                [
                    "search",
                    "--keywords",
                    "selected",
                    "--providers",
                    '{"beta":[{"instance":"search"}]}',
                ],
            )
        )
        assert [p.calls for p in runtime.keyword_providers] == [[], ["selected"]]
        assert (
            first.read_text()
            == '{"type":"web","url":"https://example.com/keyword/beta","abstract":"beta"}\n'
        )
        second = _successful_path(
            await _filtering_cli(
                paths,
                [
                    "search",
                    "--keywords",
                    "all",
                    "--providers",
                    '{"alpha":[{"instance":"search"}],"beta":[{"instance":"search"}]}',
                ],
            )
        )
        assert [p.calls for p in runtime.keyword_providers] == [["all"], ["selected", "all"]]
        assert [json.loads(line)["abstract"] for line in second.read_text().splitlines()] == [
            "alpha",
            "beta",
        ]
        paper = _successful_path(
            await _filtering_cli(
                paths,
                [
                    "search",
                    "--keywords",
                    "papers",
                    "--providers",
                    '{"arxiv":[{"instance":"search"}]}',
                ],
            )
        )
        assert [p.calls for p in runtime.academic_providers] == [["papers"], []]
        [record] = [json.loads(line) for line in paper.read_text().splitlines()]
        assert record["sources"] == ["arxiv"] and record["type"] == "paper"
        assert runtime.oa_resolver.calls == ["10.1000/arxiv"]
    assert runtime.close_calls == 1


@pytest.mark.parametrize(
    ("providers", "expected"),
    [
        (
            '{"openai_main":[{"instance":"web"},{"instance":"mini"}]}',
            {"openai_main": ["gpt-5", "gpt-5-mini"]},
        ),
        (
            '{"openai_main":[{"instance":"web"}],"azure_main":[{"instance":"web"}]}',
            {"openai_main": ["gpt-5"], "azure_main": ["gpt-5"]},
        ),
        ('{"openai_main":[{"instance":"web"}]}', {"openai_main": ["gpt-5"]}),
        (
            '{"openai_main":[{"instance":"mini"}]}',
            {"openai_main": ["gpt-5-mini"]},
        ),
        (
            '{"openai_main":[{"instance":"mini"},{"instance":"mini"}]}',
            {"openai_main": ["gpt-5-mini", "gpt-5-mini"]},
        ),
    ],
)
async def test_cli_llm_selectors_reach_real_search_pipeline(
    tmp_path: Path, providers: str, expected: dict[str, list[str]]
) -> None:
    paths = RuntimePaths(
        config_file=tmp_path / "config.toml",
        socket_file=tmp_path / "gateway.sock",
        results_dir=tmp_path / "results",
    )
    runtime = build_filtering_acceptance_runtime(paths)
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
    async with _running_daemon(daemon):
        path = _successful_path(
            await _filtering_cli(
                paths, ["search", "--question", "prompt", "--providers", providers]
            )
        )
        for name, client in runtime.llm_clients.items():
            assert [
                (item.provider, item.model, dict(item.extra_body)) for item, _ in client.text_calls
            ] == [(name, model, {}) for model in expected.get(name, [])]
            assert all(messages[-1]["content"] == "prompt" for _, messages in client.text_calls)
        records = [json.loads(line) for line in path.read_text().splitlines()]
        assert records == [
            {"type": "web", "url": f"https://example.com/llm/{name}", "abstract": name}
            for name in expected
        ]
        # Repeat the second model while allowing every eligible default to run.
        _successful_path(
            await _filtering_cli(
                paths,
                [
                    "search",
                    "--question",
                    "unfiltered",
                    "--providers",
                    '{"openai_main":[{"instance":"web"},{"instance":"mini"}]}',
                    "--include-others",
                ],
            )
        )
        assert (
            sum(len(client.text_calls) for client in runtime.llm_clients.values())
            == sum(map(len, expected.values())) + 4
        )
        # A plain follow-up restores the four configured instances and both native families.
        follow_up = _successful_path(await _filtering_cli(paths, ["search", "--question", "plain"]))
        assert [json.loads(line)["type"] for line in follow_up.read_text().splitlines()] == [
            "web"
        ] * 5 + ["paper"] * 2
        for item in runtime.llm_invocations:
            assert runtime.llm_clients[item.provider].text_calls[-1][0].model == item.model
        assert (
            sum(len(client.text_calls) for client in runtime.llm_clients.values())
            == sum(map(len, expected.values())) + 8
        )


@pytest.mark.parametrize(
    "providers",
    [
        '{"unknown":[{"instance":"search"}]}',
        '{"unknown":[{"instance":"search"}]}',
        '{"missing":[{"instance":"missing-model"}]}',
        '{"missing":[{"instance":"web"}]}',
        '{"beta":[{"instance":"search"}],"missing":[{"instance":"search"}]}',
        '{"fetch_only":[{"instance":"search"}]}',
    ],
)
async def test_cli_bad_selection_is_precise_and_has_no_search_side_effects(
    tmp_path: Path, providers: str
) -> None:
    paths = RuntimePaths(
        config_file=tmp_path / "config.toml",
        socket_file=tmp_path / "gateway.sock",
        results_dir=tmp_path / "results",
    )
    runtime = build_filtering_acceptance_runtime(paths)
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
    async with _running_daemon(daemon):
        _successful_path(
            await _filtering_cli(
                paths,
                [
                    "search",
                    "--keywords",
                    "baseline",
                    "--providers",
                    '{"beta":[{"instance":"search"}]}',
                ],
            )
        )
        before = _filtering_snapshot(runtime, paths)
        argv = ["search", "--question", "prompt", "--providers", providers]
        assert await _filtering_cli(paths, argv) == (
            1,
            "",
            "Search selector has no enabled match Use 'asg status' to check instance names.\n",
        )
        assert _filtering_snapshot(runtime, paths) == before


@pytest.mark.parametrize(
    ("search_request", "message"),
    [
        (
            SearchRequest(keywords=("query",), providers={" \t ": (SearchEntry(),)}),
            "Invalid search providers. Entries accept only instance and extra_body. "
            "Use 'asg status' to choose an instance.",
        ),
        (
            SearchRequest(keywords=("query",), providers={"": (SearchEntry(),)}),
            "Invalid search providers. Entries accept only instance and extra_body. "
            "Use 'asg status' to choose an instance.",
        ),
        (
            SearchRequest(question="prompt", providers={" ": (SearchEntry(),)}),
            "Invalid search providers. Entries accept only instance and extra_body. "
            "Use 'asg status' to choose an instance.",
        ),
        (
            SearchRequest(
                question="prompt",
                providers={"openai_main": (SearchEntry(instance=" "),)},
            ),
            "Invalid search providers. Entries accept only instance and extra_body. "
            "Use 'asg status' to choose an instance.",
        ),
        (
            SearchRequest(keywords=("query",), providers={" beta ": (SearchEntry(),)}),
            "Search selector has no enabled match",
        ),
    ],
)
async def test_direct_socket_blank_selectors_do_not_restore_full_search(
    tmp_path: Path,
    search_request: SearchRequest,
    message: str,
) -> None:
    paths = RuntimePaths(
        config_file=tmp_path / "config.toml",
        socket_file=tmp_path / "gateway.sock",
        results_dir=tmp_path / "results",
    )
    runtime = build_filtering_acceptance_runtime(paths)
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
    async with _running_daemon(daemon):
        before = _filtering_snapshot(runtime, paths)
        assert await send_request(paths.socket_file, search_request) == ErrorResponse(
            ErrorCode.BAD_REQUEST, message
        )
        assert _filtering_snapshot(runtime, paths) == before


async def test_raw_invalid_selector_schema_never_dispatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths(
        config_file=tmp_path / "config.toml",
        socket_file=tmp_path / "gateway.sock",
        results_dir=tmp_path / "results",
    )
    runtime = build_filtering_acceptance_runtime(paths)
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
    dispatch = AsyncMock(wraps=daemon._dispatch)
    monkeypatch.setattr(daemon, "_dispatch", dispatch)
    payloads: list[tuple[dict[str, object], ErrorResponse]] = [
        (
            {"type": "search", "keywords": ["query"], "provider": None},
            ErrorResponse(
                ErrorCode.BAD_REQUEST, "Invalid search request. See 'asg status' for instances."
            ),
        ),
        (
            {"type": "search", "keywords": ["query"], "providers": 1},
            ErrorResponse(
                ErrorCode.BAD_REQUEST,
                "Invalid search providers. Entries accept only instance and extra_body. "
                "Use 'asg status' to choose an instance.",
            ),
        ),
        (
            {
                "type": "search",
                "question": "prompt",
                "providers": {"openai_main": [{"interface": "web", "model": False}]},
            },
            ErrorResponse(
                ErrorCode.BAD_REQUEST,
                "Invalid search providers. Entries accept only instance and extra_body. "
                "Use 'asg status' to choose an instance.",
            ),
        ),
        (
            {"type": "search", "keywords": ["query"], "model": "gpt-5"},
            ErrorResponse(
                ErrorCode.BAD_REQUEST, "Invalid search request. See 'asg status' for instances."
            ),
        ),
        (
            {"type": "search", "providers": {"openai_main": [{"instance": "web"}]}},
            ErrorResponse(ErrorCode.EMPTY_QUERY, "Provide keywords or a question"),
        ),
        (
            {"type": "fetch", "url": "https://example.com", "focus": None, "provider": "beta"},
            ErrorResponse(ErrorCode.BAD_REQUEST, "Invalid fetch request"),
        ),
        (
            {"type": "shutdown", "model": "gpt-5"},
            ErrorResponse(ErrorCode.BAD_REQUEST, "Request fields do not match schema"),
        ),
    ]
    async with _running_daemon(daemon):
        before = _filtering_snapshot(runtime, paths)
        await _assert_rejected_frames(paths, payloads)
        dispatch.assert_not_awaited()
        assert _filtering_snapshot(runtime, paths) == before


async def _assert_rejected_frames(
    paths: RuntimePaths, payloads: list[tuple[dict[str, object], ErrorResponse]]
) -> None:
    reader, writer = await asyncio.open_unix_connection(path=paths.socket_file)
    try:
        writer.write(b"".join(json.dumps(payload).encode() + b"\n" for payload, _ in payloads))
        await writer.drain()
        for _, expected in payloads:
            frame = await asyncio.wait_for(reader.readline(), timeout=_DAEMON_TIMEOUT_SECONDS)
            assert parse_response_frame(frame) == expected
    finally:
        writer.close()
        await writer.wait_closed()


async def test_retired_scope_cannot_start_model_paper_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths(
        config_file=tmp_path / "config.toml",
        socket_file=tmp_path / "gateway.sock",
        results_dir=tmp_path / "results",
    )
    runtime = build_filtering_acceptance_runtime(paths)
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
    dispatch = AsyncMock(wraps=daemon._dispatch)
    monkeypatch.setattr(daemon, "_dispatch", dispatch)
    unknown = ErrorResponse(ErrorCode.BAD_REQUEST, "Unknown request type")
    question = "Find evidence"
    providers = {
        "openalex": [{"instance": "search"}],
        "openai_main": [{"instance": "web"}],
    }
    payloads: list[tuple[dict[str, object], ErrorResponse]] = [
        ({"type": "keyword_search", "query": question}, unknown),
        ({"type": "paper_search", "query": question}, unknown),
        ({"type": "llm_search", "prompt": question, "scope": "paper"}, unknown),
        ({"type": "agent_search", "prompt": question, "scope": "all"}, unknown),
    ]
    for scope in ("web", "paper", "all"):
        payloads.append(
            (
                {"type": "search", "question": question, "providers": providers, "scope": scope},
                ErrorResponse(
                    ErrorCode.BAD_REQUEST, "Invalid search request. See 'asg status' for instances."
                ),
            )
        )

    async with _running_daemon(daemon):
        before = _filtering_snapshot(runtime, paths)
        await _assert_rejected_frames(paths, payloads)
        dispatch.assert_not_awaited()
        assert _filtering_snapshot(runtime, paths) == before

        path = _successful_path(
            await _filtering_cli(
                paths, ["search", "--question", question, "--providers", json.dumps(providers)]
            )
        )
        dispatch.assert_awaited_once()
        assert [p.calls for p in runtime.keyword_providers] == [[], []]
        assert [p.calls for p in runtime.academic_providers] == [[], [question]]
        assert runtime.oa_resolver.calls == ["10.1000/openalex"]
        assert all(not client.json_calls for client in runtime.llm_clients.values())
        [(invocation, messages)] = [
            call for client in runtime.llm_clients.values() for call in client.text_calls
        ]
        assert (invocation.provider, invocation.model) == ("openai_main", "gpt-5")
        assert invocation.search_prepared
        system, user = messages
        assert system["role"] == "system" and "## Result" in system["content"]
        assert "## Paper" not in system["content"]
        assert user == {"role": "user", "content": question}
        web, paper = [json.loads(line) for line in path.read_text().splitlines()]
        assert web == {
            "type": "web",
            "url": "https://example.com/llm/openai_main",
            "abstract": "openai_main",
        }
        assert paper["type"] == "paper" and paper["sources"] == ["openalex"]
        assert paper["title"] == "Paper from openalex"
        assert paper["identifiers"]["doi"] == "10.1000/openalex"
        assert paper["identifiers"]["openalex_id"] == "W1"
        assert paper["url"] == "https://example.com/paper/openalex"


async def test_failing_direct_paper_search_writes_no_result_file(tmp_path: Path) -> None:
    paths = RuntimePaths(
        config_file=tmp_path / "config.toml",
        socket_file=tmp_path / "gateway.sock",
        results_dir=tmp_path / "results",
    )
    runtime = build_acceptance_runtime(paths)
    failing_provider = next(
        provider for provider in runtime.academic_providers if provider.name == "crossref"
    )
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
    async with _running_daemon(daemon) as daemon_task:
        response = await send_request(
            paths.socket_file,
            SearchRequest(
                keywords=("failing topic",),
                providers={"crossref": (SearchEntry(),)},
            ),
        )
        assert response == ErrorResponse(
            ErrorCode.ALL_PROVIDERS_FAILED,
            "All search providers failed",
        )
        assert failing_provider.calls == ["failing topic"]
        assert not list(paths.results_dir.glob("*.jsonl"))

        assert await send_request(paths.socket_file, ShutdownRequest()) == SuccessResponse(
            "Daemon stopped."
        )
        await daemon_task


@pytest.mark.parametrize("wrapper_provider", ["brightdata", "scraperapi"])
@pytest.mark.parametrize("existing_body", [False, True], ids=["scheduler-fetch", "existing-merge"])
async def test_real_keyword_adapters_deduplicate_goto_and_preserve_target_fetch_identity(
    tmp_path: Path, wrapper_provider: str, existing_body: bool
) -> None:
    target = "https://example.org/article?signature=[REDACTED_SECRET]&token=[REDACTED_SECRET]"
    wrapper = "https://google.com/goto?url=" + quote(target, safe="")
    rejected = "https://example.org/empty?signature=[REDACTED_SECRET]"
    requests: list[tuple[str, str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "brightdata.example.test":
            body = json.loads(request.content)
            requests.append(("brightdata", body["zone"], body["url"]))
            if body["zone"] == "fetch":
                assert body["url"] == target
                return httpx.Response(200, text="Fetched article body")
            return httpx.Response(
                200,
                json={
                    "organic": [
                        {
                            "link": wrapper if wrapper_provider == "brightdata" else target,
                            "description": "First abstract",
                        },
                        {"link": rejected},
                        {"link": "https://google.com/goto?url=[REDACTED_SECRET]"},
                    ]
                },
            )
        assert request.url.host == "scraperapi.example.test"
        assert request.url.path == "/structured/google/search"
        requests.append(("scraperapi", "search", request.url.params["query"]))
        return httpx.Response(
            200,
            json={
                "organic_results": [
                    {
                        "link": wrapper if wrapper_provider == "scraperapi" else target,
                        "snippet": "Second abstract",
                    }
                ]
            },
        )

    store = URLStore()
    url = normalize_url(target)
    if existing_body:
        await store.admit_candidate(
            url, "Existing abstract", raw_content="Existing raw", content="Existing content"
        )
    invocation = LLMInvocation("judge", "model", {})
    stages = make_llm_stages(
        {"judge": FakeLLMClient("judge")},
        judge=invocation,
        safety=invocation,
        content_clean=invocation,
        focus_summary=invocation,
    )
    log_file = tmp_path / "debug.log"
    session = configure_debug_logging(log_file, stderr=io.StringIO())
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            brightdata_settings: dict[str, Any] = dict(
                name="brightdata",
                api_url="https://brightdata.example.test",
                search_zone="search",
                fetch_zone="fetch",
                secret=SecretValue("[REDACTED_SECRET]"),
                http_executor=HttpExecutor(
                    client, RetryPolicy(1, 0, 1, 0), provider_name="brightdata"
                ),
            )
            brightdata = BrightDataSearch(**brightdata_settings)
            bright_fetch = BrightDataFetch(**brightdata_settings)
            scraperapi = ScraperAPIGoogleSearch(
                name="scraperapi",
                api_url="https://scraperapi.example.test",
                secret=SecretValue("[REDACTED_SECRET]"),
                http_executor=HttpExecutor(
                    client, RetryPolicy(1, 0, 1, 0), provider_name="scraperapi"
                ),
            )
            search = SearchExecutor(
                search_view=search_view(web_instance(brightdata), web_instance(scraperapi)),
                store=store,
                result_writer=ResultWriter(tmp_path / "results"),
            )
            path = Path(
                await search.search(SearchRequest(keywords=("query",)), request_id="ab000001")
            )
            abstract = "Existing abstract" if existing_body else "First abstract"
            assert [json.loads(line) for line in path.read_text().splitlines()] == [
                {"type": "web", "url": target, "abstract": abstract}
            ]
            snapshot = store.get(url)
            assert snapshot is not None
            assert snapshot.url == target and snapshot.abstract == abstract
            assert (snapshot.raw_content, snapshot.content) == (
                ("Existing raw", "Existing content") if existing_body else ("", "")
            )
            assert store.get(normalize_url(wrapper)) is None
            assert store.get(normalize_url(rejected)) is None

            fetch = fetch_workflow(
                store,
                stages,
                pooled_web(bright_fetch, CapacityGate(1), adapter_key=("request", "fetch")),
            )
            assert await fetch.url_fetch(URLFetchRequest(target)) == (
                "Existing content" if existing_body else "Fetched article body"
            )
            assert store.get(normalize_url(wrapper)) is None
            after = store.get(url)
            assert after is not None and after.url == target and after.abstract == abstract
            assert after.content == (
                "Existing content" if existing_body else "Fetched article body"
            )
    finally:
        session.close()

    # Every observed request is an original provider call; goto never resolves over HTTP.
    assert sorted((provider, stage) for provider, stage, _ in requests) == (
        [("brightdata", "search"), ("scraperapi", "search")]
        if existing_body
        else [("brightdata", "fetch"), ("brightdata", "search"), ("scraperapi", "search")]
    )
    logged = log_file.read_text()
    for event in ("candidate_accepted", "candidate_rejected", "body_accepted"):
        assert f"event={event}" in logged
    assert "reason=duplicate" in logged
    assert "phase=adapter" in logged and "phase=staging" in logged
    assert "[REDACTED_SECRET]" not in logged
    assert "signature=" not in logged and "token=" not in logged
    if not existing_body:
        assert "event=body_skipped" in logged and "reason=provider_fetch_required" in logged
        assert "event=provider_selected" in logged and "stage=fetch" in logged


async def test_zhihu_cli_selection_deduplicates_both_branch_urls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = "https://example.org/article"
    branches = {
        "/api/v1/content/zhihu_search": " HTTPS://EXAMPLE.org/article ",
        "/api/v1/content/global_search": target,
    }
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.host == "zhihu.example.test"
        assert request.url.params["Query"] == "selected query"
        requests.append(request.url.path)
        return httpx.Response(
            200,
            json={
                "Code": 0,
                "Data": {
                    "Items": [
                        {
                            "Url": branches[request.url.path],
                            "Title": "Article",
                            "ContentText": "Branch abstract",
                        }
                    ]
                },
            },
        )

    paths = RuntimePaths(
        config_file=tmp_path / "config.toml",
        socket_file=tmp_path.parent / "zhihu-cli.sock",
        results_dir=tmp_path / "results",
    )
    store = URLStore()
    other = FakeKeywordSearchProvider("other")
    other_search = AsyncMock(side_effect=AssertionError("non-selected provider was called"))
    monkeypatch.setattr(other, "search", other_search)
    logger, stream = structured_test_logger("acceptance.zhihu.cli")
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            view = web_view(
                "zhihu",
                ("zhihu_search", "global_search"),
                api_url="https://zhihu.example.test",
                secret=SecretValue("synthetic-zhihu-key"),
                http_executor=HttpExecutor(client, RetryPolicy(1, 0, 1, 0), provider_name="zhihu"),
            )
            view.update(search_view(web_instance(other)))
            runtime = build_acceptance_runtime(paths)
            runtime.search_orchestrator = SearchExecutor(
                search_view=view,
                store=store,
                result_writer=ResultWriter(paths.results_dir),
                logger=logger,
            )
            daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
            async with _running_daemon(daemon):
                result = _successful_path(
                    await _filtering_cli(
                        paths,
                        [
                            "search",
                            "--keywords",
                            "selected query",
                            "--providers",
                            '{"zhihu":[{}]}',
                        ],
                    )
                )
                records = [json.loads(line) for line in result.read_text().splitlines()]
                assert records == [{"type": "web", "url": target, "abstract": "Branch abstract"}]
                assert set(records[0]) == {"type", "url", "abstract"}
                snapshot = store.get(normalize_url(target))
                assert snapshot is not None
                assert (snapshot.url, snapshot.abstract) == (target, "Branch abstract")
                assert (snapshot.raw_content, snapshot.content) == ("", "")
            assert runtime.close_calls == 1
    finally:
        for log_handler in logger.handlers[:]:
            logger.removeHandler(log_handler)
            log_handler.close()

    assert not paths.socket_file.exists()
    assert sorted(requests) == sorted(branches)
    other_search.assert_not_awaited()
    # Both candidates reach the real pipeline before its URL deduplication.
    completed = [
        line for line in stream.getvalue().splitlines() if "event=provider_completed " in line
    ]
    assert len(completed) == 2
    assert all({"provider=zhihu", "hits=1", "results=1"} <= set(line.split()) for line in completed)
    assert "reason=duplicate" in stream.getvalue()


@pytest.mark.parametrize("global_outcome", ["hits", "empty", "failure"])
async def test_zhihu_terminal_event_matches_branch_outcomes(
    tmp_path: Path, global_outcome: str
) -> None:
    target = "https://example.org/partial"
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.host == "zhihu.example.test"
        assert request.url.params["Query"] == "branch outcomes"
        branch = request.url.path.removeprefix("/api/v1/content/")
        assert branch in {"zhihu_search", "global_search"}
        requests.append(branch)
        if branch == "zhihu_search" or global_outcome == "failure":
            return httpx.Response(403, json={"message": "denied"})
        return httpx.Response(
            200,
            json={
                "Code": 0,
                "Data": {
                    "Items": (
                        [{"Url": target, "Title": "Article", "ContentText": "Surviving abstract"}]
                        if global_outcome == "hits"
                        else []
                    )
                },
            },
        )

    paths = RuntimePaths(
        config_file=tmp_path / "config.toml",
        socket_file=tmp_path.parent / "zhihu-events.sock",
        results_dir=tmp_path / "results",
    )
    store = URLStore()
    log_file = tmp_path / "debug.log"
    session = configure_debug_logging(log_file, stderr=io.StringIO())
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            view = web_view(
                "zhihu",
                ("zhihu_search", "global_search"),
                api_url="https://zhihu.example.test",
                secret=SecretValue("synthetic-zhihu-key"),
                http_executor=HttpExecutor(client, RetryPolicy(1, 0, 1, 0), provider_name="zhihu"),
            )
            runtime = build_acceptance_runtime(paths)
            runtime.search_orchestrator = SearchExecutor(
                search_view=view,
                store=store,
                result_writer=ResultWriter(paths.results_dir),
            )
            daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
            async with _running_daemon(daemon):
                response = await send_request(
                    paths.socket_file,
                    SearchRequest(
                        keywords=("branch outcomes",),
                        providers={"zhihu": (SearchEntry(),)},
                    ),
                )
                if global_outcome == "failure":
                    assert response == ErrorResponse(
                        ErrorCode.ALL_PROVIDERS_FAILED,
                        "All search providers failed",
                    )
                    assert not list(paths.results_dir.glob("*.jsonl"))
                else:
                    assert isinstance(response, SuccessResponse)
                    result = Path(response.text)
                    assert result.is_file()
                    records = [json.loads(line) for line in result.read_text().splitlines()]
                    assert records == (
                        [{"type": "web", "url": target, "abstract": "Surviving abstract"}]
                        if global_outcome == "hits"
                        else []
                    )
                assert (store.get(normalize_url(target)) is not None) == (global_outcome == "hits")
            assert runtime.close_calls == 1
    finally:
        session.close()

    assert not paths.socket_file.exists()
    assert sorted(requests) == ["global_search", "zhihu_search"]
    events = [
        set(line.split())
        for line in log_file.read_text().splitlines()
        if "provider=zhihu" in line.split()
    ]
    # Physical HTTP failures are separate from the logical provider terminal outcome.
    http_failures = [event for event in events if "event=http_failed" in event]
    assert len(http_failures) == (2 if global_outcome == "failure" else 1)
    failed_stages = {
        token for event in http_failures for token in event if token.startswith("stage=")
    }
    assert failed_stages == (
        {"stage=zhihu_search", "stage=global_search"}
        if global_outcome == "failure"
        else {"stage=zhihu_search"}
    )
    partials = [event for event in events if "event=provider_partial_failure" in event]
    terminals = [
        event for event in events if event & {"event=provider_completed", "event=provider_failed"}
    ]
    assert len(terminals) == 2 and not partials
    assert all("stage=search" in event for event in terminals)
    by_instance = {
        token.split("=", 1)[1]: event
        for event in terminals
        for token in event
        if token.startswith("instance=")
    }
    assert "event=provider_failed" in by_instance["zhihu_search"]
    second = by_instance["global_search"]
    if global_outcome == "failure":
        assert "event=provider_failed" in second
    else:
        count = int(global_outcome == "hits")
        assert {"event=provider_completed", f"hits={count}", f"results={count}"} <= second


async def test_yuanbao_summary_does_not_skip_url_fetch(tmp_path: Path) -> None:
    target = "https://example.org/yuanbao"
    summary = "SearchPro summary is not the fetched article"
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url == "https://yuanbao.example.test/SearchPro"
        assert json.loads(request.content) == {"Query": "article query"}
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "Response": {
                    "RequestId": "synthetic-request-id",
                    "Pages": [
                        json.dumps(
                            {
                                "url": target,
                                "title": "Article",
                                "content": summary,
                                "passage": "Secondary search passage",
                            }
                        )
                    ],
                }
            },
        )

    store = URLStore()
    invocation = LLMInvocation("judge", "model", {})
    stages = make_llm_stages(
        {"judge": FakeLLMClient("judge")},
        judge=invocation,
        safety=invocation,
        content_clean=invocation,
        focus_summary=invocation,
    )
    fetch_provider = FakeURLFetchProvider(
        "fetch",
        URLFetchCandidate(raw_content="Raw body from Fetch", content="Article body from Fetch"),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        yuanbao: KeywordSearchProvider = YuanbaoAdapter(
            name="yuanbao",
            api_url="https://yuanbao.example.test",
            secret=SecretValue("synthetic-yuanbao-key"),
            http_executor=HttpExecutor(client, RetryPolicy(1, 0, 1, 0), provider_name="yuanbao"),
        )
        search = SearchExecutor(
            search_view=search_view(web_instance(yuanbao)),
            store=store,
            result_writer=ResultWriter(tmp_path / "results"),
        )
        result = Path(
            await search.search(SearchRequest(keywords=("article query",)), request_id="ab000003")
        )
        assert [json.loads(line) for line in result.read_text().splitlines()] == [
            {"type": "web", "url": target, "abstract": summary}
        ]
        url = normalize_url(target)
        before = store.get(url)
        assert before is not None
        assert before.abstract == summary
        assert (before.raw_content, before.content) == ("", "")
        assert fetch_provider.calls == []

        fetch = fetch_workflow(
            store,
            stages,
            pooled_web(fetch_provider, CapacityGate(1), adapter_key=("fetch", "fetch")),
        )
        assert await fetch.url_fetch(URLFetchRequest(target)) == "Article body from Fetch"
        assert fetch_provider.calls == [url]
        after = store.get(url)
        assert after is not None
        assert after.abstract == summary
        assert (after.raw_content, after.content) == (
            "Raw body from Fetch",
            "Article body from Fetch",
        )
        assert after.content != summary

    assert len(requests) == 1


@pytest.mark.parametrize("kind", ["llm", "agent", "openalex"])
async def test_google_goto_is_unchanged_outside_keyword_ingestion(
    tmp_path: Path, kind: str
) -> None:
    target = "https://example.org/target"
    wrapper = "https://google.com/goto?url=" + quote(target, safe="")
    store = URLStore()
    invocation = LLMInvocation("llm", "model", {})
    markdown = web_markdown(wrapper)
    writer = ResultWriter(tmp_path / "results")
    search = SearchExecutor(
        search_view=search_view(
            llm_instance(
                pooled_test_llm(FakeLLMClient("llm", text_result=markdown)),
                invocation,
                endpoint="chat_completions",
            ),
            agent_instance(RecordingRunner(markdown), AgentInvocation("agent")),
            paper_instance(
                FakeAcademicSearchProvider(
                    "openalex",
                    [
                        PaperSearchHit(
                            source="openalex",
                            source_id="W1",
                            title="Paper",
                            abstract="Abstract",
                            url=wrapper,
                        )
                    ],
                )
            ),
        ),
        paper_aggregator=PaperAggregator(("openalex",)),
        store=store,
        result_writer=writer,
    )
    request = SearchRequest(
        question="query",
        providers={kind: (SearchEntry(),)},
    )
    path = Path(await search.search(request, request_id="ab000002"))
    records = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(records) == 1 and records[0]["url"] == wrapper
    assert records[0]["type"] == ("paper" if kind == "openalex" else "web")
    assert store.get(normalize_url(wrapper)) is not None
    assert store.get(normalize_url(target)) is None


_NEW_WEB_PROVIDERS = ("doubao", "youcom", "keenable", "open_websearch")
_NEW_WEB_TARGET = "https://example.org/new-provider-article"
_NEW_WEB_BODY = "Article body returned by Tavily fallback."


class _NewWebWorkflow:
    """Exercise real adapters and shared workflows with only external I/O replaced."""

    def __init__(
        self, tmp_path: Path, client: httpx.AsyncClient, name: str, *, free_mcp: bool = False
    ) -> None:
        self.store = URLStore()
        self.capacities = {name: CapacityGate(1), "tavily": CapacityGate(1)}
        self.llm = FakeLLMClient("llm", text_result=_NEW_WEB_BODY)
        self.stages = make_llm_stages(
            {"llm": self.llm},
            judge=LLMInvocation("llm", "judge"),
            safety=LLMInvocation("llm", "safety"),
            content_clean=LLMInvocation("llm", "clean"),
            focus_summary=LLMInvocation("llm", "focus"),
        )
        policy = RetryPolicy(1, 0, 1, 5) if free_mcp else RetryPolicy(1, 0, 1, 0)
        executor = HttpExecutor(client, policy, provider_name=name)
        api_url = f"https://{name}.example.test"
        settings: dict[str, object] = {
            "name": name,
            "api_url": "https://api.you.com/mcp/free" if free_mcp else api_url,
            "http_executor": executor,
        }
        if not free_mcp and name != "open_websearch":
            settings["secret"] = SecretValue("test-credential")
        fallback: dict[str, object] = {
            "name": "tavily",
            "api_url": "https://tavily.example.test",
            "secret": SecretValue("test-credential"),
            "http_executor": HttpExecutor(client, RetryPolicy(1, 0, 1, 0), provider_name="tavily"),
        }
        searches = []
        sources = []
        for alias, connection in ((name, settings), ("tavily", fallback)):
            for endpoint, definition in builtin_definitions()[alias].endpoints.items():
                for interface, binding in definition.bindings.items():
                    target = binding.factory(**connection)
                    if interface == "web":
                        assert isinstance(target, KeywordSearchProvider)
                        searches.append(
                            pooled_web(
                                target,
                                self.capacities[alias],
                                adapter_key=(endpoint, "web"),
                                policies={"search": binding.policy} if binding.policy else {},
                                extra_body={"search": {"engines": ["bing", "duckduckgo"]}}
                                if alias == "open_websearch"
                                else {},
                            )
                        )
                    else:
                        assert interface == "fetch" and isinstance(target, URLFetchProvider)
                        sources.append(
                            pooled_web(
                                target, self.capacities[alias], adapter_key=(endpoint, "fetch")
                            )
                        )
        self.provider = searches[0]
        self.search_orchestrator = SearchExecutor(
            search_view=search_view(*searches),
            store=self.store,
            result_writer=ResultWriter(tmp_path / "results"),
        )
        self.source_names = tuple(key.provider for key in fetch_view(*sources))
        self.fetch_orchestrator = fetch_workflow(self.store, self.stages, *sources)

    async def search(self, provider: str | None = None) -> list[dict[str, str]]:
        path = Path(
            await self.search_orchestrator.search(
                SearchRequest(
                    keywords=("article query",),
                    providers={provider: (SearchEntry(),)} if provider is not None else None,
                ),
                request_id="ab000012",
            )
        )
        return [json.loads(line) for line in path.read_text().splitlines()]


def _new_web_search_payload(name: str) -> object:
    if name == "doubao":
        return {
            "Result": {
                "WebResults": [
                    {"Url": _NEW_WEB_TARGET, "Title": "Article", "Summary": "New abstract"}
                ]
            }
        }
    if name == "youcom":
        return {
            "results": {
                "web": [{"url": _NEW_WEB_TARGET, "title": "Article", "snippets": ["New abstract"]}]
            }
        }
    if name == "keenable":
        return {
            "results": [{"url": _NEW_WEB_TARGET, "title": "Article", "snippet": "New abstract"}]
        }
    assert name == "open_websearch"
    return {
        "status": "ok",
        "data": {
            "results": [{"url": _NEW_WEB_TARGET, "title": "Article", "description": "New abstract"}]
        },
    }


class _NewWebHTTP:
    def __init__(self, name: str, *, search_failure: bool = False) -> None:
        self.name = name
        self.search_failure = search_failure
        self.calls: list[tuple[str, str]] = []
        self.responses: list[httpx.Response] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        response = self._respond(request)
        self.responses.append(response)
        return response

    def _respond(self, request: httpx.Request) -> httpx.Response:
        name = request.url.host.removesuffix(".example.test") if request.url.host else ""
        assert name in {self.name, "tavily"}
        search = request.url.path in {"/search", "/v1/search", "/web_search"}
        stage = "search" if search else "fetch"
        self.calls.append((name, stage))
        if search:
            assert request.method == "POST"
            if name == self.name:
                if self.search_failure:
                    return httpx.Response(401, json={"error": "Unauthorized"})
                return httpx.Response(200, json=_new_web_search_payload(name))
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"url": _NEW_WEB_TARGET, "title": "Article", "content": "Old abstract"}
                    ]
                },
            )
        if name == "tavily":
            assert self.calls[-2] == (self.name, "fetch")
            assert request.method == "POST" and request.url.path == "/extract"
            assert json.loads(request.content) == {"urls": [_NEW_WEB_TARGET]}
            return httpx.Response(
                200, json={"results": [{"url": _NEW_WEB_TARGET, "raw_content": _NEW_WEB_BODY}]}
            )
        # Every first Fetch reaches the real adapter and fails at HTTP 200.
        if name == "doubao":
            assert request.method == "POST" and request.url.path == "/fetch"
            assert json.loads(request.content) == {"Url": _NEW_WEB_TARGET}
            return httpx.Response(200, json={"ResponseMetadata": {"Error": {"Code": "10413"}}})
        if name == "youcom":
            assert request.method == "POST" and request.url.path == "/v1/contents"
            assert json.loads(request.content)["urls"] == [_NEW_WEB_TARGET]
            return httpx.Response(200, json=[{"url": _NEW_WEB_TARGET, "markdown": "  "}])
        if name == "keenable":
            assert request.method == "GET" and request.url.path == "/v1/fetch"
            assert request.url.params["url"] == _NEW_WEB_TARGET
            return httpx.Response(200, json={"url": _NEW_WEB_TARGET, "content": ""})
        assert request.method == "POST" and request.url.path == "/fetch-web"
        assert json.loads(request.content) == {"url": _NEW_WEB_TARGET}
        return httpx.Response(200, json={"status": "ok", "data": {"content": ""}})


@pytest.mark.parametrize("name", _NEW_WEB_PROVIDERS)
async def test_new_provider_search_admits_url_for_fetch_fallback(tmp_path: Path, name: str) -> None:
    http = _NewWebHTTP(name)
    async with httpx.AsyncClient(transport=httpx.MockTransport(http)) as client:
        workflow = _NewWebWorkflow(tmp_path, client, name)
        records = await workflow.search(provider=name)
        assert records == [{"type": "web", "url": _NEW_WEB_TARGET, "abstract": "New abstract"}]
        snapshot = workflow.store.get(normalize_url(records[0]["url"]))
        assert snapshot is not None
        assert snapshot.url == _NEW_WEB_TARGET
        assert (snapshot.raw_content, snapshot.content) == ("", "")
        assert (
            await workflow.fetch_orchestrator.url_fetch(URLFetchRequest(records[0]["url"]))
            == _NEW_WEB_BODY
        )
        after = workflow.store.get(normalize_url(records[0]["url"]))
        assert after is not None and after.status is URLStatus.READY
        assert (after.url, after.abstract, after.raw_content, after.content) == (
            records[0]["url"],
            records[0]["abstract"],
            _NEW_WEB_BODY,
            _NEW_WEB_BODY,
        )
        assert http.calls == [(name, "search"), (name, "fetch"), ("tavily", "fetch")]
        assert [response.status_code for response in http.responses] == [200, 200, 200]
        assert workflow.source_names == (name, "tavily")
        assert [call[0].model for call in workflow.llm.json_calls] == ["judge", "safety"]
        assert [call[0].model for call in workflow.llm.text_calls] == ["clean"]
        assert _NEW_WEB_BODY in workflow.llm.text_calls[0][1][-1]["content"]
        assert workflow.capacities[name].max_observed_in_use == 1
        assert workflow.capacities["tavily"].max_observed_in_use == 1


@pytest.mark.parametrize("name", _NEW_WEB_PROVIDERS)
async def test_new_provider_failure_does_not_discard_other_search_results(
    tmp_path: Path, name: str
) -> None:
    http = _NewWebHTTP(name, search_failure=True)
    async with httpx.AsyncClient(transport=httpx.MockTransport(http)) as client:
        workflow = _NewWebWorkflow(tmp_path, client, name)
        assert await workflow.search() == [
            {"type": "web", "url": _NEW_WEB_TARGET, "abstract": "Old abstract"}
        ]
        snapshot = workflow.store.get(normalize_url(_NEW_WEB_TARGET))
        assert snapshot is not None and snapshot.abstract == "Old abstract"
        assert sorted(http.calls) == sorted([(name, "search"), ("tavily", "search")])
        assert not workflow.llm.text_calls


@pytest.mark.parametrize("name", _NEW_WEB_PROVIDERS)
async def test_new_provider_direct_fetch_uses_fallback(tmp_path: Path, name: str) -> None:
    http = _NewWebHTTP(name)
    async with httpx.AsyncClient(transport=httpx.MockTransport(http)) as client:
        workflow = _NewWebWorkflow(tmp_path, client, name)
        url = normalize_url(_NEW_WEB_TARGET)
        assert workflow.store.get(url) is None
        assert await workflow.fetch_orchestrator.url_fetch(URLFetchRequest(url)) == _NEW_WEB_BODY
        assert http.calls == [(name, "fetch"), ("tavily", "fetch")]
        assert [call[0].model for call in workflow.llm.json_calls] == ["judge", "safety"]
        assert [call[0].model for call in workflow.llm.text_calls] == ["clean"]
        record = workflow.store.get(url)
        assert record is not None and record.status is URLStatus.READY
        assert record.abstract == "" and record.content == _NEW_WEB_BODY


@pytest.mark.parametrize("name", _NEW_WEB_PROVIDERS)
async def test_new_provider_reuses_prepared_content(tmp_path: Path, name: str) -> None:
    http = _NewWebHTTP(name)
    async with httpx.AsyncClient(transport=httpx.MockTransport(http)) as client:
        workflow = _NewWebWorkflow(tmp_path, client, name)
        normalized = normalize_url(_NEW_WEB_TARGET)
        await workflow.store.admit_candidate(
            normalized, "Existing abstract", raw_content="Existing raw", content="Existing content"
        )
        records = await workflow.search(provider=name)
        assert records == [{"type": "web", "url": _NEW_WEB_TARGET, "abstract": "Existing abstract"}]
        assert (
            await workflow.fetch_orchestrator.url_fetch(URLFetchRequest(records[0]["url"]))
            == "Existing content"
        )
        snapshot = workflow.store.get(normalized)
        assert snapshot is not None and snapshot.status is URLStatus.READY
        assert (snapshot.url, snapshot.abstract, snapshot.raw_content, snapshot.content) == (
            _NEW_WEB_TARGET,
            "Existing abstract",
            "Existing raw",
            "Existing content",
        )
        assert http.calls == [(name, "search")]
        assert [call[0].model for call in workflow.llm.json_calls] == ["judge", "safety"]
        assert not workflow.llm.text_calls
        assert workflow.capacities["tavily"].max_observed_in_use == 0


@pytest.mark.parametrize("name", _NEW_WEB_PROVIDERS)
async def test_new_provider_and_existing_provider_share_url_deduplication(
    tmp_path: Path, name: str, caplog: pytest.LogCaptureFixture
) -> None:
    http = _NewWebHTTP(name)
    caplog.set_level("DEBUG")
    async with httpx.AsyncClient(transport=httpx.MockTransport(http)) as client:
        workflow = _NewWebWorkflow(tmp_path, client, name)
        records = await workflow.search()
        assert len(records) == 1 and records[0]["url"] == _NEW_WEB_TARGET
        assert records[0]["abstract"] in {"New abstract", "Old abstract"}
        snapshot = workflow.store.get(normalize_url(_NEW_WEB_TARGET))
        assert snapshot is not None and snapshot.abstract == records[0]["abstract"]
        assert snapshot.raw_content == snapshot.content == ""
        assert sorted(http.calls) == sorted([(name, "search"), ("tavily", "search")])
        assert [response.status_code for response in http.responses] == [200, 200]
        summaries = [
            getattr(record, "gateway_fields", {})
            for record in caplog.records
            if getattr(record, "gateway_event", None) == "provider_candidates_summary"
            and getattr(record, "gateway_fields", {}).get("phase") == "adapter"
        ]
        assert sorted((item["provider"], item["accepted"]) for item in summaries) == sorted(
            [(name, 1), ("tavily", 1)]
        )
        duplicates = [
            getattr(record, "gateway_fields", {})
            for record in caplog.records
            if getattr(record, "gateway_event", None) == "candidate_rejected"
            and getattr(record, "gateway_fields", {}).get("reason") == "duplicate"
        ]
        assert len(duplicates) == 1
        assert not workflow.llm.json_calls and not workflow.llm.text_calls


async def test_new_provider_open_websearch_multi_engine_results_use_existing_staging(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[httpx.Request] = []
    second = "https://example.org/second-engine-article"

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.url.host == "open_websearch.example.test"
        assert request.method == "POST" and request.url.path == "/search"
        assert json.loads(request.content) == {
            "query": "article query",
            "engines": ["bing", "duckduckgo"],
        }
        return httpx.Response(
            200,
            json={
                "status": "ok",
                "data": {
                    "results": [
                        {
                            "url": _NEW_WEB_TARGET,
                            "title": "Article",
                            "description": "Bing abstract",
                            "engine": "bing",
                        },
                        {
                            "url": _NEW_WEB_TARGET,
                            "title": "Duplicate",
                            "description": "Duplicate abstract",
                            "engine": "duckduckgo",
                        },
                        {
                            "url": second,
                            "title": "Second article",
                            "description": "DuckDuckGo abstract",
                            "engine": "duckduckgo",
                        },
                    ]
                },
            },
        )

    caplog.set_level("DEBUG")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        workflow = _NewWebWorkflow(tmp_path, client, "open_websearch")
        records = await workflow.search(provider="open_websearch")
        assert records == [
            {"type": "web", "url": _NEW_WEB_TARGET, "abstract": "Bing abstract"},
            {"type": "web", "url": second, "abstract": "DuckDuckGo abstract"},
        ]
        for record in records:
            snapshot = workflow.store.get(normalize_url(record["url"]))
            assert snapshot is not None and snapshot.abstract == record["abstract"]
            assert snapshot.raw_content == snapshot.content == ""
        assert len(calls) == 1
        assert workflow.provider.name == "open_websearch"
        assert workflow.source_names == ("open_websearch", "tavily")
        assert workflow.capacities["open_websearch"].max_observed_in_use == 1
        assert workflow.capacities["tavily"].max_observed_in_use == 0
        fields = [getattr(record, "gateway_fields", {}) for record in caplog.records]
        assert any(item.get("reason") == "duplicate" for item in fields)
        assert any(item.get("phase") == "staging" for item in fields)
        identities = {item["provider"] for item in fields if "provider" in item}
        assert identities == {"open_websearch"}


class _YouComMCPWorkflowHTTP(_NewWebHTTP):
    def __init__(self, *, fetch_outcome: str = "success", search_failure: bool = False) -> None:
        super().__init__("youcom", search_failure=search_failure)
        self.fetch_outcome = fetch_outcome

    def _respond(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "tavily.example.test":
            return super()._respond(request)
        assert request.method == "POST" and str(request.url) == "https://api.you.com/mcp/free"
        assert {"authorization", "x-api-key", "payment-signature"}.isdisjoint(request.headers)
        call = json.loads(request.content)
        params = call["params"]
        if params["name"] == "you-search":
            self.calls.append(("youcom", "search"))
            assert params["arguments"] == {"query": "article query"}
            if self.search_failure:
                return httpx.Response(403)
            result = {"structuredContent": _new_web_search_payload("youcom")}
        else:
            assert params["name"] == "you-extract"
            assert params["arguments"] == {"url": _NEW_WEB_TARGET}
            self.calls.append(("youcom", "fetch"))
            if self.fetch_outcome == "quota":
                return httpx.Response(429)
            if self.fetch_outcome == "tool_error":
                result = {"isError": True, "content": [{"type": "text", "text": "unavailable"}]}
            else:
                markdown = "Original MCP page."
                if self.fetch_outcome == "invalid_unicode":
                    markdown += "\ud800"
                result = {
                    "structuredContent": {
                        "output": {"contents": {"full_page": {"markdown": markdown}}}
                    }
                }
        envelope = {"jsonrpc": "2.0", "id": call["id"], "result": result}
        return httpx.Response(
            200,
            content=json.dumps(envelope, ensure_ascii=True),
            headers={"content-type": "application/json"},
        )


@pytest.mark.parametrize("fetch_outcome", ["success", "quota", "tool_error", "invalid_unicode"])
async def test_youcom_mcp_search_admission_and_fetch_priority(
    tmp_path: Path, fetch_outcome: str
) -> None:
    http = _YouComMCPWorkflowHTTP(fetch_outcome=fetch_outcome)
    fallback = fetch_outcome != "success"
    raw = _NEW_WEB_BODY if fallback else "Original MCP page."
    expected = "Cleaned fallback article." if fallback else raw
    async with httpx.AsyncClient(transport=httpx.MockTransport(http)) as client:
        workflow = _NewWebWorkflow(tmp_path, client, "youcom", free_mcp=True)
        workflow.llm.text_result = "Cleaned fallback article."
        records = await workflow.search(provider="youcom")
        assert records == [{"type": "web", "url": _NEW_WEB_TARGET, "abstract": "New abstract"}]
        url = normalize_url(records[0]["url"])
        before = workflow.store.get(url)
        assert before is not None and (before.raw_content, before.content) == ("", "")
        assert workflow.source_names == ("youcom", "tavily")
        assert await workflow.fetch_orchestrator.url_fetch(URLFetchRequest(str(url))) == expected

    calls = [("youcom", "search"), ("youcom", "fetch")]
    if fallback:
        calls.append(("tavily", "fetch"))
    assert http.calls == calls
    after = workflow.store.get(url)
    assert after is not None and after.status is URLStatus.READY
    assert (after.abstract, after.raw_content, after.content) == ("New abstract", raw, expected)
    assert [call[0].model for call in workflow.llm.json_calls] == ["judge", "safety"]
    assert raw in workflow.llm.json_calls[0][1][-1]["content"]
    if fallback:
        assert [call[0].model for call in workflow.llm.text_calls] == ["clean"]
        assert raw in workflow.llm.text_calls[0][1][-1]["content"]
    else:
        assert not workflow.llm.text_calls


async def test_youcom_mcp_search_failure_preserves_other_provider_results(tmp_path: Path) -> None:
    http = _YouComMCPWorkflowHTTP(search_failure=True)
    async with httpx.AsyncClient(transport=httpx.MockTransport(http)) as client:
        workflow = _NewWebWorkflow(tmp_path, client, "youcom", free_mcp=True)
        assert await workflow.search() == [
            {"type": "web", "url": _NEW_WEB_TARGET, "abstract": "Old abstract"}
        ]
    admitted = workflow.store.get(normalize_url(_NEW_WEB_TARGET))
    assert admitted is not None and admitted.abstract == "Old abstract"
    assert sorted(http.calls) == [("tavily", "search"), ("youcom", "search")]
