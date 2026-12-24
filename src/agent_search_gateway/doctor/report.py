"""Safe, renderable preflight results."""

from dataclasses import dataclass
from enum import StrEnum
from typing import TextIO

from ..observability import normalize_log_reason


class DoctorStatus(StrEnum):
    OK = "ok"
    INFO = "info"
    FAIL = "fail"


@dataclass(frozen=True, slots=True)
class DoctorCheck:
    status: DoctorStatus
    message: str


@dataclass(frozen=True, slots=True)
class DoctorReport:
    checks: tuple[DoctorCheck, ...]

    @property
    def exit_code(self) -> int:
        return 1 if any(check.status is DoctorStatus.FAIL for check in self.checks) else 0


def render_doctor(report: DoctorReport, stream: TextIO) -> None:
    for check in report.checks:
        message = normalize_log_reason(check.message, max_chars=1000)
        stream.write(f"[{check.status.value}] {message}\n")
