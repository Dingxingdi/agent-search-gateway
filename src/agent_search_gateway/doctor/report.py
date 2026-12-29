"""Safe, renderable preflight results."""

from dataclasses import dataclass
from enum import StrEnum
from typing import TextIO

from ..config.diagnostics import ConfigNote, InstanceNote, MemberNote, StrategyNote, diagnostic_text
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


def _display_count(value: int) -> str:
    # Bound decimal conversion even for arbitrarily long hexadecimal TOML integers.
    return str(value) if value < 10**64 else "<too large to display>"


def _credential_limits_summary(credential: MemberNote) -> str:
    limit = credential.max_concurrency
    capacity = _display_count(limit) if limit is not None else "unlimited"
    policy = credential.rate_policy
    windows = ", ".join(
        f"{_display_count(window.requests)} requests/{window.period_seconds}s"
        for window in policy.windows
    )
    rate_limits = f"[{windows}]" if windows else "none"
    interval = (
        str(policy.min_interval_seconds) if policy.min_interval_seconds is not None else "none"
    )
    return f"max_concurrency={capacity}, rate_limits={rate_limits}, min_interval_seconds={interval}"


def configuration_detail(note: ConfigNote) -> DoctorCheck:
    if isinstance(note, InstanceNote):
        enabled = "true" if note.enabled else "false"
        detail = f"name={note.name}, enabled={enabled}, interface={note.interface}"
        if note.endpoint is not None:
            detail += f", endpoint={note.endpoint}"
    else:
        if isinstance(note, StrategyNote):
            detail = f"credential_strategy={note.strategy}"
        else:
            detail = _credential_limits_summary(note)
        if not note.active:
            detail += " (inactive)"
    return DoctorCheck(DoctorStatus.INFO, diagnostic_text(f"{note.path}: {detail}"))


def render_doctor(report: DoctorReport, stream: TextIO, *, verbose: bool = False) -> None:
    failures = 0
    for check in report.checks:
        if check.status is DoctorStatus.FAIL:
            failures += 1
        elif not verbose:
            continue
        message = normalize_log_reason(check.message, max_chars=1000)
        stream.write(f"[{check.status.value}] {message}\n")
    if failures:
        noun = "check" if failures == 1 else "checks"
        stream.write(f"[info] {failures} {noun} failed\n")
    else:
        stream.write("[ok] all checks passed\n")
