"""Probe existing or creatable directories without leaving runtime artifacts."""

import errno
import os
import secrets
from collections.abc import Callable
from pathlib import Path

from .report import DoctorCheck, DoctorStatus

DirectoryProbe = Callable[[Path], DoctorCheck]


def probe_directory_writable(path: Path) -> DoctorCheck:
    candidate = path
    while True:
        try:
            candidate.lstat()
            is_directory = candidate.is_dir()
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

    if not is_directory:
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
    try:
        descriptor = os.open(probe_file, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as exc:
        return DoctorCheck(
            DoctorStatus.FAIL, f"directory probe creation failed: {target}: {_safe_os_reason(exc)}"
        )

    failures: list[str] = []
    try:
        stage = "write"
        payload = b"probe"
        if os.write(descriptor, payload) != len(payload):
            failures.append(f"directory probe write failed: {target}: incomplete write")
        else:
            stage = "readback"
            os.lseek(descriptor, 0, os.SEEK_SET)
            if os.read(descriptor, len(payload)) != payload:
                failures.append(f"directory probe readback failed: {target}: content mismatch")
    except OSError as exc:
        failures.append(f"directory probe {stage} failed: {target}: {_safe_os_reason(exc)}")
    finally:
        # Keep the inode alive until we have checked and removed our own entry.
        try:
            if os.path.samestat(os.fstat(descriptor), probe_file.lstat()):
                probe_file.unlink()
            else:
                failures.append(
                    f"directory probe cleanup failed: {target}: probe file was replaced"
                )
        except OSError as exc:
            failures.append(f"directory probe cleanup failed: {target}: {_safe_os_reason(exc)}")
        finally:
            try:
                os.close(descriptor)
            except OSError as exc:
                failures.append(f"directory probe close failed: {target}: {_safe_os_reason(exc)}")
    if failures:
        return DoctorCheck(DoctorStatus.FAIL, "; ".join(failures))
    return DoctorCheck(DoctorStatus.OK, f"directory writable: {target}")


def _safe_os_reason(exc: OSError) -> str:
    if isinstance(exc, PermissionError):
        return "permission denied"
    return errno.errorcode.get(exc.errno, "OS error") if exc.errno is not None else "OS error"
