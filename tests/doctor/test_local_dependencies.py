"""Local dependency checks shared by doctor and foreground startup."""

import asyncio
import os
import socket
import ssl
import subprocess
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from agent_search_gateway.config.loader import load_toml
from agent_search_gateway.config.resolve import DependencyTargets, collect_config
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.requests import ShutdownRequest, StatusRequest
from agent_search_gateway.contracts.results import SuccessResponse
from agent_search_gateway.daemon.protocol import send_request
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.doctor import DoctorStatus, run_doctor
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.providers.agent.runner import AntigravityRunner
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from tests.doctor._support import environment_name, write_instance_config
from tests.support.agent_cli import write_fake_cli


def _agent_paths(home: Path, *members: str, enabled: bool = True) -> RuntimePaths:
    paths = RuntimePaths.from_home(home)
    write_instance_config(paths.config_file)
    with paths.config_file.open("a") as config:
        for fields in members:
            config.write(f"\n[[providers.antigravity.credentials]]\n{fields}\n")
        for name in ("one", "two"):
            config.write(
                f'\n[[providers.antigravity.instances]]\nname = "{name}"\n'
                f'interface = "web"\nenabled = {str(enabled).lower()}\n'
            )
    return paths


@pytest.fixture
def no_launch(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    spawn = AsyncMock(side_effect=AssertionError("unexpected subprocess"))
    popen = Mock(side_effect=AssertionError("unexpected Popen"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", spawn)
    monkeypatch.setattr(subprocess, "Popen", popen)
    yield
    spawn.assert_not_called()
    popen.assert_not_called()


async def _startup_failure(paths: RuntimePaths, env: dict[str, str]) -> str:
    daemon = ForegroundDaemon(paths, environ=env)
    with pytest.raises(ConfigFailure) as failure:
        await asyncio.wait_for(daemon.start(), timeout=3)
    assert failure.value.code is ErrorCode.CONFIG_ERROR
    assert failure.value.__cause__ is failure.value.__context__ is None
    assert not daemon.ready.is_set() and daemon._runtime is None
    assert not paths.socket_file.exists()
    return failure.value.message


@pytest.mark.usefixtures("no_launch")
async def test_second_missing_entry_blocks_start_without_running_the_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    marker = tmp_path / "ran"
    write_fake_cli(tmp_path / "bin", f"Path({str(marker)!r}).touch()")
    (tmp_path / "private-directory").mkdir()
    paths = _agent_paths(
        tmp_path, "", 'command = "private-missing"', 'command = "./private-directory"'
    )
    env = {environment_name(): "present", "PATH": "bin"}
    access = Mock(wraps=os.access)
    monkeypatch.setattr(os, "access", access)

    report = await run_doctor(paths, environ=env)
    errors = [check.message for check in report.checks if check.status is DoctorStatus.FAIL]
    assert report.exit_code == 1
    assert len(errors) == 2
    assert "providers.antigravity.credentials[1].command" in errors[0]
    assert "providers.antigravity.credentials[2].command" in errors[1]
    assert await _startup_failure(paths, env) == errors[0]
    checks = [c for c in access.call_args_list if c.args == (str(tmp_path / "bin/agy"), os.X_OK)]
    assert len(checks) == 2  # Once per command invocation even with two enabled instances.
    assert "private-" not in repr(report)
    assert not marker.exists()


@pytest.mark.usefixtures("no_launch")
@pytest.mark.parametrize("fault", ["permission", "directory", "lookup", "loop", "cwd"])
async def test_unusable_entry_is_a_safe_member_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    private = "private-entry"
    entry = tmp_path / private
    paths = _agent_paths(tmp_path, f'command = "{private}"')
    env = {environment_name(): "present", "PATH": str(tmp_path)}
    if fault == "lookup":
        lookup = Mock(side_effect=PermissionError("private-exception"))
        monkeypatch.setattr(os, "get_exec_path", lookup)
    elif fault == "cwd":
        monkeypatch.setattr(Path, "cwd", Mock(side_effect=PermissionError("private-exception")))
        env["PATH"] = "bin"
    elif fault == "permission":
        entry.touch(mode=0o600)
    elif fault == "directory":
        entry.mkdir()
    else:
        entry.symlink_to(entry)

    report = await run_doctor(paths, environ=env)
    message = await _startup_failure(paths, env)
    assert report.exit_code == 1
    assert "providers.antigravity.credentials[0].command" in message
    assert [c.message for c in report.checks if c.status is DoctorStatus.FAIL] == [message]
    assert "private-" not in repr(report)


@pytest.mark.usefixtures("no_launch")
async def test_doctor_retains_command_indices_for_partially_valid_active_rows(
    tmp_path: Path,
) -> None:
    paths = _agent_paths(
        tmp_path,
        'command = "private-command --flag"',
        'command = "private-missing"\npass_env = ["private-invalid?"]',
        "",
    )
    paths.config_file.write_text(
        paths.config_file.read_text().replace('interface = "web"\nenabled', "model = 0\nenabled")
    )
    report = await run_doctor(paths, environ={environment_name(): "present", "PATH": str(tmp_path)})
    failures = [c.message for c in report.checks if c.status is DoctorStatus.FAIL]
    assert any("instances[0].model" in item for item in failures)
    assert any("credentials[1].pass_env" in item for item in failures)
    assert [e for e in failures if ".command" in e][-2:] == [
        f"providers.antigravity.credentials[{i}].command: executable not found" for i in (1, 2)
    ]
    assert sum("credentials[0].command" in e for e in failures) == 1
    assert "private-" not in repr(report)


@asynccontextmanager
async def _running(daemon: ForegroundDaemon) -> AsyncIterator[Runtime]:
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        tasks.create_task(daemon.start())
        try:
            await daemon.ready.wait()
            assert daemon.paths.socket_file.is_socket()
            runtime = daemon._runtime
            assert isinstance(runtime, Runtime)
            yield runtime
        finally:
            await daemon.stop_for_test()
    assert not daemon.paths.socket_file.exists()


@pytest.mark.usefixtures("no_launch")
async def test_disabled_agent_performs_no_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _agent_paths(tmp_path, "", enabled=False)
    env = {environment_name(): "present", "PATH": str(tmp_path)}
    lookup = Mock(side_effect=AssertionError("disabled Agent lookup"))
    monkeypatch.setattr(os, "get_exec_path", lookup)
    assert (await run_doctor(paths, environ=env)).exit_code == 0
    daemon = ForegroundDaemon(paths, environ=env)
    async with _running(daemon):
        lookup.assert_not_called()


@pytest.mark.usefixtures("no_launch")
async def test_start_keeps_checked_entry_names_with_its_own_path_and_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "unrelated"))
    original = write_fake_cli(tmp_path / "bin", "raise AssertionError()")
    alias = original.with_name("private-alias")
    alias.symlink_to(original)
    spaced = write_fake_cli(tmp_path, "raise AssertionError()", name="private entry")
    paths = _agent_paths(
        tmp_path,
        "",
        'command = "private-alias"',
        'command = "bin/private-alias"',
        f'command = "{spaced}"',
    )
    env = {environment_name(): "present", "PATH": "missing:bin"}
    report = await run_doctor(paths, environ=env)
    assert report.exit_code == 0
    assert alias.name not in repr(report)
    assert spaced.name not in repr(report)
    daemon = ForegroundDaemon(paths, environ=env)
    env["PATH"] = ""
    async with _running(daemon) as runtime:
        monkeypatch.chdir(tmp_path / "bin")
        runner = runtime.bindings.search_view[InstanceKey("antigravity", "one")].target
        assert isinstance(runner, AntigravityRunner)
        for expected in (original, alias, alias, spaced):
            ticket = await runner.try_reserve()
            assert ticket is not None
            try:
                assert Path(ticket.member.adapter.command) == expected
            finally:
                await ticket.release()


async def test_removed_entry_after_start_uses_next_checked_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    marker = tmp_path / "launched"
    body = f"""
        Path({str(marker)!r}).touch()
        print(json.dumps({{"status": "SUCCESS", "response": Path(__file__).name}}))
    """
    first = write_fake_cli(tmp_path / "bin", body)
    backup = first.with_name("backup")
    backup.symlink_to(first.with_name("second"))
    write_fake_cli(first.parent, body, name="second")
    # A fresh PATH lookup would wrongly launch this replacement instead of failing over.
    replacement = write_fake_cli(tmp_path / "other", body)
    monkeypatch.setenv("PATH", str(replacement.parent))
    paths = _agent_paths(tmp_path, "", 'command = "backup"')
    env = {environment_name(): "present", "PATH": "bin"}
    async with _running(ForegroundDaemon(paths, environ=env)) as runtime:
        assert not marker.exists()
        first.unlink()
        monkeypatch.chdir(replacement.parent)
        runner = runtime.bindings.search_view[InstanceKey("antigravity", "one")].target
        assert isinstance(runner, AntigravityRunner)
        assert await runner(None, []) == "backup"
        assert marker.exists()


@pytest.mark.usefixtures("no_launch")
async def test_unset_and_empty_paths_do_not_consult_host_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    command = write_fake_cli(tmp_path / "bin", "raise AssertionError()")
    monkeypatch.setenv("PATH", str(command.parent))
    monkeypatch.setattr(os, "defpath", str(command.parent))
    paths = _agent_paths(tmp_path, "")
    env = {environment_name(): "present"}
    assert (await run_doctor(paths, environ=env)).exit_code == 0
    env["PATH"] = ""
    assert (await run_doctor(paths, environ=env)).exit_code == 1
    assert "credentials[0].command" in await _startup_failure(paths, env)


@pytest.fixture
def local_http(monkeypatch: pytest.MonkeyPatch, no_launch: None) -> Iterator[None]:
    names = ("http_proxy", "https_proxy", "all_proxy", "no_proxy", "ssl_cert_file", "ssl_cert_dir")
    for name in names:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    dns = Mock(side_effect=AssertionError("unexpected DNS lookup"))
    send = AsyncMock(side_effect=AssertionError("unexpected HTTP request"))
    monkeypatch.setattr(socket, "getaddrinfo", dns)
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    yield
    dns.assert_not_called()
    send.assert_not_called()


def _http_paths(
    home: Path, *, primary_proxy: bool = False, arxiv: bool = True, resolver: bool = True
) -> RuntimePaths:
    paths = RuntimePaths.from_home(home)
    write_instance_config(paths.config_file)
    config = paths.config_file.read_text().replace(
        "[providers.primary]", f"[providers.primary]\nuse_proxy = {str(primary_proxy).lower()}"
    )
    paths.config_file.write_text(
        config
        + f"""
        [providers.arxiv]
        use_proxy = false
        [[providers.arxiv.credentials]]
        [[providers.arxiv.instances]]
        name = "papers"
        interface = "academic"
        endpoint = "query"
        enabled = {str(arxiv).lower()}

        [providers.unpaywall]
        use_proxy = true
        [[providers.unpaywall.credentials]]
        contact_email_env = "TEST_CONTACT"
        [[providers.unpaywall.instances]]
        name = "doi"
        interface = "resolve"
        endpoint = "doi"
        enabled = {str(resolver).lower()}
        """
    )
    return paths


@pytest.mark.usefixtures("local_http")
@pytest.mark.parametrize(
    ("agent_first", "primary_proxy", "expected"),
    [
        (False, False, ("direct", "credentials[0].command", "proxy")),
        (False, True, ("proxy", "credentials[0].command", "direct")),
        (True, False, ("credentials[0].command", "direct", "proxy")),
    ],
)
async def test_preflight_keeps_first_http_mode_and_command_in_declaration_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent_first: bool,
    primary_proxy: bool,
    expected: tuple[str, ...],
) -> None:
    paths = _http_paths(tmp_path, primary_proxy=primary_proxy)
    agent = """
        [[providers.antigravity.credentials]]
        command = "private-missing"
        [[providers.antigravity.instances]]
        name = "search"
        interface = "web"
        enabled = true
    """
    config = paths.config_file.read_text()
    before = "[providers.primary]" if agent_first else "[providers.arxiv]"
    paths.config_file.write_text(config.replace(before, agent + before))
    env = {environment_name(): "present", "TEST_CONTACT": "test@example.org", "PATH": str(tmp_path)}
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "private-ca"))
    monkeypatch.setenv("HTTPS_PROXY", "unknown://private-proxy.invalid")

    result = collect_config(load_toml(paths.config_file), builtin_definitions(), env)
    assert result.config is not None
    assert result.targets == DependencyTargets.from_config(result.config)
    assert result.targets.http_modes == (primary_proxy, not primary_proxy)

    report = await run_doctor(paths, environ=env)
    failures = [c.message for c in report.checks if c.status is DoctorStatus.FAIL]
    assert len(failures) == 3
    for label, failure in zip(expected, failures, strict=True):
        assert label in failure
    assert await _startup_failure(paths, env) == failures[0]
    assert "private-" not in repr(report)


@pytest.mark.usefixtures("local_http")
async def test_mixed_http_modes_report_one_failure_per_active_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _http_paths(tmp_path)
    env = {environment_name(): "present", "TEST_CONTACT": "test@example.org"}
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "private-ca"))
    monkeypatch.setenv("HTTPS_PROXY", "unknown://user:private-pass@private-proxy.invalid")

    report = await run_doctor(paths, environ=env)
    failures = [c.message for c in report.checks if c.status is DoctorStatus.FAIL]
    assert len(failures) == 2
    assert "direct" in failures[0] and "TLS" in failures[0]
    assert "proxy" in failures[1]
    assert report.exit_code == 1
    assert await _startup_failure(paths, env) == failures[0]
    assert "private-" not in repr(report)


@pytest.mark.usefixtures("local_http")
@pytest.mark.parametrize("mode", ["direct", "proxy", "mixed"])
async def test_http_preflight_reuses_direct_context_and_closes_only_temporary_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    paths = _http_paths(
        tmp_path, primary_proxy=mode == "proxy", arxiv=mode != "proxy", resolver=mode != "direct"
    )
    env = {environment_name(): "present", "TEST_CONTACT": "test@example.org"}
    if mode == "direct":
        # The disabled resolver cannot trigger an environment-proxy check.
        monkeypatch.setenv("https_proxy", "invalid://private-proxy.invalid")
    else:
        monkeypatch.setenv("https_proxy", "http://proxy.invalid:3128")

    contexts: list[ssl.SSLContext] = []
    clients: list[httpx.AsyncClient] = []
    closed: list[httpx.AsyncClient] = []
    create_context = httpx.create_ssl_context
    initialize = httpx.AsyncClient.__init__
    close = httpx.AsyncClient.aclose

    def direct_context(**kwargs: Any) -> ssl.SSLContext:
        context = create_context(**kwargs)
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        contexts.append(context)
        return context

    def record_client(client: httpx.AsyncClient, **kwargs: Any) -> None:
        initialize(client, **kwargs)
        clients.append(client)
        limits = kwargs["limits"]
        assert limits.max_connections is None and limits.max_keepalive_connections == 20
        if client.trust_env:
            assert kwargs.keys() == {"limits"}
        else:
            assert kwargs["verify"] is contexts[-1]

    async def record_close(client: httpx.AsyncClient) -> None:
        closed.append(client)
        await close(client)

    monkeypatch.setattr(httpx, "create_ssl_context", direct_context)
    monkeypatch.setattr(httpx.AsyncClient, "__init__", record_client)
    monkeypatch.setattr(httpx.AsyncClient, "aclose", record_close)
    direct_checks = int(mode != "proxy")
    proxy_checks = int(mode != "direct")
    assert (await run_doctor(paths, environ=env)).exit_code == 0
    assert len(contexts) == direct_checks
    assert len(clients) == proxy_checks and closed == clients

    async with _running(ForegroundDaemon(paths, environ=env)):
        # Each invocation prepares the active modes independently.
        assert len(contexts) == 2 * direct_checks
        assert len(closed) == 2 * proxy_checks
        assert closed == clients[: len(closed)]
        assert all(client.is_closed and client.trust_env for client in closed)
        business = clients[len(closed) :]
        assert len(business) == (3 if mode == "mixed" else 2)
        assert all(not client.is_closed for client in business)
        assert sum(not client.trust_env for client in business) == (0 if mode == "proxy" else 2)
    assert len(closed) == len(clients) and set(closed) == set(clients)


@pytest.mark.usefixtures("local_http")
@pytest.mark.parametrize("fault", ["invalid-port", "missing-socks", "proxy-error", "invalid-ca"])
async def test_proxy_initialization_failure_is_safe_and_shared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    paths = _http_paths(tmp_path, primary_proxy=True, arxiv=False)
    env = {environment_name(): "present", "TEST_CONTACT": "test@example.org"}
    if fault == "invalid-port":
        monkeypatch.setenv("all_proxy", "http://private-user@proxy.invalid:private-port")
    elif fault == "invalid-ca":
        ca = tmp_path / "private-ca"
        ca.write_text("broken")
        monkeypatch.setenv("SSL_CERT_FILE", str(ca))
    else:
        error = ImportError if fault == "missing-socks" else httpx.ProxyError
        monkeypatch.setattr(httpx, "AsyncClient", Mock(side_effect=error("private-exception")))

    report = await run_doctor(paths, environ=env)
    failures = [c.message for c in report.checks if c.status is DoctorStatus.FAIL]
    assert len(failures) == 1 and "proxy" in failures[0]
    assert await _startup_failure(paths, env) == failures[0]
    assert "private-" not in repr(report)


@pytest.mark.usefixtures("local_http")
async def test_explicit_ca_file_precedes_invalid_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _http_paths(tmp_path)
    env = {environment_name(): "present", "TEST_CONTACT": "test@example.org"}
    ca = httpx.create_ssl_context(trust_env=False).get_ca_certs(binary_form=True)[0]
    bundle = tmp_path / "private-ca"
    bundle.write_text(ssl.DER_cert_to_PEM_cert(ca))
    monkeypatch.setenv("SSL_CERT_FILE", str(bundle))
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path / "missing"))

    assert (await run_doctor(paths, environ=env)).exit_code == 0
    async with _running(ForegroundDaemon(paths, environ=env)):
        assert paths.socket_file.is_socket()


@pytest.mark.usefixtures("local_http")
@pytest.mark.parametrize(("cancel", "close_failure"), [(True, False), (True, True), (False, True)])
async def test_start_joins_temporary_client_close_before_propagating_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    cancel: bool,
    close_failure: bool,
) -> None:
    paths = _http_paths(tmp_path, primary_proxy=True, arxiv=False)
    daemon = ForegroundDaemon(
        paths, environ={environment_name(): "present", "TEST_CONTACT": "test@example.org"}
    )
    started, resume = asyncio.Event(), asyncio.Event()
    close = httpx.AsyncClient.aclose
    closing: list[httpx.AsyncClient] = []

    async def slow_close(client: httpx.AsyncClient) -> None:
        closing.append(client)
        started.set()
        await resume.wait()
        await close(client)
        if close_failure:
            raise RuntimeError("private-close")

    build = AsyncMock(side_effect=AssertionError("unexpected business allocation"))
    monkeypatch.setattr(httpx.AsyncClient, "aclose", slow_close)
    monkeypatch.setattr(Runtime, "build", build)
    async with asyncio.timeout(3):
        task = asyncio.create_task(daemon.start())
        try:
            await started.wait()
            if cancel:
                task.cancel("cancel preparation")
                await asyncio.sleep(0)
                assert not task.done()
        finally:
            resume.set()
        if cancel:
            with pytest.raises(asyncio.CancelledError, match="cancel preparation"):
                await task
        else:
            with pytest.raises(
                ConfigFailure, match="Failed to initialize daemon runtime"
            ) as caught:
                await task
            assert caught.value.__cause__ is caught.value.__context__ is None
    assert len(closing) == 1 and closing[0].is_closed
    build.assert_not_awaited()
    assert not daemon.ready.is_set() and daemon._runtime is None
    assert not paths.socket_file.exists()
    assert "private-close" not in caplog.text
    events = [getattr(r, "gateway_event", None) for r in caplog.records]
    assert events.count("runtime_client_close_failed") == int(close_failure)


@pytest.mark.usefixtures("local_http")
async def test_live_socket_precedes_invalid_config_and_start_does_not_probe_health(
    tmp_path: Path,
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    with paths.config_file.open("a") as config:
        config.write(
            """
            [providers.open_websearch]
            credentials = [{}]
            [[providers.open_websearch.instances]]
            name = "search"
            interface = "web"
            endpoint = "search"
            enabled = true
            """
        )
    daemon = ForegroundDaemon(paths, environ={environment_name(): "fixture"})
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        group.create_task(daemon.start())
        try:
            await daemon.ready.wait()
            assert paths.socket_file.is_socket()
            paths.config_file.write_text("invalid TOML")
            duplicate = ForegroundDaemon(paths, environ={})
            with pytest.raises(ConfigFailure, match="already running"):
                await duplicate.start()
            assert not duplicate.ready.is_set() and duplicate._runtime is None
            status = await send_request(paths.socket_file, StatusRequest())
            assert isinstance(status, SuccessResponse)
            assert "open_websearch" in status.text
            assert await send_request(paths.socket_file, ShutdownRequest()) == SuccessResponse(
                "Daemon stopped."
            )
        finally:
            await daemon.stop_for_test()
    assert not paths.socket_file.exists() and daemon._runtime is None
