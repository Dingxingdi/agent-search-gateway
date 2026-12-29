"""Read TOML and resolve retry and input limits."""

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ..credentials.retry import RetryPolicy
from ..errors import ConfigFailure, ErrorCode
from .validation import _config_error, _positive_float, _positive_int, _require_mapping


@dataclass(frozen=True, slots=True)
class ResolvedInputLimits:
    llm_request_body_bytes: int = 131072
    agent_prompt_bytes: int = 98304


def resolve_retry_policy(data: Mapping[str, object]) -> RetryPolicy:
    retry_table = _require_mapping(data.get("retry", {}), "retry")
    return RetryPolicy(
        max_attempts=_positive_int(retry_table.get("max_attempts", 3), "retry.max_attempts"),
        base_delay_seconds=_positive_float(
            retry_table.get("base_delay_seconds", 0.25),
            "retry.base_delay_seconds",
        ),
        max_delay_seconds=_positive_float(
            retry_table.get("max_delay_seconds", 2.0),
            "retry.max_delay_seconds",
        ),
        request_timeout_seconds=_positive_float(
            retry_table.get("request_timeout_seconds", 30.0),
            "retry.request_timeout_seconds",
        ),
    )


def resolve_input_limits(data: Mapping[str, object]) -> ResolvedInputLimits:
    table = _require_mapping(data.get("input_limits", {}), "input_limits")
    if set(table) - {"llm_request_body_bytes", "agent_prompt_bytes"}:
        raise _config_error(
            "input_limits only accepts llm_request_body_bytes and agent_prompt_bytes"
        )
    return ResolvedInputLimits(
        llm_request_body_bytes=_positive_int(
            table.get("llm_request_body_bytes", 131072), "input_limits.llm_request_body_bytes"
        ),
        agent_prompt_bytes=_positive_int(
            table.get("agent_prompt_bytes", 98304), "input_limits.agent_prompt_bytes"
        ),
    )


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
