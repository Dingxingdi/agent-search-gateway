"""Prepare local dependencies without running an Agent or building business clients."""

import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from ..config.diagnostics import ConfigIssue, Validation
from ..config.resolve import DependencyTargets


@dataclass(frozen=True, slots=True)
class PreparedDependencies:
    commands: Mapping[tuple[str, int], str] = field(repr=False)


def startup_cwd() -> Path | None:
    """A removed working directory only invalidates entries relative to it."""
    try:
        return Path.cwd()
    except OSError:
        return None


def _find_command(
    command: str, environ: Mapping[str, str], cwd: Path | None
) -> tuple[str | None, str]:
    # Keep the actual entry name (and any symlink/.. traversal) for argv[0].
    try:
        directories = [""] if "/" in command else os.get_exec_path(environ)
    except (OSError, ValueError):
        return None, "unable to check executable"
    reason = "executable not found"
    for directory in directories:
        candidate = os.path.join(directory, command)
        if not os.path.isabs(candidate):
            if cwd is None:
                reason = "unable to check executable"
                continue
            candidate = os.path.join(cwd, candidate)
        try:
            if not stat.S_ISREG(os.stat(candidate).st_mode):
                reason = "not a regular file"
            elif not os.access(candidate, os.X_OK):
                reason = "file is not executable"
            else:
                return candidate, ""
        except (FileNotFoundError, NotADirectoryError):
            continue
        except (OSError, ValueError):
            reason = "unable to check executable"
    return None, reason


async def prepare_local(
    targets: DependencyTargets, environ: Mapping[str, str], cwd: Path | None, validation: Validation
) -> PreparedDependencies:
    commands = {}
    for target in targets.commands:
        entry, reason = _find_command(target.command, environ, cwd)
        if entry is None:
            validation.add(ConfigIssue(target.path, "executable", f"{target.path}: {reason}"))
        else:
            commands[target.provider, target.index] = entry
    return PreparedDependencies(MappingProxyType(commands))
