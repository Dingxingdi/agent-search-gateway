"""Private support for the DeepSeek tools on Vercel AI Gateway."""

import json
import logging
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from ipaddress import ip_address
from types import MappingProxyType
from typing import Literal

import httpx

from ....contracts.options import OptionError, strict_json_loads
from ....errors import ConfigFailure, ErrorCode, ExecutionFailure
from ....observability import SecretValue, log_event
from ...response import ResponseContext
from ..web_common import JsonRequester, failure, parser_diagnostics

Stage = Literal["search", "fetch"]

_HOST = "ai-gateway.vercel.sh"
_ORIGIN = f"https://{_HOST}"
_ENDPOINT = f"{_ORIGIN}/v4/ai/language-model"
_MODELS = ("recursive/flint-v1.1", "nvidia/nemotron-3.5-lightning-free")
_TOOLS = MappingProxyType(
    {"search": ("deepseek_search", "query"), "fetch": ("deepseek_fetch", "url")}
)


def uses_gateway(api_url: str) -> bool:
    """Recognize the gateway by HTTPX host, then validate the unnormalized origin."""
    try:
        host = httpx.URL(api_url).raw_host.lower()
    except (httpx.InvalidURL, ValueError):
        # Raise outside the handler to avoid retaining a rejected URL in the exception chain.
        pass
    else:
        if host != _HOST.encode("ascii"):
            return False
        if re.fullmatch(rf"{re.escape(_ORIGIN)}(?::443)?/?", api_url, re.ASCII | re.IGNORECASE):
            return True
    raise ConfigFailure(
        ErrorCode.CONFIG_ERROR, f"DeepSeek Vercel credentials require the origin {_ORIGIN}"
    )


def _is_ip_address(value: object) -> bool:
    if not isinstance(value, str) or "%" in value:
        return False
    try:
        ip_address(value)
    except ValueError:
        return False
    return True


def _search_error(parameters: Mapping[str, object]) -> str | None:
    if parameters.keys() - {"query", "ori_question", "count", "localization"}:
        return "unsupported DeepSeek gateway parameters"
    if "ori_question" in parameters and not isinstance(parameters["ori_question"], str):
        return "invalid DeepSeek gateway question"
    if "count" in parameters:
        count = parameters["count"]
        if type(count) is not int or not 1 <= count <= 50:
            return "invalid DeepSeek gateway count"
    if "localization" in parameters and not _is_ip_address(parameters["localization"]):
        return "invalid DeepSeek gateway localization"
    return None


def validate_search_options(fields: Mapping[str, object], kind: str) -> None:
    if kind == "vercel" and (error := _search_error(fields)):
        raise OptionError(error)


def validate_fetch_options(fields: Mapping[str, object], kind: str) -> None:
    if kind == "vercel" and fields:
        raise OptionError("unsupported DeepSeek gateway parameters")


def _search_args(
    parameters: Mapping[str, object], *, provider: str, query: str
) -> dict[str, object]:
    if error := _search_error(parameters):
        raise failure(provider, "search", error)
    args: dict[str, object] = {"query": query, "needContent": False}
    if "ori_question" in parameters:
        args["oriQuestion"] = parameters["ori_question"]
    for key in ("count", "localization"):
        if key in parameters:
            args[key] = parameters[key]
    return args


async def request_tool(
    http: JsonRequester,
    *,
    provider: str,
    member_key: SecretValue,
    stage: Stage,
    parameters: Mapping[str, object],
) -> dict[str, object]:
    """Send one pinned tool request. The gateway owns model fallback."""
    tool_name, field = _TOOLS[stage]
    target = parameters.get(field)
    if not isinstance(target, str) or (stage == "fetch" and parameters.keys() != {"url"}):
        raise failure(provider, stage, "unsupported DeepSeek gateway parameters")
    args = (
        _search_args(parameters, provider=provider, query=target)
        if stage == "search"
        else {"url": target}
    )

    def headers() -> dict[str, str]:
        return {
            "Authorization": f"Bearer {member_key.reveal()}",
            "ai-gateway-auth-method": "api-key",
            "ai-gateway-protocol-version": "0.0.1",
            "ai-language-model-specification-version": "4",
            "ai-language-model-id": _MODELS[0],
            "ai-language-model-streaming": "false",
        }

    prompt = (
        f"Call {tool_name} exactly once with {field} {json.dumps(target, ensure_ascii=False)}. "
        "Then acknowledge briefly."
    )
    tool = {
        "type": "provider",
        "id": f"gateway.{tool_name}",
        "name": tool_name,
        "args": args,
    }
    envelope = await http.request_json(
        "POST",
        _ENDPOINT,
        stage=stage,
        headers=headers,
        json_body={
            "prompt": [{"role": "user", "content": [{"type": "text", "text": prompt}]}],
            "tools": [tool],
            "toolChoice": {"type": "required"},
            "maxOutputTokens": 3072,
            "providerOptions": {"gateway": {"has": ["tool-use"], "models": list(_MODELS[1:])}},
        },
        response_diagnostics=lambda response: _observe(response, provider=provider, stage=stage),
        preview_bodies=False,
        private_options=True,
    )
    return _extract(envelope, provider=provider, stage=stage, target=target)


_Rejection = Literal[
    "missing_result", "tool_error", "ambiguous_pair", "target_mismatch", "invalid_payload"
]


def _warn(event: Literal["vercel_tool_failed", "vercel_model_failed"], **fields: object) -> None:
    with suppress(Exception):
        log_event(logging.getLogger(__name__), logging.WARNING, event, exc_info=False, **fields)


def _warn_tool_failure(*, provider: str, stage: Stage, reason: _Rejection) -> None:
    _warn("vercel_tool_failed", provider=provider, stage=stage, reason=reason)


def _attempt_model(attempt: object) -> str | None:
    if not isinstance(attempt, dict) or not isinstance(attempt.get("success"), bool):
        return None
    slug = attempt.get("canonicalSlug")
    return next((model for model in _MODELS if model == slug), None)


def _last_failure_status(provider_attempts: object) -> int | None:
    if isinstance(provider_attempts, list):
        for item in reversed(provider_attempts):
            code = item.get("statusCode") if isinstance(item, dict) else None
            if type(code) is int and 100 <= code <= 599 and not 200 <= code <= 299:
                return code
    return None


def _model_failure_reason(status: int | None, *, empty_attempts: bool) -> str:
    if empty_attempts or status == 404:
        return "model_unavailable"
    if status is None:
        return "model_attempt_failed"
    if status == 429:
        return "model_rate_limited"
    if status == 408 or 500 <= status <= 599:
        return "model_transient_failure"
    if 400 <= status <= 499:
        return "model_request_rejected"
    return "model_attempt_failed"


def _observe_attempts(envelope: object, *, provider: str, stage: Stage) -> None:
    attempts = envelope
    for key in ("providerMetadata", "gateway", "routing", "modelAttempts"):
        if not isinstance(attempts, dict):
            return
        attempts = attempts.get(key)
    if not isinstance(attempts, list):
        return

    for index, attempt in enumerate(attempts):
        if not isinstance(attempt, dict) or attempt.get("success") is not False:
            continue
        following = attempts[index + 1] if index + 1 < len(attempts) else None
        fallback = _attempt_model(following)
        providers = attempt.get("providerAttempts")
        status = _last_failure_status(providers)
        _warn(
            "vercel_model_failed",
            provider=provider,
            stage=stage,
            model=_attempt_model(attempt) or "unknown",
            reason=_model_failure_reason(status, empty_attempts=providers == []),
            action="review_model_list",
            **({"model_status": status} if status is not None else {}),
            **({"fallback": fallback} if fallback else {}),
        )


def _observe(
    response: ResponseContext[object], *, provider: str, stage: Stage
) -> Mapping[str, object]:
    """Observe each physical response independently of final result validation."""
    try:
        envelope = response.payload
    except ValueError:
        if response.is_success:
            return {"category": "decode", "semantic_result": "unknown"}
    else:
        _observe_attempts(envelope, provider=provider, stage=stage)
    return {} if response.is_success else {"category": "http_status", "semantic_result": "error"}


def _reports_error(part: Mapping[str, object]) -> bool:
    return (
        part.get("error") is not None
        or part.get("isError", False) is not False
        or part.get("success", True) is not True
    )


def _matches_target(inputs: object, field: str, target: str) -> bool:
    if isinstance(inputs, str):
        try:
            inputs = strict_json_loads(inputs)
        except OptionError:
            return False
    return isinstance(inputs, dict) and inputs.get(field) == target


def _verified_result(
    envelope: object, *, stage: Stage, target: str
) -> dict[str, object] | _Rejection:
    if not isinstance(envelope, dict):
        return "invalid_payload"
    if _reports_error(envelope):
        return "tool_error"
    content = envelope.get("content")
    if not isinstance(content, list):
        return "invalid_payload"

    tool_name, field = _TOOLS[stage]
    call = result = None
    for part in content:
        if not isinstance(part, dict):
            return "invalid_payload"
        kind = part.get("type")
        if kind in ("text", "reasoning"):
            continue
        if kind == "tool-error" or _reports_error(part):
            return "tool_error"
        if kind not in ("tool-call", "tool-result"):
            return "invalid_payload"
        if part.get("toolName") != tool_name:
            return "ambiguous_pair"
        if kind == "tool-call" and call is None:
            call = part
        elif kind == "tool-result" and result is None:
            result = part
        else:
            return "ambiguous_pair"

    if call is None or result is None:
        return "missing_result"
    call_id = call.get("toolCallId")
    if (
        not isinstance(call_id, str)
        or not call_id.strip()
        or result.get("toolCallId") != call_id
        or call.get("providerExecuted") is not True
        or result.get("providerExecuted", True) is not True
    ):
        return "ambiguous_pair"
    if not _matches_target(call.get("input"), field, target):
        return "target_mismatch"
    payload = result.get("result")
    return payload if isinstance(payload, dict) else "invalid_payload"


def _extract(envelope: object, *, provider: str, stage: Stage, target: str) -> dict[str, object]:
    """Only a unique server-side call with the original target can supply results."""
    verified = _verified_result(envelope, stage=stage, target=target)
    if isinstance(verified, str):
        _warn_tool_failure(provider=provider, stage=stage, reason=verified)
        raise failure(provider, stage, "invalid DeepSeek gateway tool response")
    return verified


@contextmanager
def payload_guard(*, provider: str, stage: Stage) -> Iterator[None]:
    """Report only failures of the native parser after a verified tool exchange."""
    try:
        with parser_diagnostics(private_options=True):
            yield
    except ExecutionFailure:
        _warn_tool_failure(provider=provider, stage=stage, reason="invalid_payload")
        raise
