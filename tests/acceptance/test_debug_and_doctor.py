import asyncio
import json
import logging
import os
import re
import socket
import stat
from collections.abc import Iterator, Mapping
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Never
from urllib.parse import quote

import httpx
import pytest

from agent_search_gateway.cli.commands import run_command
from agent_search_gateway.cli.parser import build_parser
from agent_search_gateway.contracts.requests import SearchRequest
from agent_search_gateway.contracts.results import KeywordSearchHit
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.observability import (
    DebugLoggingSession,
    SecretValue,
    configure_debug_logging,
    log_event,
)
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.tavily.search import TavilySearch
from agent_search_gateway.search.execution import SearchExecutor
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.result_writer import ResultWriter
from agent_search_gateway.storage.url_store import URLStatus, URLStore
from agent_search_gateway.url_normalization import normalize_url
from tests.doctor._support import environment_name, write_instance_config
from tests.support.acceptance import (
    DEBUG_CREDENTIAL_SENTINEL,
    DEBUG_MODEL_RESPONSE_SENTINEL,
    DEBUG_PAGE_ACCEPT_SENTINEL,
    DEBUG_PAGE_REJECT_SENTINEL,
    DEBUG_QUERY_SENTINEL,
    DebugAcceptanceRuntime,
    build_debug_acceptance_runtime,
)
from tests.support.fakes import FakeKeywordSearchProvider
from tests.support.logging import without_debug_body_previews
from tests.support.search_view import search_view, web_instance


async def _start_acceptance_daemon(
    paths: RuntimePaths,
    runtime: DebugAcceptanceRuntime,
    *,
    debug: bool,
    request_id: str,
) -> tuple[asyncio.Task[int], ForegroundDaemon, StringIO, StringIO]:
    parser = build_parser()
    factory_called = asyncio.Event()
    daemon_holder: list[ForegroundDaemon] = []
    stdout = StringIO()
    stderr = StringIO()

    def factory(
        received_paths: RuntimePaths,
        *,
        debug: bool,
        logging_session: DebugLoggingSession | None,
    ) -> ForegroundDaemon:
        assert received_paths == paths
        if logging_session is not None:
            traceback_secret = f"{runtime.credential_sentinel}_TRACEBACK_ONLY"
            logging_session.add_secrets(
                SecretValue(runtime.credential_sentinel),
                SecretValue(traceback_secret),
            )
            project_logger = logging.getLogger("agent_search_gateway.acceptance")
            log_event(
                project_logger,
                logging.DEBUG,
                "credential_redaction_probe",
                detail=runtime.credential_sentinel,
            )
            try:
                raise RuntimeError(traceback_secret)
            except RuntimeError:
                log_event(
                    project_logger,
                    logging.ERROR,
                    "credential_traceback_redaction_probe",
                    exc_info=True,
                )
        daemon = ForegroundDaemon(
            paths,
            runtime_factory=lambda: runtime,
            request_id_factory=lambda: request_id,
            debug=debug,
            logging_session=logging_session,
        )
        daemon_holder.append(daemon)
        factory_called.set()
        return daemon

    argv = ["start", "--debug"] if debug else ["start"]
    task = asyncio.create_task(
        run_command(
            parser.parse_args(argv),
            paths,
            daemon_factory=factory,
            stdout=stdout,
            stderr=stderr,
        )
    )
    await asyncio.wait_for(factory_called.wait(), timeout=1.0)
    daemon = daemon_holder[0]
    ready_task = asyncio.create_task(daemon.ready.wait())
    done, pending = await asyncio.wait(
        {task, ready_task},
        timeout=1.0,
        return_when=asyncio.FIRST_COMPLETED,
    )
    if task in done and not daemon.ready.is_set():
        ready_task.cancel()
        await asyncio.gather(ready_task, return_exceptions=True)
        raise AssertionError(
            f"daemon exited before ready: code={task.result()} stderr={stderr.getvalue()!r}"
        )
    if ready_task not in done:
        for pending_task in pending:
            pending_task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        raise AssertionError("daemon did not become ready")
    return task, daemon, stdout, stderr


async def test_debug_cli_workflow_preserves_public_contract_and_correlates_trace(
    tmp_path: Path,
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    runtime = build_debug_acceptance_runtime(paths)
    start_task, _daemon, _start_stdout, start_stderr = await _start_acceptance_daemon(
        paths,
        runtime,
        debug=True,
        request_id="a1b2c3d4",
    )
    parser = build_parser()

    business_stdout = StringIO()
    business_stderr = StringIO()
    keyword_code = await run_command(
        parser.parse_args(["search", "--keywords", DEBUG_QUERY_SENTINEL]),
        paths,
        stdout=business_stdout,
        stderr=business_stderr,
    )
    stop_stdout = StringIO()
    stop_stderr = StringIO()
    stop_code = await run_command(
        parser.parse_args(["stop"]),
        paths,
        stdout=stop_stdout,
        stderr=stop_stderr,
    )
    start_code = await asyncio.wait_for(start_task, timeout=2.0)

    assert keyword_code == 0
    assert business_stderr.getvalue() == ""
    result_path = Path(business_stdout.getvalue().strip())
    assert result_path.name == "search-a1b2c3d4.jsonl"
    assert business_stdout.getvalue() == f"{result_path}\n"
    lines = result_path.read_text(encoding="utf-8").splitlines()
    records = [json.loads(line) for line in lines]
    assert records == [
        {
            "type": "web",
            "url": "https://example.com/accepted?id=42&mode=test",
            "abstract": "Accepted abstract",
        },
        {
            "type": "web",
            "url": "https://example.com/rejected?id=43&mode=test",
            "abstract": "Rejected abstract",
        },
    ]
    assert all(set(record) == {"type", "url", "abstract"} for record in records)
    assert stop_code == 0
    assert stop_stdout.getvalue() == "Daemon stopped.\n"
    assert stop_stderr.getvalue() == ""
    assert start_code == 0
    assert runtime.close_calls == 1

    debug_log = paths.debug_log_file.read_text(encoding="utf-8")
    debug_stderr = start_stderr.getvalue()
    for output in (debug_log, debug_stderr):
        assert output
        assert all(
            re.match(
                r"[A-Z]+ time=\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z "
                r"request=(?:a1b2c3d4|-) ",
                line,
            )
            for line in output.splitlines()
        )
    assert DEBUG_CREDENTIAL_SENTINEL not in debug_log
    assert DEBUG_CREDENTIAL_SENTINEL not in debug_stderr
    assert f"{DEBUG_CREDENTIAL_SENTINEL}_TRACEBACK_ONLY" not in debug_log
    assert f"{DEBUG_CREDENTIAL_SENTINEL}_TRACEBACK_ONLY" not in debug_stderr
    assert "event=credential_redaction_probe" in debug_log
    assert "event=credential_traceback_redaction_probe" in debug_log
    assert "traceback=" in debug_log
    assert "<redacted>" in debug_log
    assert "<redacted>" in debug_stderr
    request_lines = [line for line in debug_log.splitlines() if "request=a1b2c3d4" in line]
    assert "event=session_started" in debug_log
    assert "event=session_stopped" in debug_log
    assert any("event=workflow_started" in line for line in request_lines)
    assert any("event=workflow_completed" in line for line in request_lines)
    assert any(
        "event=provider_started" in line and "provider=keyword" in line for line in request_lines
    )
    assert any(
        "event=provider_completed" in line and "provider=keyword" in line for line in request_lines
    )
    assert not any("event=body_accepted" in line for line in request_lines)
    assert not any("event=body_rejected" in line for line in request_lines)
    assert not any("event=llm_stage_started" in line for line in request_lines)
    assert any(
        "event=results_written" in line and str(result_path) in line for line in request_lines
    )
    assert "url=https://example.com/accepted " in debug_log
    assert "?id=42&mode=test" not in debug_log
    assert "url=https://example.com/rejected " in debug_log
    assert "?id=43&mode=test" not in debug_log

    for sentinel in (
        DEBUG_QUERY_SENTINEL,
        DEBUG_PAGE_ACCEPT_SENTINEL,
        DEBUG_PAGE_REJECT_SENTINEL,
        DEBUG_MODEL_RESPONSE_SENTINEL,
        DEBUG_CREDENTIAL_SENTINEL,
    ):
        assert sentinel not in debug_log
    assert "httpx" not in debug_log
    assert "httpcore" not in debug_log


async def test_normal_mode_equivalent_workflow_creates_no_debug_log(tmp_path: Path) -> None:
    paths = RuntimePaths(
        config_file=tmp_path / "normal.toml",
        socket_file=tmp_path / "normal.sock",
        results_dir=tmp_path / "normal-results",
    )
    runtime = build_debug_acceptance_runtime(paths)
    start_task, _daemon, start_stdout, start_stderr = await _start_acceptance_daemon(
        paths,
        runtime,
        debug=False,
        request_id="b1b2c3d4",
    )
    parser = build_parser()

    stdout = StringIO()
    stderr = StringIO()
    keyword_code = await run_command(
        parser.parse_args(["search", "--keywords", "normal query"]),
        paths,
        stdout=stdout,
        stderr=stderr,
    )
    stop_code = await run_command(
        parser.parse_args(["stop"]),
        paths,
        stdout=StringIO(),
        stderr=StringIO(),
    )
    start_code = await asyncio.wait_for(start_task, timeout=2.0)

    assert keyword_code == 0
    assert Path(stdout.getvalue().strip()).name == "search-b1b2c3d4.jsonl"
    assert stderr.getvalue() == ""
    assert stop_code == 0
    assert start_code == 0
    assert start_stdout.getvalue() == ""
    assert start_stderr.getvalue() == ""
    assert not paths.debug_log_file.exists()


@pytest.mark.parametrize(
    ("status", "line", "expected_code"),
    [
        (200, "[ok] open-webSearch daemon healthy", 0),
        (503, "[fail] open-webSearch daemon unhealthy (503)", 1),
    ],
)
async def test_doctor_cli_enabled_open_websearch_reports_health_without_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int, line: str, expected_code: int
) -> None:
    from functools import partial
    from subprocess import Popen

    from agent_search_gateway.runtime import Runtime

    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    with paths.config_file.open("a") as target:
        target.write(
            "[[providers.open_websearch.instances]]\nname = 'search'\n"
            "interface = 'web'\nendpoint = 'search'\nenabled = true\n"
            "[[providers.open_websearch.credentials]]\n"
        )

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("doctor unexpectedly built the runtime, ran a search, or spawned a process")

    monkeypatch.setattr(Runtime, "build", forbidden)
    monkeypatch.setattr(SearchExecutor, "search", forbidden)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", forbidden)
    monkeypatch.setattr(Popen, "__init__", forbidden)
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, json={"status": "ok", "data": {"daemon": "running"}})

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=transport))
    stdout, stderr = StringIO(), StringIO()
    code = await run_command(
        build_parser().parse_args(["doctor", "--verbose"]),
        paths,
        environ={environment_name(): "present"},
        stdout=stdout,
        stderr=stderr,
    )

    assert [(request.method, str(request.url)) for request in requests] == [
        ("GET", "http://127.0.0.1:3210/health")
    ]
    health = stdout.getvalue().splitlines()[-2]
    assert "providers.open_websearch.credentials[0]" in health
    assert health.startswith(line.split(" ", 1)[0])
    assert health.endswith(line.split(" ", 1)[1])
    assert not any(
        diagnostic in stdout.getvalue()
        for diagnostic in (
            "[ok] daemon running",
            "[info] daemon not running",
            "[fail] daemon socket",
            "[fail] unable to inspect daemon socket",
        )
    )
    assert stderr.getvalue() == ""
    assert code == expected_code


async def test_doctor_cli_acceptance_is_local_aggregating_and_side_effect_free(
    tmp_path: Path,
) -> None:
    paths = RuntimePaths.from_home(tmp_path / "doctor-home")
    write_instance_config(paths.config_file)
    parser = build_parser()
    env = {environment_name(): "opaque-runtime-value-7391"}
    config_before = paths.config_file.read_text(encoding="utf-8")

    stdout = StringIO()
    stderr = StringIO()
    code = await run_command(
        parser.parse_args(["doctor", "--verbose"]),
        paths,
        environ=env,
        stdout=stdout,
        stderr=stderr,
    )
    assert code == 0
    assert stderr.getvalue() == ""
    output = stdout.getvalue()
    assert "[ok] configuration valid" in output
    assert f"[ok] environment variable {environment_name()} is set" in output
    assert output.count("[ok] directory is creatable:") == 3
    assert not any(
        diagnostic in output
        for diagnostic in (
            "[ok] daemon running",
            "[info] daemon not running",
            "[fail] daemon socket",
            "[fail] unable to inspect daemon socket",
        )
    )
    assert "opaque-runtime-value-7391" not in output
    assert paths.config_file.read_text(encoding="utf-8") == config_before
    assert not paths.socket_file.parent.exists()
    assert not paths.results_dir.exists()
    assert not paths.logs_dir.exists()
    assert not paths.debug_log_file.exists()
    assert not paths.socket_file.exists()

    failed_stdout = StringIO()
    failed_stderr = StringIO()
    failed_code = await run_command(
        parser.parse_args(["doctor", "--verbose"]),
        paths,
        environ={},
        stdout=failed_stdout,
        stderr=failed_stderr,
    )
    assert failed_code == 1
    assert failed_stderr.getvalue() == ""
    failed_output = failed_stdout.getvalue()
    assert "[fail] configuration invalid:" in failed_output
    assert failed_output.count("[ok] directory is creatable:") == 3
    assert not any(
        diagnostic in failed_output
        for diagnostic in (
            "[ok] daemon running",
            "[info] daemon not running",
            "[fail] daemon socket",
            "[fail] unable to inspect daemon socket",
        )
    )
    assert paths.config_file.read_text(encoding="utf-8") == config_before
    assert not paths.socket_file.parent.exists()
    assert not paths.results_dir.exists()
    assert not paths.logs_dir.exists()
    assert not paths.debug_log_file.exists()
    assert not paths.socket_file.exists()


@pytest.fixture
def diagnostic_paths() -> Iterator[RuntimePaths]:
    with TemporaryDirectory(dir="/tmp", prefix="asg-diagnostics-") as directory:
        root = Path(directory)
        yield RuntimePaths(root / "config.toml", root / "s.sock", root / "results")


def _entry_identity(path: Path) -> tuple[int, int, int]:
    entry = path.lstat()
    return entry.st_dev, entry.st_ino, stat.S_IFMT(entry.st_mode)


async def _close_diagnostic_listener(
    server: asyncio.AbstractServer | None, handlers: list[asyncio.Task[None]]
) -> None:
    if server is not None:
        server.close()
    for task in handlers:
        task.cancel()
    await asyncio.gather(*handlers, return_exceptions=True)
    if server is not None:
        await server.wait_closed()


_LIVE_WITHOUT_INVENTORY = (
    "[ok] daemon running\n[info] provider list unavailable\n"
    "Check that CLI, MCP server and daemon versions match. "
    "Check which Agent instances are enabled before restarting the daemon.\n"
)


@pytest.mark.parametrize(
    ("entry_type", "expected_code", "expected_output"),
    [
        ("missing", 1, "[info] daemon not running\n"),
        ("live", 0, _LIVE_WITHOUT_INVENTORY),
        ("stale", 1, "[fail] daemon socket is stale or refusing connections: {path}\n"),
        ("regular", 1, "[fail] daemon socket path is not a Unix socket: {path}\n"),
        ("directory", 1, "[fail] daemon socket path is not a Unix socket: {path}\n"),
        ("symlink", 1, "[fail] daemon socket path is not a Unix socket: {path}\n"),
    ],
)
async def test_doctor_and_status_are_independent_of_gateway_socket_state(
    diagnostic_paths: RuntimePaths,
    monkeypatch: pytest.MonkeyPatch,
    entry_type: str,
    expected_code: int,
    expected_output: str,
) -> None:
    from agent_search_gateway.runtime import Runtime

    paths = diagnostic_paths
    write_instance_config(paths.config_file)
    config_bytes = paths.config_file.read_bytes()
    credential = "diagnostic-environment-sentinel"
    parser = build_parser()
    doctor_args = parser.parse_args(["doctor", "--verbose"])
    status_args = parser.parse_args(["status"])
    connections = 0
    received: list[bytes] = []
    disconnected = asyncio.Event()
    handlers: list[asyncio.Task[None]] = []
    server: asyncio.AbstractServer | None = None
    target = paths.socket_file.with_name("target.sock")

    def forbidden(*args: object, **kwargs: object) -> Never:
        pytest.fail("diagnostic must not initialize runtime or invoke an unrelated operation")

    monkeypatch.setattr(Runtime, "build", forbidden)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    monkeypatch.setattr(httpx, "Client", forbidden)

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections
        connections += 1
        task = asyncio.current_task()
        assert task is not None
        handlers.append(task)
        try:
            if server is None or not server.is_serving():
                return
            received.append(await reader.readline())
            writer.write(b'{"ok":false,"error":"bad_request","message":"private"}\n')
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            disconnected.set()

    try:
        if entry_type in {"live", "symlink"}:
            listener_path = target if entry_type == "symlink" else paths.socket_file
            server = await asyncio.start_unix_server(handler, path=listener_path)
            if entry_type == "symlink":
                paths.socket_file.symlink_to(target.name)
        elif entry_type == "stale":
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
                stale.bind(str(paths.socket_file))
        elif entry_type == "regular":
            paths.socket_file.write_bytes(b"preserved regular entry\x00")
        elif entry_type == "directory":
            paths.socket_file.mkdir()
            (paths.socket_file / "sentinel").write_bytes(b"preserved directory content\x00")
        entries_before = {
            path: _entry_identity(path) for path in paths.socket_file.parent.rglob("*")
        }
        link_before = paths.socket_file.readlink() if entry_type == "symlink" else None

        doctor_stdout, doctor_stderr = StringIO(), StringIO()
        with monkeypatch.context() as doctor_guard:
            doctor_guard.setattr(asyncio.get_running_loop(), "create_unix_connection", forbidden)
            doctor_code = await run_command(
                doctor_args,
                paths,
                environ={environment_name(): credential},
                stdout=doctor_stdout,
                stderr=doctor_stderr,
            )

        assert doctor_code == 0
        assert doctor_stderr.getvalue() == ""
        assert doctor_stdout.getvalue().splitlines() == [
            "[ok] configuration valid",
            "[info] providers.primary.instances[0]: name=processing, enabled=true, "
            "interface=processing, endpoint=chat_completions",
            "[info] providers.primary.instances[1]: name=doctor-web, enabled=true, "
            "interface=web, endpoint=chat_completions",
            "[info] providers.primary: credential_strategy=round_robin",
            "[ok] providers.primary.credentials[0]: configuration valid",
            "[info] providers.primary.credentials[0]: max_concurrency=unlimited, "
            "rate_limits=none, min_interval_seconds=none",
            f"[ok] environment variable {environment_name()} is set",
            f"[ok] directory writable: {paths.socket_file.parent}",
            f"[ok] directory is creatable: {paths.results_dir}",
            f"[ok] directory is creatable: {paths.logs_dir}",
            "[ok] all checks passed",
        ]
        assert connections == 0
        assert received == []
        assert not disconnected.is_set()
        assert {
            path: _entry_identity(path) for path in paths.socket_file.parent.rglob("*")
        } == entries_before

        status_stdout, status_stderr = StringIO(), StringIO()
        with monkeypatch.context() as status_guard:
            status_guard.setattr(httpx, "AsyncClient", forbidden)
            if entry_type == "symlink":
                status_guard.setattr(
                    asyncio.get_running_loop(), "create_unix_connection", forbidden
                )
            status_code = await run_command(
                status_args, paths, stdout=status_stdout, stderr=status_stderr
            )

        assert (status_code, status_stdout.getvalue(), status_stderr.getvalue()) == (
            expected_code,
            expected_output.format(path=paths.socket_file),
            "",
        )
        if entry_type == "live":
            await asyncio.wait_for(disconnected.wait(), timeout=1.0)
            assert connections == 1
            assert received == [b'{"type":"status"}\n']
        else:
            assert connections == 0
            assert received == []
            assert not disconnected.is_set()
        assert {
            path: _entry_identity(path) for path in paths.socket_file.parent.rglob("*")
        } == entries_before
        if entry_type == "missing":
            assert not paths.socket_file.exists()
        elif entry_type == "regular":
            assert paths.socket_file.read_bytes() == b"preserved regular entry\x00"
        elif entry_type == "directory":
            assert (
                paths.socket_file / "sentinel"
            ).read_bytes() == b"preserved directory content\x00"
        elif entry_type == "symlink":
            assert paths.socket_file.readlink() == link_before == Path(target.name)
            assert _entry_identity(target) == entries_before[target]
            assert entries_before[target][2] == stat.S_IFSOCK
        if server is not None:
            assert server.is_serving()
        assert paths.config_file.read_bytes() == config_bytes
        assert credential not in doctor_stdout.getvalue() + status_stdout.getvalue()
        assert not paths.results_dir.exists()
        assert not paths.logs_dir.exists()
        assert not paths.debug_log_file.exists()
    finally:
        await _close_diagnostic_listener(server, handlers)


@pytest.mark.parametrize(
    ("config_kind", "failure_prefix"),
    [
        ("missing", "[fail] config file not found:"),
        ("malformed", "[fail] config parse failed:"),
        ("semantic", "[fail] configuration invalid:"),
        ("missing_environment", "[fail] configuration invalid:"),
    ],
)
async def test_status_is_independent_of_invalid_configuration(
    diagnostic_paths: RuntimePaths,
    monkeypatch: pytest.MonkeyPatch,
    config_kind: str,
    failure_prefix: str,
) -> None:
    from agent_search_gateway import config
    from agent_search_gateway.cli import commands as cli
    from agent_search_gateway.daemon import server as daemon
    from agent_search_gateway.doctor import checks as doctor
    from agent_search_gateway.runtime import Runtime

    paths = diagnostic_paths
    if config_kind == "malformed":
        paths.config_file.write_text("invalid = [", encoding="utf-8")
    elif config_kind != "missing":
        write_instance_config(paths.config_file)
        if config_kind == "semantic":
            paths.config_file.write_text(
                paths.config_file.read_text(encoding="utf-8").replace(
                    'model = "test-model"', "model = 7"
                ),
                encoding="utf-8",
            )
    config_bytes = paths.config_file.read_bytes() if paths.config_file.exists() else None
    credential = "diagnostic-environment-sentinel"
    environ = {} if config_kind == "missing_environment" else {environment_name(): credential}
    parser = build_parser()
    doctor_args = parser.parse_args(["doctor", "--verbose"])
    status_args = parser.parse_args(["status"])
    connections = 0
    received: list[bytes] = []
    disconnected = asyncio.Event()
    handlers: list[asyncio.Task[None]] = []

    def forbidden(*args: object, **kwargs: object) -> Never:
        pytest.fail("status must not access configuration, credentials, or another execution path")

    class UnreadableEnvironment(Mapping[str, str]):
        def __getitem__(self, key: str) -> str:
            pytest.fail("status must not read environment values")

        def __iter__(self) -> Iterator[str]:
            pytest.fail("status must not iterate the environment")

        def __len__(self) -> int:
            pytest.fail("status must not inspect the environment")

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections
        connections += 1
        task = asyncio.current_task()
        assert task is not None
        handlers.append(task)
        try:
            if server is None or not server.is_serving():
                return
            received.append(await reader.readline())
            writer.write(b'{"ok":false,"error":"daemon_shutting_down","message":"private"}\n')
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            disconnected.set()

    server = await asyncio.start_unix_server(handler, path=paths.socket_file)
    try:
        entries_before = {
            path: _entry_identity(path) for path in paths.socket_file.parent.rglob("*")
        }
        doctor_stdout, doctor_stderr = StringIO(), StringIO()
        with monkeypatch.context() as doctor_guard:
            doctor_guard.setattr(asyncio.get_running_loop(), "create_unix_connection", forbidden)
            doctor_code = await run_command(
                doctor_args, paths, environ=environ, stdout=doctor_stdout, stderr=doctor_stderr
            )

        assert (doctor_code, doctor_stderr.getvalue()) == (1, "")
        doctor_lines = doctor_stdout.getvalue().splitlines()
        assert doctor_lines[0].startswith(failure_prefix)
        if config_kind == "missing_environment":
            assert f"environment variable {environment_name()} is required" in doctor_lines[0]
        assert all(line.startswith("[info] ") for line in doctor_lines[1:-4])
        assert doctor_lines[-4:] == [
            f"[ok] directory writable: {paths.socket_file.parent}",
            f"[ok] directory is creatable: {paths.results_dir}",
            f"[ok] directory is creatable: {paths.logs_dir}",
            "[info] 1 check failed",
        ]
        assert connections == 0
        assert received == []
        assert not disconnected.is_set()
        assert {
            path: _entry_identity(path) for path in paths.socket_file.parent.rglob("*")
        } == entries_before

        status_stdout, status_stderr = StringIO(), StringIO()
        with monkeypatch.context() as status_guard:
            for module in (config, daemon):
                status_guard.setattr(module, "load_toml", forbidden)
                status_guard.setattr(module, "resolve_config", forbidden)
            status_guard.setattr(doctor, "load_toml", forbidden)
            status_guard.setattr(doctor, "collect_config", forbidden)
            status_guard.setattr(os, "environ", UnreadableEnvironment())
            status_guard.setattr(SecretValue, "reveal", forbidden)
            status_guard.setattr(httpx, "AsyncClient", forbidden)
            status_guard.setattr(httpx, "Client", forbidden)
            status_guard.setattr(Runtime, "build", forbidden)
            status_guard.setattr(doctor, "run_doctor", forbidden)
            status_guard.setattr(doctor, "probe_directory_writable", forbidden)
            status_guard.setattr(doctor, "_probe_open_websearch_health", forbidden)
            status_guard.setattr(cli, "request_from_args", forbidden)
            status_code = await run_command(
                status_args,
                paths,
                client=forbidden,
                daemon_factory=forbidden,
                doctor_runner=forbidden,
                logging_configurer=forbidden,
                environ=UnreadableEnvironment(),
                stdout=status_stdout,
                stderr=status_stderr,
            )

        assert (status_code, status_stdout.getvalue(), status_stderr.getvalue()) == (
            0,
            _LIVE_WITHOUT_INVENTORY,
            "",
        )
        await asyncio.wait_for(disconnected.wait(), timeout=1.0)
        assert connections == 1
        assert received == [b'{"type":"status"}\n']
        assert server.is_serving()
        assert {
            path: _entry_identity(path) for path in paths.socket_file.parent.rglob("*")
        } == entries_before
        if config_bytes is None:
            assert not paths.config_file.exists()
        else:
            assert paths.config_file.read_bytes() == config_bytes
        assert credential not in doctor_stdout.getvalue() + status_stdout.getvalue()
        assert not paths.results_dir.exists()
        assert not paths.logs_dir.exists()
        assert not paths.debug_log_file.exists()
    finally:
        await _close_diagnostic_listener(server, handlers)


async def test_status_is_independent_of_open_websearch_health_failure(
    diagnostic_paths: RuntimePaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    from functools import partial

    from agent_search_gateway.runtime import Runtime

    paths = diagnostic_paths
    write_instance_config(paths.config_file)
    with paths.config_file.open("a", encoding="utf-8") as target:
        target.write(
            "[[providers.open_websearch.instances]]\nname = 'search'\n"
            "interface = 'web'\nendpoint = 'search'\nenabled = true\n"
            "[[providers.open_websearch.credentials]]\n"
            'api_url = "http://127.0.0.1:3210?query=HEALTH_URL_SENTINEL#fragment"\n'
        )
    config_bytes = paths.config_file.read_bytes()
    credential = "diagnostic-environment-sentinel"
    parser = build_parser()
    doctor_args = parser.parse_args(["doctor", "--verbose"])
    status_args = parser.parse_args(["status"])
    requests: list[httpx.Request] = []
    connections = 0
    received: list[bytes] = []
    disconnected = asyncio.Event()
    handlers: list[asyncio.Task[None]] = []

    def forbidden(*args: object, **kwargs: object) -> Never:
        pytest.fail("diagnostic must not initialize runtime or invoke an unrelated operation")

    monkeypatch.setattr(Runtime, "build", forbidden)

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(503, json={"status": "error", "detail": "HEALTH_RESPONSE_SENTINEL"})

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections
        connections += 1
        task = asyncio.current_task()
        assert task is not None
        handlers.append(task)
        try:
            if server is None or not server.is_serving():
                return
            received.append(await reader.readline())
            writer.write(b"invalid-private\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            disconnected.set()

    server = await asyncio.start_unix_server(handler, path=paths.socket_file)
    try:
        entries_before = {
            path: _entry_identity(path) for path in paths.socket_file.parent.rglob("*")
        }
        doctor_stdout, doctor_stderr = StringIO(), StringIO()
        with monkeypatch.context() as doctor_guard:
            doctor_guard.setattr(asyncio.get_running_loop(), "create_unix_connection", forbidden)
            doctor_guard.setattr(
                httpx,
                "AsyncClient",
                partial(httpx.AsyncClient, transport=httpx.MockTransport(respond)),
            )
            doctor_guard.setattr(httpx, "Client", forbidden)
            doctor_code = await run_command(
                doctor_args,
                paths,
                client=forbidden,
                daemon_factory=forbidden,
                logging_configurer=forbidden,
                environ={environment_name(): credential},
                stdout=doctor_stdout,
                stderr=doctor_stderr,
            )

        assert (doctor_code, doctor_stderr.getvalue()) == (1, "")
        assert doctor_stdout.getvalue().splitlines()[-2] == (
            "[fail] providers.open_websearch.credentials[0]: open-webSearch daemon unhealthy (503)"
        )
        assert doctor_stdout.getvalue().count("[fail]") == 1
        assert [(request.method, str(request.url)) for request in requests] == [
            ("GET", "http://127.0.0.1:3210/health")
        ]
        (request,) = requests
        assert not {
            "authorization",
            "proxy-authorization",
            "cookie",
            "x-api-key",
            "x-goog-api-key",
        }.intersection(request.headers)
        assert request.content == b""
        assert credential not in str(request.headers)
        assert connections == 0
        assert received == []
        assert not disconnected.is_set()
        assert {
            path: _entry_identity(path) for path in paths.socket_file.parent.rglob("*")
        } == entries_before

        status_stdout, status_stderr = StringIO(), StringIO()
        with monkeypatch.context() as status_guard:
            status_guard.setattr(httpx, "AsyncClient", forbidden)
            status_guard.setattr(httpx, "Client", forbidden)
            status_code = await run_command(
                status_args,
                paths,
                client=forbidden,
                daemon_factory=forbidden,
                doctor_runner=forbidden,
                logging_configurer=forbidden,
                stdout=status_stdout,
                stderr=status_stderr,
            )

        assert (status_code, status_stdout.getvalue(), status_stderr.getvalue()) == (
            0,
            _LIVE_WITHOUT_INVENTORY,
            "",
        )
        await asyncio.wait_for(disconnected.wait(), timeout=1.0)
        assert connections == 1
        assert received == [b'{"type":"status"}\n']
        assert len(requests) == 1
        assert server.is_serving()
        assert {
            path: _entry_identity(path) for path in paths.socket_file.parent.rglob("*")
        } == entries_before
        assert paths.config_file.read_bytes() == config_bytes
        for marker in (credential, "HEALTH_URL_SENTINEL", "HEALTH_RESPONSE_SENTINEL"):
            assert marker not in doctor_stdout.getvalue() + status_stdout.getvalue()
        assert not paths.results_dir.exists()
        assert not paths.logs_dir.exists()
        assert not paths.debug_log_file.exists()
    finally:
        await _close_diagnostic_listener(server, handlers)


@pytest.mark.parametrize("debug", [True, False])
async def test_concurrent_workflows_isolate_terminal_counts_and_private_rotated_logs(
    tmp_path: Path,
    debug: bool,
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    queries = {"alpha": "QUERY_ALPHA_SENTINEL", "beta": "QUERY_BETA_SENTINEL"}
    attempts: dict[tuple[str, str], int] = {}
    entered: set[str] = set()
    both_started = asyncio.Event()
    credential = SecretValue("[REDACTED_SECRET]")

    async def handler(request: httpx.Request) -> httpx.Response:
        query = json.loads(request.content)["query"]
        label = next(label for label, value in queries.items() if value == query)
        provider = request.url.host.split(".")[0]
        key = (provider, label)
        attempt = attempts[key] = attempts.get(key, 0) + 1
        if provider == "good" and attempt == 1:
            entered.add(label)
            if len(entered) == 2:
                both_started.set()
            await both_started.wait()
        statuses = [429, 200] if label == "alpha" else [429, 502, 200]
        status = statuses[attempt - 1] if provider == "good" else 429
        if status != 200:
            return httpx.Response(
                status,
                json={
                    "error": {
                        "code": f"limited_{label}",
                        "type": "quota",
                        "message": "Retry "
                        + credential.reveal()
                        + " https://private.test/error?query=URL_SENTINEL"
                        + " safe " * 130,
                    }
                },
            )
        count = 2 if label == "alpha" else 3
        invalid: list[object] = (
            [{"title": "PAYLOAD_SENTINEL"}] * 3 if label == "alpha" else ["PAYLOAD_SENTINEL", 99]
        )
        return httpx.Response(
            200,
            json={
                "results": [
                    *[
                        {"url": f"https://example.test/{label}/{i}", "content": "BODY_SENTINEL"}
                        for i in range(count)
                    ],
                    *invalid,
                ]
            },
        )

    async def sleep(delay: float) -> None:
        await asyncio.sleep(0)

    stderr = StringIO()
    session = (
        configure_debug_logging(
            paths.debug_log_file,
            stderr=stderr,
            max_bytes=1600,
            backup_count=100,
        )
        if debug
        else None
    )
    if session is not None:
        session.add_secrets(credential)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        providers = [
            TavilySearch(
                name=name,
                api_url=f"https://{name}.example.test",
                secret=credential,
                http_executor=HttpExecutor(
                    client,
                    RetryPolicy(3, 0.01, 2, 1),
                    provider_name=name,
                    sleep=sleep,
                ),
            )
            for name in ("good", "bad")
        ]
        runtime = build_debug_acceptance_runtime(paths)
        runtime.search_orchestrator = SearchExecutor(
            search_view=search_view(*(web_instance(provider) for provider in providers)),
            store=URLStore(),
            result_writer=ResultWriter(paths.results_dir),
        )
        ids = iter(("11111111", "22222222"))
        daemon = ForegroundDaemon(
            paths,
            runtime_factory=lambda: runtime,
            request_id_factory=lambda: next(ids),
            debug=debug,
            logging_session=session,
        )
        task = asyncio.create_task(daemon.start())
        outputs = {label: (StringIO(), StringIO()) for label in queries}
        try:
            await asyncio.wait_for(daemon.ready.wait(), 1)
            async with asyncio.timeout(2):
                codes = await asyncio.gather(
                    *(
                        run_command(
                            build_parser().parse_args(["search", "--keywords", query]),
                            paths,
                            stdout=outputs[label][0],
                            stderr=outputs[label][1],
                        )
                        for label, query in queries.items()
                    )
                )
        finally:
            await daemon.stop_for_test()
            await task
            if session is not None:
                session.close()

    assert codes == [0, 0]
    request_ids: dict[str, str] = {}
    for label, (stdout, business_stderr) in outputs.items():
        assert business_stderr.getvalue() == ""
        result_path = Path(stdout.getvalue().strip())
        assert stdout.getvalue() == f"{result_path}\n"
        request_ids[label] = result_path.stem.removeprefix("search-")
        records = [json.loads(line) for line in result_path.read_text().splitlines()]
        assert len(records) == (2 if label == "alpha" else 3)
        assert all(set(record) == {"type", "url", "abstract"} for record in records)
        assert all(f"/{label}/" in record["url"] for record in records)
    assert len(set(request_ids.values())) == 2
    if not debug:
        assert not paths.debug_log_file.exists()
        assert stderr.getvalue() == ""
        return

    files = list(paths.debug_log_file.parent.glob(paths.debug_log_file.name + "*"))
    assert len(files) > 1
    file_log = "\n".join(path.read_text() for path in files)
    for logged in (file_log, stderr.getvalue()):
        assert "URL_SENTINEL" not in logged
        assert "SENTINEL" not in without_debug_body_previews(logged)
        assert credential.reveal() not in logged
        assert "<redacted>" in logged
        assert "upstream_message_truncated=true" in logged
        assert "traceback=" not in logged
        assert "event=workflow_failed " not in logged
        for label, request_id in request_ids.items():
            lines = [line for line in logged.splitlines() if f"request={request_id} " in line]
            assert sum("event=workflow_completed " in line for line in lines) == 1
            assert sum("event=provider_started" in line for line in lines) == 2
            completed = [line for line in lines if "event=provider_completed " in line]
            failed = [line for line in lines if "event=provider_failed " in line]
            assert len(completed) == len(failed) == 1
            assert "provider=good " in completed[0]
            assert "provider=bad " in failed[0]
            assert f"upstream_code=limited_{label}" in failed[0]
            assert f"limited_{'beta' if label == 'alpha' else 'alpha'}" not in "\n".join(lines)
            assert sum("event=http_failed " in line for line in lines) == 1
            good_lines = [line for line in lines if "provider=good " in line]
            assert sum("event=http_retrying " in line for line in good_lines) == (
                1 if label == "alpha" else 2
            )
            summaries = [
                line
                for line in good_lines
                if "event=provider_candidates_summary " in line and "phase=adapter" in line
            ]
            assert len(summaries) == 1
            assert "phase=adapter" in summaries[0]
            assert "received=5" in summaries[0]
            assert f"accepted={2 if label == 'alpha' else 3}" in summaries[0]
            assert f"rejected={3 if label == 'alpha' else 2}" in summaries[0]
            assert ("missing_url" if label == "alpha" else "invalid_record") in summaries[0]
            staging = [
                line
                for line in good_lines
                if "event=provider_candidates_summary " in line and "phase=staging" in line
            ]
            assert len(staging) == 1
            assert f"received={2 if label == 'alpha' else 3}" in staging[0]
            assert f"accepted={2 if label == 'alpha' else 3}" in staging[0]
            assert "rejected=0" in staging[0] and "unprocessed=0" in staging[0]


@pytest.mark.parametrize("fault", ["helper", "sink"])
@pytest.mark.parametrize("status", [200, 403])
async def test_preview_fault_preserves_keyword_workflow_result_and_error_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str, status: int
) -> None:
    from agent_search_gateway.errors import ErrorCode, ExecutionFailure
    from agent_search_gateway.observability import KeyValueFormatter

    faults = 0
    sends = 0

    class Stream(StringIO):
        def write(self, message: str) -> int:
            nonlocal faults
            if fault == "sink" and " event=upstream_body_preview " in message:
                faults += 1
                raise OSError("offline preview sink")
            return super().write(message)

    def broken(*args: object) -> str:
        nonlocal faults
        faults += 1
        raise ValueError("offline preview preparation")

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal sends
        sends += 1
        return httpx.Response(
            status, json={"results": [{"url": "https://example.test/paper", "content": "Abstract"}]}
        )

    paths = RuntimePaths.from_home(tmp_path)
    session = configure_debug_logging(paths.debug_log_file, stderr=Stream())
    if fault == "helper":
        monkeypatch.setattr(KeyValueFormatter, "redact_for_preview", broken)
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            provider = TavilySearch(
                name="tavily",
                api_url="https://tavily.test",
                secret=SecretValue("offline"),
                http_executor=HttpExecutor(client, RetryPolicy(1, 0, 0, 1), provider_name="tavily"),
            )
            search = SearchExecutor(
                search_view=search_view(web_instance(provider)),
                store=URLStore(),
                result_writer=ResultWriter(paths.results_dir),
            )
            workflow = search.search(SearchRequest(keywords=("public",)), request_id="aaaabbbb")
            if status == 200:
                path = Path(await workflow)
                assert json.loads(path.read_text()) == {
                    "type": "web",
                    "url": "https://example.test/paper",
                    "abstract": "Abstract",
                }
            else:
                with pytest.raises(ExecutionFailure) as raised:
                    await workflow
                assert raised.value.code == ErrorCode.ALL_PROVIDERS_FAILED
                assert not list(paths.results_dir.glob("*.jsonl"))
    finally:
        session.close()
    assert sends == 1 and faults > 0


async def test_keyword_redirect_body_rejection_logs_omit_signed_target_query(
    tmp_path: Path,
) -> None:
    target = "https://example.org/article?signature=[REDACTED_SECRET]&token=[REDACTED_SECRET]"
    wrapper = "https://www.google.com/goto?url=" + quote(target, safe="")
    store = URLStore()
    provider = FakeKeywordSearchProvider(
        "web",
        [
            KeywordSearchHit(wrapper, snippet="Retained abstract", raw_content="Rejected body"),
            KeywordSearchHit(target, snippet="Later abstract", raw_content="Rejected body"),
            KeywordSearchHit(
                "https://example.org/empty?signature=[REDACTED_SECRET]",
                snippet="",
            ),
        ],
    )
    log_file = tmp_path / "debug.log"
    session = configure_debug_logging(log_file, stderr=StringIO())
    try:
        search = SearchExecutor(
            search_view=search_view(web_instance(provider)),
            store=store,
            result_writer=ResultWriter(tmp_path / "results"),
        )
        path = Path(await search.search(SearchRequest(keywords=("query",)), request_id="ac000001"))
    finally:
        session.close()

    assert json.loads(path.read_text()) == {
        "type": "web",
        "url": target,
        "abstract": "Retained abstract",
    }
    snapshot = store.get(normalize_url(target))
    assert snapshot is not None
    assert snapshot.raw_content == "Rejected body" and snapshot.content == ""
    assert snapshot.status is URLStatus.NEED_JUDGE
    assert store.get(normalize_url(wrapper)) is None
    logged = log_file.read_text()
    lines = logged.splitlines()
    for event, reason in [
        ("candidate_rejected", "empty_abstract"),
        ("candidate_rejected", "duplicate"),
    ]:
        assert any(f"event={event}" in line and f"reason={reason}" in line for line in lines)
    assert not any("event=body_rejected" in line for line in lines)
    assert not any("event=llm_stage_started" in line for line in lines)
    summary = [line for line in lines if "event=provider_candidates_summary" in line]
    assert len(summary) == 1
    assert "accepted=2" in summary[0] and "rejected=1" in summary[0] and "rewritten=1" in summary[0]
    assert "phase=staging" in summary[0]
    assert "[REDACTED_SECRET]" not in logged
    assert "signature=" not in logged and "token=" not in logged
    assert "Rejected body" not in logged and "Retained abstract" not in logged


@pytest.mark.parametrize("debug", [True, False])
async def test_private_search_failures_across_cli_and_daemon(
    debug: bool, caplog: pytest.LogCaptureFixture
) -> None:
    from tests.support.agent_cli import write_fake_cli
    from tests.support.unified_search import gateway_events, model_gateway

    attempts: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        attempts.append(body)
        message = request.headers["Authorization"] + request.content.decode()
        return httpx.Response(200, json={"error": {"type": "private-type", "message": message}})

    providers = {
        "main": [
            {"instance": "private", "extra_body": {"private-flag": "private-setting"}},
            {"instance": "web", "extra_body": {"private-feature": ["private-value"]}},
        ],
        "antigravity": [{"instance": "web"}, {"instance": "private"}],
    }
    with TemporaryDirectory(dir="/tmp") as directory, gateway_events() as events:
        home = Path(directory)
        paths = RuntimePaths.from_home(home)
        argv = home / "received"
        command = write_fake_cli(
            home,
            f"""
            with open({str(argv)!r}, "a") as output:
                print(json.dumps(sys.argv[1:]), file=output)
            print("private-stderr", sys.argv, file=sys.stderr)
            echo = json.dumps(sys.argv) if sys.argv[-1] == "private-agent" else repr(sys.argv)
            print("private-malformed", echo)
            if sys.argv[-1] == "private-agent":
                sys.exit(7)
            """,
        )
        stream = StringIO()
        session = configure_debug_logging(paths.debug_log_file, stderr=stream) if debug else None
        try:
            async with model_gateway(home, command, respond):
                for raw in (
                    '{"private-broken":',
                    '{"private-selector":[{}]}',
                    '{"main":[{"model":"private-legacy-model"}]}',
                    '{"antigravity":[{"instance":"private-unknown"}]}',
                    json.dumps(providers),
                ):
                    args = ["search", "--question", "private-question", "--providers", raw]
                    out, err = StringIO(), StringIO()
                    code = await run_command(
                        build_parser().parse_args(args), paths, stdout=out, stderr=err
                    )
                    assert code == 1 and not out.getvalue()
                    assert err.getvalue() and "private-" not in err.getvalue()
                assert err.getvalue() == "All search providers failed\n"
                assert not list(paths.results_dir.glob("*"))
        finally:
            if session is not None:
                session.close()

        assert len(attempts) == 4
        for model in ("private-model", "configured-default"):
            first, retry = [body for body in attempts if body["model"] == model]
            assert first == retry
            if model == "configured-default":
                assert first["private-feature"] == ["private-value"]
                assert "private-flag" not in first
            else:
                assert first["private-flag"] == "private-setting"
                assert "private-feature" not in first
        launches = [json.loads(line) for line in argv.read_text().splitlines()]
        assert sorted(args[-1] for args in launches) == ["assistant", "private-agent"]
        assert all(args[-2] == "--model" and "private-question" in args[1] for args in launches)

        logs = stream.getvalue() + caplog.text
        if debug:
            logs += paths.debug_log_file.read_text()
            terminal = [(rid, f) for rid, name, f in events if name == "search_call_finished"]
            assert len(terminal) == 4
            assert len({rid for rid, _ in terminal}) == 1 and terminal[0][0] is not None
            assert {
                (f["instance"], f["provider"], f["ordinal"], f["outcome"]) for _, f in terminal
            } == {
                ("private", "main", 0, "failure"),
                ("web", "main", 1, "failure"),
                ("web", "antigravity", 0, "failure"),
                ("private", "antigravity", 1, "failure"),
            }
            processes = [f for _, name, f in events if name == "agent_process_diagnostic"]
            assert sorted(f["exit_code"] for f in processes) == [0, 7]
            assert {f["reason"] for f in processes} == {"nonzero_exit", "invalid_json"}
            assert all(f["stdout_bytes"] > 0 and f["stderr_bytes"] > 0 for f in processes)
            assert sum(name == "provider_retrying" for _, name, _ in events) == 2
            previews = [f for _, name, f in events if name == "upstream_body_preview"]
            assert len(previews) == 6
            http = [f for f in previews if f["provider"] == "main"]
            assert sorted(f["instance"] for f in http) == ["private", "private", "web", "web"]
            for fields in http:
                assert fields["interface"] == "web"
                assert fields["request_body_preview"] is fields["response_body_preview"] is None
            agents = [f for f in previews if f["provider"] == "antigravity"]
            assert sorted(f["instance"] for f in agents) == ["private", "web"]
            assert all(f["stage"] == "agent_process" for f in agents)
            for fields in agents:
                assert fields["response_body_bytes"] > 0
                assert fields["response_body_preview"] is None
                assert not fields["response_preview_truncated"]
        else:
            assert not paths.debug_log_file.exists()
        for marker in (
            "private-credential",
            "private-stderr",
            "private-type",
            "private-flag",
            "private-setting",
            "private-feature",
            "private-value",
            "private-broken",
            "private-selector",
            "private-unknown",
            "private-legacy-model",
            "private-malformed",
            "--model",
            str(command),
        ):
            assert marker not in logs + repr(events)
        # Only the explicit Agent request preview may include the prompt.
        diagnostics = without_debug_body_previews(logs) + repr(
            [event for event in events if event[1] != "upstream_body_preview"]
        )
        assert "private-question" not in diagnostics
