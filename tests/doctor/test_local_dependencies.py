"""Executable dependency checks shared by doctor and foreground startup."""

import asyncio
import os
import subprocess
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.doctor import DoctorStatus, run_doctor
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.providers.agent.runner import AntigravityRunner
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
    assert "private" not in repr(report)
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
