"""Validate Agent arguments and bind search overrides."""

import re

from ...contracts.execution import AgentInvocation
from ...contracts.options import OptionError
from ...models import SearchEntry


def is_safe_agent_command(command: str) -> bool:
    """Accept one executable name or path, without shell syntax or flags."""
    return not (
        not command
        or command != command.strip()
        or any(ord(character) < 32 or ord(character) == 127 for character in command)
        or any(character in command for character in "|&;<>`$()")
        or re.search(r"(?:^|\s)-", command)
        or ("/" not in command and any(character.isspace() for character in command))
    )


def is_safe_agent_model(model: str) -> bool:
    """Keep an argv value nonblank, UTF-8 encodable and distinct from a flag."""
    return (
        bool(model.strip())
        and not model.lstrip().startswith("-")
        and not re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]", model)
    )


def prepare_search_agent_invocation(
    invocation: AgentInvocation, entry: SearchEntry
) -> AgentInvocation:
    if entry.extra_body is not None:
        raise OptionError("Agent search does not accept extra_body")
    model = invocation.model if entry.model is None else entry.model
    if model is not None and not is_safe_agent_model(model):
        raise OptionError("Invalid Agent model argument")
    return AgentInvocation(
        invocation.provider,
        model,
        model_supplied=invocation.model_supplied or entry.model is not None,
    )
