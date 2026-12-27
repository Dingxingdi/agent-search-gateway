"""Small, allowlisted provider diagnostics; never inspect arbitrary payloads."""

import asyncio
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace

from ..errors import ExecutionFailure
from .redaction import SecretRedactor

DIAGNOSTIC_TEXT_LIMITS = (
    ("upstream_code", 128),
    ("upstream_status", 128),
    ("upstream_type", 128),
    ("upstream_message", 512),
)

CANDIDATE_REJECTION_REASONS = frozenset(
    {
        "missing_url",
        "invalid_url",
        "missing_required_field",
        "invalid_record",
        "invalid_record_shape",
        "unsupported_scheme",
        "recognized_invalid_redirect",
        "decode_error",
        "empty_abstract",
        "judge_execution_failed",
        "duplicate",
        "missing_title",
        "missing_source_id",
        "invalid_identifier",
        "identifier_conflict",
        "invalid_date",
        "invalid_landing_url",
    }
)


def safe_rejection_counts(value: object) -> dict[str, int] | None:
    """Snapshot only a bounded mapping of known reasons and nonnegative counts."""
    if not isinstance(value, Mapping) or len(value) > len(CANDIDATE_REJECTION_REASONS):
        return None
    counts: dict[str, int] = {}
    for reason, count in value.items():
        if (
            type(reason) is not str
            or reason not in CANDIDATE_REJECTION_REASONS
            or type(count) is not int
            or count < 0
        ):
            return None
        counts[reason] = count
    return counts


@dataclass(frozen=True, slots=True, repr=False)
class DiagnosticText:
    """Selected upstream scalar text, rendered only with the active redactor."""

    text: str
    max_chars: int
    _original_size: tuple[int, int] | None = None

    def __post_init__(self) -> None:
        if type(self.text) is not str:
            raise TypeError("diagnostic text must be a string")
        if type(self.max_chars) is not int or not 1 <= self.max_chars <= 512:
            raise ValueError("diagnostic text limit must be between 1 and 512")
        if self._original_size is not None and (
            type(self._original_size) is not tuple
            or len(self._original_size) != 2
            or any(type(n) is not int or n < 0 for n in self._original_size)
        ):
            raise ValueError("diagnostic size must contain two nonnegative counts")

    @property
    def original_size(self) -> tuple[int, int]:
        return self._original_size or (len(self.text), len(self.text.encode("utf-8")))

    def redacted(self, redactor: SecretRedactor) -> "DiagnosticText":
        """Keep only the original character and byte counts when removing reflected secrets."""
        text = redactor.redact(self.text)
        if text == self.text:
            return self
        return replace(self, text=text, _original_size=self.original_size)

    def __repr__(self) -> str:
        return "<DiagnosticText>"

    __str__ = __repr__


_COUNT_FIELDS = frozenset(
    {
        "response_bytes",
        "stdout_bytes",
        "stderr_bytes",
        "received",
        "accepted",
        "rejected",
        "rewritten",
        "processed",
        "unprocessed",
    }
)
_CLASSIFICATIONS = {
    "category": frozenset(
        {
            "unknown",
            "provider_response",
            "transport",
            "http_status",
            "decode",
            "invalid_envelope",
            "protocol",
            "timeout",
            "cancelled",
            "spawn",
            "nonzero_exit",
            "invalid_json",
            "empty_output",
            "output_limit",
        }
    ),
    "semantic_result": frozenset(
        {"success", "error", "unknown", "empty", "no_match", "accepted", "semantic_failure"}
    ),
    "response_kind": frozenset({"object", "array", "json", "xml", "text", "empty", "unknown"}),
    "phase": frozenset({"adapter", "staging"}),
}
_MEDIA_TYPE = re.compile(r"[a-zA-Z0-9!#$&^_.+-]+/[a-zA-Z0-9!#$&^_.+-]+\Z")
_FAILURE_FIELDS = frozenset(
    {
        "status",
        "http_status",
        "response_bytes",
        "content_type",
        "upstream_status",
        "upstream_type",
        "upstream_code",
        "upstream_message",
        "semantic_result",
        "response_kind",
        "exit_code",
        "stdout_bytes",
        "stderr_bytes",
    }
)


_FAILURE_REASONS = frozenset(
    {
        "spawn_failure",
        "argument_limit",
        "input_budget_unfit",
        "rate_limit_wait_timeout",
        "nonzero_exit",
        "terminal_status_failure",
        "invalid_json",
        "upstream_protocol_error",
        "empty_response",
        "invalid_markdown",
        "timeout",
        "output_limit",
        "cancelled",
        "execution_failure",
        "judge_execution_failed",
        "invalid_results_envelope",
        "empty_raw_content",
        "no_matching_result",
        "invalid_data_envelope",
        "missing_data_envelope",
        "invalid_envelope",
        "invalid_best_location",
        "invalid_locations",
    }
)


def safe_failure_reason(exc: BaseException) -> str:
    """Keep only stable local reasons; arbitrary upstream text is not a reason code."""
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    if isinstance(exc, ExecutionFailure):
        reason = exc.reason
        if type(reason) is str and reason in _FAILURE_REASONS:
            return reason
    return "execution_failure"


def safe_diagnostic_fields(
    fields: Mapping[str, object], *, private_options: bool = False
) -> dict[str, object]:
    """Select validated response diagnostics; event identity stays with the caller."""
    try:
        return _select_diagnostic_fields(fields, private_options=private_options)
    except Exception:
        return {}


def _select_diagnostic_fields(
    fields: Mapping[str, object], *, private_options: bool
) -> dict[str, object]:
    selected: dict[str, object] = {}
    for name in _COUNT_FIELDS:
        value = fields.get(name)
        if type(value) is int and value >= 0:
            selected[name] = value
    for name in ("status", "http_status"):
        value = fields.get(name)
        if type(value) is int and 100 <= value <= 599:
            selected[name] = value
    for name, allowed in _CLASSIFICATIONS.items():
        value = fields.get(name)
        if type(value) is str and value in allowed:
            selected[name] = value
    counts = safe_rejection_counts(fields.get("rejection_counts"))
    if counts is not None:
        selected["rejection_counts"] = counts
    # Even well-formed media types and short provider codes can echo user options.
    if private_options:
        return selected
    value = fields.get("exit_code")
    if type(value) is int:
        selected["exit_code"] = value
    value = fields.get("content_type")
    if type(value) is str:
        media_type = value.partition(";")[0].strip()
        if len(media_type) <= 127 and _MEDIA_TYPE.fullmatch(media_type):
            selected["content_type"] = media_type.lower()
    for name, limit in DIAGNOSTIC_TEXT_LIMITS:
        value = fields.get(name)
        if type(value) is DiagnosticText:
            selected[name] = replace(value, max_chars=min(limit, value.max_chars))
        elif type(value) is str:
            selected[name] = DiagnosticText(value, limit)
        elif type(value) is int and name != "upstream_message":
            selected[name] = DiagnosticText(str(value), limit)
    return selected


def best_effort_diagnostics(
    extractor: Callable[[], Mapping[str, object]], *, private_options: bool = False
) -> dict[str, object]:
    """Contain ordinary diagnostic-only failures, while allowing cancellation through."""
    try:
        return safe_diagnostic_fields(extractor(), private_options=private_options)
    except Exception:
        return {}


def diagnostic_fields_from_failure(
    exc: BaseException, *, private_options: bool = False
) -> dict[str, object]:
    """Read known failure metadata; category and other terminal-owner fields stay out."""
    if not isinstance(exc, ExecutionFailure):
        return {}
    fields = best_effort_diagnostics(lambda: exc.diagnostics, private_options=private_options)
    return {name: value for name, value in fields.items() if name in _FAILURE_FIELDS}


@dataclass(slots=True)
class CandidateCounts:
    """One response's local candidate partition, including unfinished strict parses."""

    received: int
    accepted: int = field(default=0, init=False)
    rewritten: int = field(default=0, init=False)
    _rejection_counts: dict[str, int] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        if type(self.received) is not int or self.received < 0:
            raise ValueError("received must be a nonnegative integer")

    @property
    def rejected(self) -> int:
        return sum(self._rejection_counts.values())

    @property
    def processed(self) -> int:
        return self.accepted + self.rejected

    @property
    def unprocessed(self) -> int:
        return self.received - self.processed

    @property
    def rejection_counts(self) -> dict[str, int]:
        return dict(self._rejection_counts)

    def accept(self, *, rewritten: bool = False) -> None:
        self._check_remaining()
        if type(rewritten) is not bool:
            raise ValueError("rewritten must be a boolean")
        if rewritten:
            self.record_rewrite()
        self.accepted += 1

    def record_rewrite(self) -> None:
        """Record URL transformation independently of the candidate's eventual outcome."""
        self._check_remaining()
        if self.rewritten >= self.received:
            raise ValueError("all received candidates have already been rewritten")
        self.rewritten += 1

    def reject(self, reason: str) -> None:
        self._check_remaining()
        if type(reason) is not str or reason not in CANDIDATE_REJECTION_REASONS:
            raise ValueError("unknown candidate rejection reason")
        self._rejection_counts[reason] = self._rejection_counts.get(reason, 0) + 1

    def _check_remaining(self) -> None:
        if self.processed >= self.received:
            raise ValueError("all received candidates have already been processed")

    def as_fields(self) -> dict[str, object]:
        return {
            "received": self.received,
            "accepted": self.accepted,
            "rejected": self.rejected,
            "rejection_counts": self.rejection_counts,
            "rewritten": self.rewritten,
            "processed": self.processed,
            "unprocessed": self.unprocessed,
        }
