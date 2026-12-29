"""Shared scalar, table and quota validation for configuration parsing."""

import math
from collections.abc import Mapping
from urllib.parse import urlsplit

import httpx

from ..credentials.rate_limit import ResolvedRatePolicy, ResolvedRateWindow
from ..errors import ConfigFailure, ErrorCode
from .diagnostics import ConfigIssue, Validation
from .diagnostics import diagnostic_text as diagnostic_text

WEB_ENDPOINT_KEYS = frozenset({"api_url", "search_api_url", "fetch_api_url"})
_NATIVE_INSTANCE_FIELDS = {"name", "interface", "enabled", "endpoint", "extra_body"}
_LIMIT_FIELDS = {"max_concurrency", "min_interval_seconds", "rate_limits"}
_AGENT_FIELDS = {"command", "timeout_seconds", "pass_env"} | _LIMIT_FIELDS
_CONNECTION_FIELDS = {"credentials", "credential_strategy", "use_proxy"}
_CREDENTIAL_FIELDS = (
    WEB_ENDPOINT_KEYS
    | _LIMIT_FIELDS
    | {"api_key_env", "contact_email_env", "api_key", "contact_email", "secret"}
    | {"default_max_concurrency"}
)
# Never interpolate arbitrary user-supplied keys in a configuration error.
_DIAGNOSTIC_FIELDS = (
    _AGENT_FIELDS
    | _CREDENTIAL_FIELDS
    | _CONNECTION_FIELDS
    | _NATIVE_INSTANCE_FIELDS
    | {"web", "academic", "fetch", "resolve", "processing"}
    | {
        "alias",
        "search",
        "instances",
        "model",
        "type",
        "protocol",
        "api_endpoint",
        "harness",
        "query_fields",
        "search_zone",
        "fetch_zone",
        "order",
        "search_limit",
        "search_highlights",
        "scrape_formats",
        "scrape_parsers",
        "max_results",
        "sort_by",
        "sort_order",
    }
)


def can_display_env_name(name: str) -> bool:
    # A misplaced value or URL must not be echoed. Lookup still uses the exact string.
    return name.isascii() and name.isidentifier()


def _config_error(message: str) -> ConfigFailure:
    return ConfigFailure(ErrorCode.CONFIG_ERROR, diagnostic_text(message))


def http_hostname(value: object) -> str | None:
    """Return the normalized hostname only for valid HTTP configuration URLs."""
    if isinstance(value, str) and value and not any(c.isspace() for c in value):
        try:
            parsed = urlsplit(value)
            if (
                parsed.scheme in {"http", "https"}
                and parsed.hostname
                and parsed.port != 0
                and httpx.URL(value).host
            ):
                return parsed.hostname
        except (ValueError, httpx.InvalidURL):
            pass
    return None


def _require_mapping(value: object, label: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise _config_error(f"{label} must be a table")
    return value


def _check_keys(
    table: Mapping[str, object],
    allowed: set[str],
    label: str,
    *,
    credential: bool = False,
    validation: Validation | None = None,
) -> None:
    if validation is None:
        validation = Validation("first")
    for position, key in enumerate(table):
        if key not in allowed:
            _unsupported_key(table, key, label, position, validation, credential=credential)


def _unsupported_key(
    table: Mapping[str, object],
    key: str,
    label: str,
    position: int,
    validation: Validation,
    *,
    credential: bool = False,
    allowed: set[str] | None = None,
) -> None:
    if key in validation.explained.get(label, set()):
        return
    if key not in _DIAGNOSTIC_FIELDS and allowed is not None:
        validation.unknown(label, position, allowed)
        return
    path = f"{label}.{key}" if key in _DIAGNOSTIC_FIELDS else label
    if key == "default_max_concurrency":
        validation.check(path, "removed", _reject_removed_default_limit, table, label)
        return
    if credential and key not in {"api_key_env", "contact_email_env"}:
        reason = f"{path} contains an unknown credential option"
    elif key in _DIAGNOSTIC_FIELDS:
        reason = f"{path} is not supported"
    else:
        reason = f"{label} contains an unknown config key"
    validation.add(ConfigIssue(path, "unknown_key", reason), position=position)


def _reject_removed_default_limit(table: Mapping[str, object], label: str) -> None:
    if "default_max_concurrency" in table:
        raise _config_error(
            f"{label}.default_max_concurrency was removed; configure explicit max_concurrency"
        )


def _required_string(table: Mapping[str, object], key: str, label: str) -> str:
    value = table.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _config_error(f"{label}.{key} must be a non-empty string")
    return value


def _positive_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise _config_error(f"{label} must be a positive integer")
    return value


def _positive_float(value: object, label: str) -> float:
    if isinstance(value, int | float) and not isinstance(value, bool) and value > 0:
        try:
            if math.isfinite(value):
                return float(value)
        except OverflowError:
            pass
    raise _config_error(f"{label} must be a positive number")


def _numeric_table(
    raw: object,
    path: str,
    validation: Validation,
    *,
    integers: tuple[str, ...],
    seconds: tuple[str, ...] = (),
) -> tuple[dict[str, int], dict[str, float]] | None:
    """Validate explicit fields in source order, leaving defaults to the caller."""
    table = validation.check(path, "table", _require_mapping, raw, path)
    if table is None:
        return None
    counts: dict[str, int] = {}
    durations: dict[str, float] = {}
    for index, (key, value) in enumerate(table.items()):
        if key in integers:
            label = f"{path}.{key}"
            count = validation.check(label, "positive_int", _positive_int, value, label)
            if count is not None:
                counts[key] = count
        elif key in seconds:
            label = f"{path}.{key}"
            duration = validation.check(label, "positive_float", _positive_float, value, label)
            if duration is not None:
                durations[key] = duration
        else:
            validation.unknown(path, index, (*integers, *seconds))
    if len(counts) + len(durations) != len(table):
        return None
    return counts, durations


class CredentialLimits:
    """Collect independent dimensions without applying an invalid policy to a quota."""

    def __init__(self) -> None:
        self.capacity: int | None = None
        self.interval: float | None = None
        self.windows: tuple[ResolvedRateWindow, ...] = ()
        self.valid = True

    def check(self, key: str, value: object, label: str, validation: Validation) -> None:
        path = f"{label}.{key}"
        before = validation.issue_count
        if key == "max_concurrency":
            self.capacity = validation.check(path, "positive_int", _positive_int, value, path)
        elif key == "min_interval_seconds":
            self.interval = validation.check(path, "positive_float", _positive_float, value, path)
        elif key == "rate_limits":
            self.windows = _rate_windows(value, path, validation)
        if validation.issue_count != before:
            self.valid = False

    @property
    def policy(self) -> ResolvedRatePolicy:
        return ResolvedRatePolicy(self.windows, self.interval)


def _rate_windows(
    value: object, label: str, validation: Validation
) -> tuple[ResolvedRateWindow, ...]:
    rows = validation.table_array(value, label)
    windows = []
    for index, row in enumerate(rows or ()):
        path = f"{label}[{index}]"
        fields = _numeric_table(
            row, path, validation, integers=("requests",), seconds=("period_seconds",)
        )
        if not isinstance(row, dict):
            continue
        for key in ("requests", "period_seconds"):
            if key not in row:
                missing = f"{path}.{key}"
                validation.add(ConfigIssue(missing, "required", f"{missing} is required"))
        if fields is not None and "requests" in row and "period_seconds" in row:
            counts, durations = fields
            windows.append(ResolvedRateWindow(counts["requests"], durations["period_seconds"]))
    return tuple(windows)


def _resolve_credential_limits(
    table: Mapping[str, object], label: str
) -> tuple[int | None, ResolvedRatePolicy]:
    validation = Validation("first")
    limits = CredentialLimits()
    for key, value in table.items():
        if key in _LIMIT_FIELDS:
            limits.check(key, value, label, validation)
    return limits.capacity, limits.policy
