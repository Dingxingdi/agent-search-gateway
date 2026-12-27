"""Shared scalar, table and quota validation for configuration parsing."""

import math
from collections.abc import Mapping

from ..credentials.rate_limit import ResolvedRatePolicy, ResolvedRateWindow
from ..errors import ConfigFailure, ErrorCode

WEB_ENDPOINT_KEYS = frozenset({"api_url", "search_api_url", "fetch_api_url"})
_NATIVE_INSTANCE_FIELDS = {"name", "interface", "enabled", "endpoint", "extra_body"}
_LIMIT_FIELDS = {"max_concurrency", "min_interval_seconds", "rate_limits"}
_CONNECTION_FIELDS = {"credentials", "credential_strategy", "use_proxy"}
_CREDENTIAL_FIELDS = (
    WEB_ENDPOINT_KEYS
    | _LIMIT_FIELDS
    | {"api_key_env", "contact_email_env", "api_key", "contact_email", "secret"}
    | {"default_max_concurrency"}
)
# Never interpolate arbitrary user-supplied keys in a configuration error.
_DIAGNOSTIC_FIELDS = (
    _CREDENTIAL_FIELDS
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
        "command",
        "pass_env",
        "harness",
        "timeout_seconds",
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


def diagnostic_text(text: str) -> str:
    """Keep printable names intact and escape controls only at the display boundary."""
    return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in text)


def can_display_env_name(name: str) -> bool:
    # A misplaced value or URL must not be echoed. Lookup still uses the exact string.
    return name.isascii() and name.isidentifier()


def _config_error(message: str) -> ConfigFailure:
    return ConfigFailure(ErrorCode.CONFIG_ERROR, diagnostic_text(message))


def _require_mapping(value: object, label: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise _config_error(f"{label} must be a table")
    return value


def _check_keys(
    table: Mapping[str, object], allowed: set[str], label: str, *, credential: bool = False
) -> None:
    _reject_removed_default_limit(table, label)
    for key in table:
        if key in allowed:
            continue
        if credential and key not in {"api_key_env", "contact_email_env"}:
            path = f"{label}.{key}" if key in _DIAGNOSTIC_FIELDS else label
            raise _config_error(f"{path} contains an unknown credential option")
        if key in _DIAGNOSTIC_FIELDS:
            raise _config_error(f"{label}.{key} is not supported")
        raise _config_error(f"{label} contains an unknown config key")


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


def _resolve_credential_limits(
    table: Mapping[str, object], label: str
) -> tuple[int | None, ResolvedRatePolicy]:
    capacity = (
        _positive_int(table["max_concurrency"], f"{label}.max_concurrency")
        if "max_concurrency" in table
        else None
    )
    return capacity, _resolve_rate_policy(table, label)


def _resolve_rate_policy(table: Mapping[str, object], label: str) -> ResolvedRatePolicy:
    raw_windows = table.get("rate_limits", [])
    if not isinstance(raw_windows, list):
        raise _config_error(f"{label}.rate_limits must be an array of tables")
    windows: list[ResolvedRateWindow] = []
    for index, raw_window in enumerate(raw_windows):
        window_label = f"{label}.rate_limits[{index}]"
        window = _require_mapping(raw_window, window_label)
        if set(window) - {"requests", "period_seconds"}:
            raise _config_error(f"{window_label} only accepts requests and period_seconds")
        for key in ("requests", "period_seconds"):
            if key not in window:
                raise _config_error(f"{window_label}.{key} is required")
        windows.append(
            ResolvedRateWindow(
                _positive_int(window["requests"], f"{window_label}.requests"),
                _positive_float(window["period_seconds"], f"{window_label}.period_seconds"),
            )
        )
    interval = (
        _positive_float(table["min_interval_seconds"], f"{label}.min_interval_seconds")
        if "min_interval_seconds" in table
        else None
    )
    return ResolvedRatePolicy(tuple(windows), interval)
