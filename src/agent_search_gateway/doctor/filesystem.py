"""Probe existing or creatable directories without leaving runtime artifacts."""

import os
import secrets
from collections.abc import Callable
from pathlib import Path

from ..observability import normalize_log_reason
from .report import DoctorCheck, DoctorStatus

DirectoryProbe = Callable[[Path], DoctorCheck]


def probe_directory_writable(path: Path) -> DoctorCheck:
    candidate = path
    while True:
        try:
            candidate.lstat()
        except FileNotFoundError:
            parent = candidate.parent
            if parent == candidate:
                return DoctorCheck(
                    DoctorStatus.FAIL,
                    f"directory has no existing parent: {path}",
                )
            candidate = parent
            continue
        except OSError as exc:
            return DoctorCheck(
                DoctorStatus.FAIL,
                f"unable to inspect directory path: {path}: {_safe_os_reason(exc)}",
            )
        break

    if not candidate.is_dir():
        if candidate == path:
            return DoctorCheck(
                DoctorStatus.FAIL,
                f"expected directory but found non-directory: {path}",
            )
        return DoctorCheck(
            DoctorStatus.FAIL,
            f"directory cannot be created because parent is not a directory: {candidate}",
        )
    if candidate == path:
        return _probe_existing_directory(path, target=path)

    probed = _probe_existing_directory(candidate, target=path)
    if probed.status is DoctorStatus.OK:
        return DoctorCheck(DoctorStatus.OK, f"directory is creatable: {path}")
    return probed


def _probe_existing_directory(directory: Path, *, target: Path) -> DoctorCheck:
    probe_file = directory / f".agent-search-gateway-doctor-{secrets.token_hex(8)}"
    identity: os.stat_result | None = None
    result = DoctorCheck(DoctorStatus.OK, f"directory writable: {target}")
    try:
        descriptor = os.open(probe_file, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            identity = os.fstat(descriptor)
            payload = b"probe"
            if os.write(descriptor, payload) != len(payload):
                raise OSError("incomplete probe write")
            os.lseek(descriptor, 0, os.SEEK_SET)
            if os.read(descriptor, len(payload)) != payload:
                raise OSError("probe readback failed")
        finally:
            os.close(descriptor)
    except OSError as exc:
        result = DoctorCheck(
            DoctorStatus.FAIL,
            f"directory is not writable: {target}: {_safe_os_reason(exc)}",
        )
    if identity is not None:
        try:
            if not os.path.samestat(identity, probe_file.lstat()):
                raise OSError("probe file was replaced")
            probe_file.unlink()
        except OSError as exc:
            return DoctorCheck(
                DoctorStatus.FAIL,
                f"directory probe cleanup failed: {target}: {_safe_os_reason(exc)}",
            )
    return result


def _safe_os_reason(exc: OSError) -> str:
    return normalize_log_reason(str(exc) or type(exc).__name__, max_chars=300)
