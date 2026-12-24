"""Protocol constraints and request-local options for LLM invocations."""

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import replace

from ...contracts.execution import LLMInvocation
from ...contracts.options import NativeOptions, OperationPolicy, OptionError, merge_request_options
from ...models import SearchEntry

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


def llm_policy(protocol: str, endpoint: str) -> OperationPolicy:
    """Use the same owned fields for configured instances and request overrides."""

    def validate_layer(fields: NativeOptions) -> None:
        error = native_llm_option_error(protocol, endpoint, fields, require_defaults=False)
        if error is not None:
            raise OptionError(error)

    pair = protocol, endpoint
    protected = CHAT_RESERVED_FIELDS if pair == _CHAT_PAIR else _NATIVE_FORBIDDEN_FIELDS[pair]
    return OperationPolicy(
        protected=tuple((name,) for name in protected),
        validate_layer=validate_layer,
        required_defaults=("max_tokens",) if pair == ("anthropic", "messages") else (),
    )


def native_llm_option_error(
    protocol: str, endpoint: str, extra_body: Mapping[str, object], *, require_defaults: bool = True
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
    if endpoint == "messages" and (require_defaults or "max_tokens" in extra_body):
        budget = extra_body.get("max_tokens")
        if isinstance(budget, bool) or not isinstance(budget, int) or budget <= 0:
            return "max_tokens must be a positive integer"
    return None


def search_llm_option_error(
    protocol: str, endpoint: str, extra_body: Mapping[str, object], *, require_defaults: bool = True
) -> str | None:
    """Check configured defaults, including Chat's adapter-owned fields."""
    if (protocol, endpoint) == _CHAT_PAIR:
        collisions = CHAT_RESERVED_FIELDS.intersection(extra_body)
        if collisions:
            return f"{min(collisions)} cannot be supplied"
        return None
    return native_llm_option_error(
        protocol, endpoint, extra_body, require_defaults=require_defaults
    )


def prepare_llm_invocation(
    invocation: LLMInvocation,
    protocol: str,
    endpoint: str,
    override: object,
    *,
    validate_defaults: bool = False,
) -> LLMInvocation:
    """Own each invocation's defaults and merge a partial request override."""
    if not isinstance(override, dict):
        raise OptionError("Expected an object")
    body = deepcopy(dict(invocation.extra_body))
    pair = protocol, endpoint
    if validate_defaults or override or invocation.search_prepared:
        if pair not in LLM_PROTOCOL_PAIRS:
            raise OptionError("Unsupported LLM protocol/endpoint")
        # A request cannot repair invalid protocol defaults.
        error = search_llm_option_error(protocol, endpoint, body)
        if error is not None:
            raise OptionError(error)
    if override:
        body = merge_request_options(llm_policy(protocol, endpoint), body, override)
        error = native_llm_option_error(protocol, endpoint, body)
        if error is not None:
            raise OptionError(error)
    return replace(
        invocation, extra_body=body, options_supplied=invocation.options_supplied or bool(override)
    )


def prepare_search_llm_invocation(
    invocation: LLMInvocation, protocol: str, endpoint: str, entry: SearchEntry
) -> LLMInvocation:
    """Bind a validated Search entry without changing this alias's Fetch or Search defaults."""
    local = replace(
        invocation,
        model=invocation.model if entry.model is None else entry.model,
        model_supplied=invocation.model_supplied or entry.model is not None,
        search_prepared=True,
    )
    return prepare_llm_invocation(
        local, protocol, endpoint, {} if entry.extra_body is None else entry.extra_body
    )
