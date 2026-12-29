import asyncio
import socket
import stat
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from agent_search_gateway.doctor import DoctorCheck, DoctorStatus
from agent_search_gateway.doctor.checks import run_doctor
from agent_search_gateway.storage.paths import RuntimePaths
from tests.doctor._support import environment_name, write_instance_config

_GATEWAY_DIAGNOSTICS = (
    "daemon running",
    "daemon not running",
    "daemon socket is stale or refusing connections:",
    "daemon socket path is not a Unix socket:",
    "daemon socket did not respond in time:",
    "unable to inspect daemon socket:",
)


@pytest.fixture
def socket_directory() -> Iterator[Path]:
    with TemporaryDirectory(dir="/tmp", prefix="asg-doctor-") as directory:
        yield Path(directory)


def _entry_identity(path: Path) -> tuple[int, int, int]:
    entry = path.lstat()
    return entry.st_dev, entry.st_ino, stat.S_IFMT(entry.st_mode)


def _forbidden_connection(*args: object, **kwargs: object) -> None:
    raise AssertionError("doctor must not connect to the Gateway Unix socket")


@pytest.mark.parametrize("entry_type", ["missing", "live", "stale", "regular"])
async def test_doctor_is_independent_of_gateway_socket_state(
    socket_directory: Path, monkeypatch: pytest.MonkeyPatch, entry_type: str
) -> None:
    paths = RuntimePaths(
        socket_directory / "config.toml",
        socket_directory / "s.sock",
        socket_directory / "results",
    )
    write_instance_config(paths.config_file)
    config_bytes = paths.config_file.read_bytes()
    server: asyncio.AbstractServer | None = None
    writers: list[asyncio.StreamWriter] = []
    connections = 0

    def handler(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections
        connections += 1
        writers.append(writer)
        writer.close()

    try:
        if entry_type == "live":
            server = await asyncio.start_unix_server(handler, path=paths.socket_file)
        elif entry_type == "stale":
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
                stale.bind(str(paths.socket_file))
        elif entry_type == "regular":
            paths.socket_file.write_bytes(b"preserved ordinary file\x00")
        identity = None if entry_type == "missing" else _entry_identity(paths.socket_file)

        with monkeypatch.context() as guard:
            guard.setattr(
                asyncio.get_running_loop(), "create_unix_connection", _forbidden_connection
            )
            report = await run_doctor(paths, environ={environment_name(): "synthetic-value"})

        assert report.exit_code == 0
        assert not any(check.message.startswith(_GATEWAY_DIAGNOSTICS) for check in report.checks)
        assert report.checks == (
            DoctorCheck(DoctorStatus.OK, "configuration valid"),
            DoctorCheck(
                DoctorStatus.INFO,
                "providers.primary.instances[0]: name=processing, enabled=true, "
                "interface=processing, endpoint=chat_completions",
            ),
            DoctorCheck(
                DoctorStatus.INFO,
                "providers.primary.instances[1]: name=doctor-web, enabled=true, "
                "interface=web, endpoint=chat_completions",
            ),
            DoctorCheck(
                DoctorStatus.INFO,
                "providers.primary: credential_strategy=round_robin",
            ),
            DoctorCheck(DoctorStatus.OK, "providers.primary.credentials[0]: configuration valid"),
            DoctorCheck(
                DoctorStatus.INFO,
                "providers.primary.credentials[0]: max_concurrency=unlimited, "
                "rate_limits=none, min_interval_seconds=none",
            ),
            DoctorCheck(DoctorStatus.OK, f"environment variable {environment_name()} is set"),
            DoctorCheck(DoctorStatus.OK, f"directory writable: {paths.socket_file.parent}"),
            DoctorCheck(DoctorStatus.OK, f"directory is creatable: {paths.results_dir}"),
            DoctorCheck(DoctorStatus.OK, f"directory is creatable: {paths.logs_dir}"),
        )
        assert connections == 0
        if identity is None:
            assert not paths.socket_file.exists()
        else:
            assert _entry_identity(paths.socket_file) == identity
            assert identity[2] == (stat.S_IFREG if entry_type == "regular" else stat.S_IFSOCK)
        if entry_type == "regular":
            assert paths.socket_file.read_bytes() == b"preserved ordinary file\x00"
        if server is not None:
            assert server.is_serving()
        assert paths.config_file.read_bytes() == config_bytes
        assert not paths.results_dir.exists()
        assert not paths.logs_dir.exists()
        assert not paths.debug_log_file.exists()
    finally:
        if server is not None:
            server.close()
            await server.wait_closed()
        await asyncio.gather(*(writer.wait_closed() for writer in writers))
        paths.socket_file.unlink(missing_ok=True)


async def test_doctor_invalid_socket_parent_still_fails(
    socket_directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    occupied = socket_directory / "occupied"
    occupied.write_bytes(b"preserved parent")
    identity = _entry_identity(occupied)
    paths = RuntimePaths(
        socket_directory / "config.toml", occupied / "s.sock", socket_directory / "results"
    )
    write_instance_config(paths.config_file)

    with monkeypatch.context() as guard:
        guard.setattr(asyncio.get_running_loop(), "create_unix_connection", _forbidden_connection)
        report = await run_doctor(paths, environ={environment_name(): "synthetic-value"})

    assert report.exit_code == 1
    assert report.checks[0] == DoctorCheck(DoctorStatus.OK, "configuration valid")
    assert (
        DoctorCheck(DoctorStatus.FAIL, f"expected directory but found non-directory: {occupied}")
        in report.checks
    )
    assert (
        DoctorCheck(DoctorStatus.OK, f"directory is creatable: {paths.results_dir}")
        in report.checks
    )
    logs_check = next(
        check
        for check in report.checks
        if check.message.startswith(f"unable to inspect directory path: {paths.logs_dir}:")
    )
    assert logs_check.status is DoctorStatus.FAIL
    assert not any(check.message.startswith(_GATEWAY_DIAGNOSTICS) for check in report.checks)
    assert _entry_identity(occupied) == identity
    assert occupied.read_bytes() == b"preserved parent"
    assert not paths.results_dir.exists()


async def test_doctor_invalid_config_still_checks_directories_with_live_gateway(
    socket_directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths(
        socket_directory / "config.toml",
        socket_directory / "s.sock",
        socket_directory / "results",
    )
    paths.config_file.write_text("invalid = [", encoding="utf-8")
    config_bytes = paths.config_file.read_bytes()
    writers: list[asyncio.StreamWriter] = []
    connections = 0

    def handler(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections
        connections += 1
        writers.append(writer)
        writer.close()

    server = await asyncio.start_unix_server(handler, path=paths.socket_file)
    try:
        identity = _entry_identity(paths.socket_file)
        with monkeypatch.context() as guard:
            guard.setattr(
                asyncio.get_running_loop(), "create_unix_connection", _forbidden_connection
            )
            report = await run_doctor(paths, environ={})

        assert report.exit_code == 1
        assert report.checks[0].status is DoctorStatus.FAIL
        assert report.checks[0].message.startswith("config parse failed:")
        assert report.checks[1:] == (
            DoctorCheck(DoctorStatus.OK, f"directory writable: {paths.socket_file.parent}"),
            DoctorCheck(DoctorStatus.OK, f"directory is creatable: {paths.results_dir}"),
            DoctorCheck(DoctorStatus.OK, f"directory is creatable: {paths.logs_dir}"),
        )
        assert not any(check.message.startswith(_GATEWAY_DIAGNOSTICS) for check in report.checks)
        assert connections == 0
        assert _entry_identity(paths.socket_file) == identity
        assert server.is_serving()
        assert paths.config_file.read_bytes() == config_bytes
        assert not paths.results_dir.exists()
        assert not paths.logs_dir.exists()
        assert not paths.debug_log_file.exists()
    finally:
        server.close()
        await server.wait_closed()
        await asyncio.gather(*(writer.wait_closed() for writer in writers))
        paths.socket_file.unlink(missing_ok=True)
