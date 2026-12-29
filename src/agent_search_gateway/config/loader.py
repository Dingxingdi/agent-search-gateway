"""Read TOML and resolve retry and input limits."""

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ..credentials.retry import RetryPolicy
from ..errors import ConfigFailure, ErrorCode
from .diagnostics import Validation
from .validation import _config_error, _numeric_table


@dataclass(frozen=True, slots=True)
class ResolvedInputLimits:
    llm_request_body_bytes: int = 131072
    agent_prompt_bytes: int = 98304


def _retry_policy(raw: object, validation: Validation) -> RetryPolicy | None:
    fields = _numeric_table(
        raw,
        "retry",
        validation,
        integers=("max_attempts",),
        seconds=("base_delay_seconds", "max_delay_seconds", "request_timeout_seconds"),
    )
    if fields is None:
        return None
    counts, seconds = fields
    return RetryPolicy(
        max_attempts=counts.get("max_attempts", 3),
        base_delay_seconds=seconds.get("base_delay_seconds", 0.25),
        max_delay_seconds=seconds.get("max_delay_seconds", 2.0),
        request_timeout_seconds=seconds.get("request_timeout_seconds", 30.0),
    )


def _input_limits(raw: object, validation: Validation) -> ResolvedInputLimits | None:
    fields = _numeric_table(
        raw,
        "input_limits",
        validation,
        integers=("llm_request_body_bytes", "agent_prompt_bytes"),
    )
    if fields is None:
        return None
    counts, _ = fields
    return ResolvedInputLimits(**counts)


def validate_globals(
    data: Mapping[str, object], validation: Validation
) -> tuple[RetryPolicy | None, ResolvedInputLimits | None]:
    # Only omitted tables may take defaults. Keep the declared tables in TOML order.
    names = dict.fromkeys((*data, "retry", "input_limits"))
    for name in names:
        if name == "retry":
            retry = _retry_policy(data.get(name, {}), validation)
        elif name == "input_limits":
            limits = _input_limits(data.get(name, {}), validation)
    return retry, limits


def resolve_retry_policy(data: Mapping[str, object]) -> RetryPolicy:
    policy = _retry_policy(data.get("retry", {}), Validation("first"))
    assert policy is not None
    return policy


def resolve_input_limits(data: Mapping[str, object]) -> ResolvedInputLimits:
    limits = _input_limits(data.get("input_limits", {}), Validation("first"))
    assert limits is not None
    return limits


def load_toml(path: Path) -> dict[str, object]:
    try:
        with path.open("rb") as handle:
            return tomllib.load(handle)
    except FileNotFoundError:
        error = _config_error(f"config file not found: {path}")
    except OSError:
        error = _config_error(f"unable to read config file: {path}")
    except UnicodeDecodeError:
        error = _parse_error("invalid UTF-8")
    except RecursionError:
        error = _parse_error("TOML nested too deeply")
    except tomllib.TOMLDecodeError as exc:
        # Older interpreters only supply a message, which may contain raw TOML.
        line = getattr(exc, "lineno", None)
        column = getattr(exc, "colno", None)
        detail = "invalid TOML"
        if type(line) is int and type(column) is int and line > 0 and column > 0:
            detail += f" at line {line}, column {column}"
        error = _parse_error(detail)
    except ValueError:
        # For example, integers exceeding the interpreter's digit limit.
        error = _parse_error("invalid TOML")
    # Leave the handler before raising so private data cannot leak through __context__.
    raise error


def _parse_error(detail: str) -> ConfigFailure:
    return ConfigFailure(
        ErrorCode.CONFIG_ERROR, f"failed to load config: {detail}", reason="toml_parse"
    )
