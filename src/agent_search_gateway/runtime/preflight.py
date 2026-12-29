"""Prepare local dependencies without running an Agent or building business clients."""

import asyncio
import logging
import os
import ssl
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

import httpx

from ..concurrency import join_cleanup
from ..config.diagnostics import AgentCommandTarget, ConfigIssue, Validation
from ..config.resolve import DependencyTargets
from ..observability import log_event
from .resources import _create_http_client, _prepare_direct_ssl_context


@dataclass(frozen=True, slots=True)
class PreparedDependencies:
    commands: Mapping[tuple[str, int], str] = field(repr=False)
    direct_ssl_context: ssl.SSLContext | None = field(default=None, repr=False)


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


async def _check_proxy() -> ConfigIssue | None:
    # Use the same limits and default trust_env as a business client, without sending.
    try:
        client = _create_http_client(
            httpx.AsyncClient, use_proxy=True, direct_ssl_context=None, label="environment proxy"
        )
    except (OSError, ValueError, ImportError, httpx.InvalidURL, httpx.ProxyError):
        return ConfigIssue(
            "http.proxy", "initialization", "Invalid TLS or proxy environment for HTTP providers"
        )
    # Keep a close failure from replacing cancellation while the caller joins cleanup.
    failure: Exception | None = None

    async def close() -> None:
        nonlocal failure
        try:
            await client.aclose()
        except Exception as exc:
            log_event(logging.getLogger(__package__), logging.ERROR, "runtime_client_close_failed")
            failure = exc

    await join_cleanup(asyncio.create_task(close()))
    if failure is not None:
        raise failure
    return None


async def prepare_local(
    targets: DependencyTargets, environ: Mapping[str, str], cwd: Path | None, validation: Validation
) -> PreparedDependencies:
    commands = {}
    direct = None
    for target in targets.ordered:
        if isinstance(target, AgentCommandTarget):
            entry, reason = _find_command(target.command, environ, cwd)
            if entry is None:
                validation.add(ConfigIssue(target.path, "executable", f"{target.path}: {reason}"))
            else:
                commands[target.provider, target.index] = entry
        # HTTPX reads proxy and CA settings from the process, not the credential snapshot.
        elif target.use_proxy:
            issue = await _check_proxy()
            if issue is not None:
                validation.add(issue)
        else:
            direct = validation.check("http.direct", "tls", _prepare_direct_ssl_context)
    return PreparedDependencies(MappingProxyType(commands), direct)
