import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.doctor import (
    DoctorCheck,
    DoctorStatus,
    probe_directory_writable,
)
from agent_search_gateway.doctor.checks import run_doctor
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.storage.paths import RuntimePaths


def test_directory_probe_is_transient_for_existing_and_missing_directories(tmp_path: Path) -> None:
    existing = tmp_path / "existing"
    existing.mkdir()
    before = set(existing.iterdir())

    existing_check = probe_directory_writable(existing)
    assert existing_check.status is DoctorStatus.OK
    assert set(existing.iterdir()) == before

    missing = tmp_path / "missing" / "nested"
    missing_check = probe_directory_writable(missing)
    assert missing_check.status is DoctorStatus.OK
    assert not missing.exists()
    assert not missing.parent.exists()


def test_directory_probe_rejects_non_directory_without_mutation(tmp_path: Path) -> None:
    occupied = tmp_path / "occupied"
    occupied.write_text("unchanged", encoding="utf-8")

    check = probe_directory_writable(occupied)

    assert check.status is DoctorStatus.FAIL
    assert "non-directory" in check.message
    assert occupied.read_text(encoding="utf-8") == "unchanged"


def test_directory_probe_rejects_dangling_symlink_targets_and_parents(tmp_path: Path) -> None:
    dangling_target = tmp_path / "dangling-target"
    dangling_target.symlink_to(tmp_path / "missing-target", target_is_directory=True)

    target_check = probe_directory_writable(dangling_target)

    assert target_check.status is DoctorStatus.FAIL
    assert "non-directory" in target_check.message
    assert dangling_target.is_symlink()

    dangling_parent = tmp_path / "dangling-parent"
    dangling_parent.symlink_to(tmp_path / "missing-parent", target_is_directory=True)

    parent_check = probe_directory_writable(dangling_parent / "nested")

    assert parent_check.status is DoctorStatus.FAIL
    assert str(dangling_parent) in parent_check.message
    assert dangling_parent.is_symlink()


async def test_read_denied_still_checks_all_directories_without_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    paths.config_file.parent.mkdir(parents=True)
    paths.config_file.write_bytes(b"private-marker")
    health = AsyncMock(side_effect=AssertionError("unexpected health check"))
    monkeypatch.setattr("agent_search_gateway.doctor.checks._probe_open_websearch_health", health)
    denied = PermissionError("private-marker")
    with patch.object(Path, "open", autospec=True, side_effect=denied) as opened:
        report = await run_doctor(paths, environ={})
        opened.assert_called_once_with(paths.config_file, "rb")
        opened.reset_mock()
        with pytest.raises(ConfigFailure) as caught:
            await ForegroundDaemon(paths, environ={}).start()
        opened.assert_called_once_with(paths.config_file, "rb")

    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert caught.value.message == f"unable to read config file: {paths.config_file}"
    assert caught.value.__context__ is caught.value.__cause__ is None
    assert report.exit_code == 1
    assert report.checks[0] == DoctorCheck(DoctorStatus.FAIL, caught.value.message)
    assert report.checks[1:] == tuple(
        DoctorCheck(DoctorStatus.OK, f"directory is creatable: {path}")
        for path in (paths.socket_file.parent, paths.results_dir, paths.logs_dir)
    )
    assert paths.config_file.read_bytes() == b"private-marker"
    assert not paths.socket_file.exists()
    health.assert_not_called()


async def test_doctor_aggregates_directory_failures_and_leaves_no_runtime_artifacts(
    tmp_path: Path,
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    inspected: list[Path] = []

    def probe(path: Path) -> DoctorCheck:
        inspected.append(path)
        if path == paths.results_dir:
            return DoctorCheck(DoctorStatus.FAIL, f"synthetic directory failure: {path}")
        return DoctorCheck(DoctorStatus.OK, f"synthetic writable: {path}")

    report = await run_doctor(
        paths,
        environ={},
        directory_probe=probe,
    )

    assert inspected == [paths.socket_file.parent, paths.results_dir, paths.logs_dir]
    assert report.exit_code == 1
    assert any("synthetic directory failure" in check.message for check in report.checks)
    assert not paths.results_dir.exists()
    assert not paths.logs_dir.exists()
    assert not paths.debug_log_file.exists()
    assert not paths.socket_file.exists()


def test_doctor_directory_probe_cleanup_failure_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "probe-directory"
    directory.mkdir()
    original_unlink = Path.unlink
    owned_probes: set[Path] = set()

    def fail_probe_unlink(path: Path, *, missing_ok: bool = False) -> None:
        if path.parent == directory and path.name.startswith(".agent-search-gateway-doctor-"):
            owned_probes.add(path)
            raise PermissionError("synthetic cleanup\nfailure\t" + "x" * 400)
        original_unlink(path, missing_ok=missing_ok)

    try:
        with monkeypatch.context() as guard:
            guard.setattr(Path, "unlink", fail_probe_unlink)
            check = probe_directory_writable(directory)

        assert check.status is DoctorStatus.FAIL
        prefix = f"directory probe cleanup failed: {directory}: "
        assert check.message == prefix + "permission denied"
        (probe,) = owned_probes
        assert probe.read_bytes() == b"probe"
    finally:
        for probe in owned_probes:
            original_unlink(probe, missing_ok=True)
    assert list(directory.iterdir()) == []


def test_probe_leaves_replaced_entry_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = os.write
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"foreign file")

    def replace_probe(fd: int, data: bytes) -> int:
        (probe,) = tmp_path.glob(".agent-search-gateway-doctor-*")
        replacement.replace(probe)
        return write(fd, data)

    with monkeypatch.context() as guard:
        guard.setattr(os, "write", replace_probe)
        check = probe_directory_writable(tmp_path)
    assert check.status is DoctorStatus.FAIL
    assert "probe file was replaced" in check.message
    (preserved,) = tmp_path.iterdir()
    assert preserved.read_bytes() == b"foreign file"


def test_probe_detects_failed_readback_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as guard:
        guard.setattr(os, "read", lambda fd, size: b"")
        check = probe_directory_writable(tmp_path)
    assert check.status is DoctorStatus.FAIL
    assert "readback failed" in check.message
    assert list(tmp_path.iterdir()) == []


def test_probe_keeps_existing_file_on_name_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    existing = tmp_path / ".agent-search-gateway-doctor-collision"
    existing.write_bytes(b"foreign file")
    monkeypatch.setattr(
        "agent_search_gateway.doctor.filesystem.secrets.token_hex", lambda n: "collision"
    )

    check = probe_directory_writable(tmp_path / "missing" / "nested")

    assert check.status is DoctorStatus.FAIL
    assert "creation failed" in check.message and "EEXIST" in check.message
    assert list(tmp_path.iterdir()) == [existing]
    assert existing.read_bytes() == b"foreign file"


@pytest.mark.parametrize("operation", ["write", "read"])
def test_probe_reports_safe_operation_failures_and_cleans_up(
    tmp_path: Path, operation: str
) -> None:
    with patch.object(os, operation, side_effect=OSError("private-reason")):
        check = probe_directory_writable(tmp_path)
    stage = "write" if operation == "write" else "readback"
    assert check == DoctorCheck(
        DoctorStatus.FAIL, f"directory probe {stage} failed: {tmp_path}: OS error"
    )
    assert list(tmp_path.iterdir()) == []


def test_probe_detects_short_write_and_cleans_up(tmp_path: Path) -> None:
    with patch.object(os, "write", return_value=1):
        check = probe_directory_writable(tmp_path)
    assert check.status is DoctorStatus.FAIL
    assert "write failed" in check.message
    assert list(tmp_path.iterdir()) == []


def test_probe_handles_failure_inspecting_directory_type(tmp_path: Path) -> None:
    with patch.object(Path, "is_dir", side_effect=PermissionError("private-reason")):
        check = probe_directory_writable(tmp_path)
    assert check == DoctorCheck(
        DoctorStatus.FAIL, f"unable to inspect directory path: {tmp_path}: permission denied"
    )
    assert list(tmp_path.iterdir()) == []
