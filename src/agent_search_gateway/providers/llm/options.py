"""Protocol constraints and request-local options for LLM invocations."""

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import replace

from ...models import LLMInvocation
from ...provider_options import OperationPolicy, OptionError, merge_request_options

CHAT_RESERVED_FIELDS = frozenset({"model", "messages"})
_CHAT_PAIR = ("openai", "chat_completions")
_NATIVE_FORBIDDEN_FIELDS = {
    ("openai", "responses"): (
        "model",
        "input",
        "instructions",
        "conversation",
        "previous_response_id",
        "background_options",
    ),
    ("anthropic", "messages"): ("model", "messages", "system"),
    ("gemini", "interactions"): (
        "model",
        "input",
        "system_instruction",
        "previous_interaction_id",
        "continuation_token",
        "agent",
    ),
}
LLM_PROTOCOL_PAIRS = frozenset({_CHAT_PAIR, *_NATIVE_FORBIDDEN_FIELDS})


def native_llm_option_error(
    protocol: str, endpoint: str, extra_body: Mapping[str, object]
) -> str | None:
    """Return a safe field-specific diagnostic for a resolved protocol pair."""
    forbidden = _NATIVE_FORBIDDEN_FIELDS.get((protocol, endpoint))
    if forbidden is None:
        return None
    for field_name in forbidden:
        if field_name in extra_body:
            return f"{field_name} cannot be supplied"
    flags = ("stream",) if protocol == "anthropic" else ("stream", "store", "background")
    for field_name in flags:
        if field_name in extra_body and extra_body[field_name] is not False:
            return f"{field_name} must be false"
    if endpoint == "messages":
        budget = extra_body.get("max_tokens")
        if isinstance(budget, bool) or not isinstance(budget, int) or budget <= 0:
            return "max_tokens must be a positive integer"
    return None


def prepare_llm_invocation(
    invocation: LLMInvocation, protocol: str, endpoint: str, override: object
) -> LLMInvocation:
    """Own each invocation's defaults and merge a partial search override."""
    if not isinstance(override, dict):
        raise OptionError("Expected an object")
    body = deepcopy(dict(invocation.extra_body))
    if override:
        pair = protocol, endpoint
        if pair not in LLM_PROTOCOL_PAIRS:
            raise OptionError("Unsupported LLM protocol/endpoint")
        if pair == _CHAT_PAIR:
            protected = CHAT_RESERVED_FIELDS
            if protected.intersection(body):
                raise OptionError("Protected Chat option")
        else:
            # A request cannot provide a missing mandatory configuration value.
            error = native_llm_option_error(protocol, endpoint, body)
            if error is not None:
                raise OptionError(error)
            protected = frozenset(_NATIVE_FORBIDDEN_FIELDS[pair])

        policy = OperationPolicy(protected=tuple((name,) for name in protected))
        body = merge_request_options(policy, body, override)
        error = native_llm_option_error(protocol, endpoint, body)
        if error is not None:
            raise OptionError(error)
    return replace(invocation, extra_body=body, options_supplied=bool(override))
