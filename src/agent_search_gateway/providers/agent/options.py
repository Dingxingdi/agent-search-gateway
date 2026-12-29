"""Validate the configured Agent command and model argument."""

import re
from typing import TypeGuard

_INVALID_ARGV = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")


def is_safe_agent_command(command: object) -> TypeGuard[str]:
    """Accept one executable name or path, without shell syntax or flags."""
    return isinstance(command, str) and not (
        not command
        or command != command.strip()
        or _INVALID_ARGV.search(command)
        or any(character in command for character in "|&;<>`$()")
        or re.search(r"(?:^|\s)-", command)
        or re.match(r"[A-Za-z_][A-Za-z0-9_]*=\S*\s", command)
        or re.search(r"\s(?:[?*]|\[[^\s/\]]+\])[^\s/]*(?:\s|$)", command)
        or ("/" not in command and any(character.isspace() for character in command))
    )


def is_safe_agent_model(model: object) -> bool:
    """Keep an argv value nonblank, UTF-8 encodable and distinct from a flag."""
    return (
        isinstance(model, str)
        and bool(model.strip())
        and not model.lstrip().startswith("-")
        and not _INVALID_ARGV.search(model)
    )
