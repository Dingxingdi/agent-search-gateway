"""Check the on-disk configuration without constructing a runtime."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from ..config.connections import ResolvedProvider
from ..config.loader import load_toml
from ..config.resolve import resolve_config
from ..errors import ConfigFailure
from ..provider_config import AgentProviderConfig, ResolvedCredential
from ..provider_config import ResolvedProvider as LegacyProvider
from ..providers.native.registry import builtin_definitions
from ..storage.paths import RuntimePaths
from .filesystem import DirectoryProbe, probe_directory_writable
from .health import _probe_open_websearch_health
from .report import DoctorCheck, DoctorReport, DoctorStatus

_ResolveProviders = Callable[
    [Mapping[str, object]], tuple[ResolvedProvider, ...] | tuple[LegacyProvider, ...]
]


@dataclass(frozen=True, slots=True)
class _DoctorConfiguration:
    checks: tuple[DoctorCheck, ...]
    open_websearch: tuple[ResolvedCredential, ...] = ()


async def run_doctor(
    paths: RuntimePaths,
    *,
    environ: Mapping[str, str],
    directory_probe: DirectoryProbe = probe_directory_writable,
) -> DoctorReport:
    return await _run_checks(
        paths,
        directory_probe,
        _probe_open_websearch_health,
        load_toml,
        lambda data: resolve_config(data, builtin_definitions(), environ).providers,
    )


async def _run_checks(
    paths: RuntimePaths,
    directory_probe: DirectoryProbe,
    health_probe: Callable[[object], Awaitable[DoctorCheck]],
    load: Callable[[Path], dict[str, object]],
    resolve: _ResolveProviders,
) -> DoctorReport:
    config = _configuration_checks(paths.config_file, load, resolve)
    checks = list(config.checks)
    for directory in (paths.socket_file.parent, paths.results_dir, paths.logs_dir):
        checks.append(directory_probe(directory))
    for index, credential in enumerate(config.open_websearch):
        api_url = credential.options.get("api_url", "http://127.0.0.1:3210")
        health = await health_probe(api_url)
        checks.append(
            DoctorCheck(
                health.status,
                f"providers.open_websearch.credentials[{index}]: {health.message}",
            )
        )
    return DoctorReport(tuple(checks))


def _credential_limits_summary(credential: ResolvedCredential | AgentProviderConfig) -> str:
    capacity = (
        str(credential.max_concurrency) if credential.max_concurrency is not None else "unlimited"
    )
    policy = credential.rate_policy
    windows = ", ".join(
        f"{window.requests} requests/{window.period_seconds}s" for window in policy.windows
    )
    rate_limits = f"[{windows}]" if windows else "none"
    interval = (
        str(policy.min_interval_seconds) if policy.min_interval_seconds is not None else "none"
    )
    return f"max_concurrency={capacity}, rate_limits={rate_limits}, min_interval_seconds={interval}"


def _configuration_checks(
    config_file: Path,
    load: Callable[[Path], dict[str, object]],
    resolve: _ResolveProviders,
) -> _DoctorConfiguration:
    if not config_file.exists():
        return _DoctorConfiguration(
            (DoctorCheck(DoctorStatus.FAIL, f"config file not found: {config_file}"),)
        )
    try:
        data = load(config_file)
    except ConfigFailure as exc:
        return _DoctorConfiguration(
            (DoctorCheck(DoctorStatus.FAIL, f"config parse failed: {exc.message}"),)
        )
    try:
        providers = resolve(data)
    except ConfigFailure as exc:
        return _DoctorConfiguration(
            (DoctorCheck(DoctorStatus.FAIL, f"configuration invalid: {exc.message}"),)
        )

    checks = [DoctorCheck(DoctorStatus.OK, "configuration valid")]
    env_names: set[str] = set()
    open_websearch: tuple[ResolvedCredential, ...] = ()
    for provider in providers:
        if not provider.active:
            continue
        label = f"providers.{provider.name}"
        if provider.agent is not None:
            details = _credential_limits_summary(provider.agent)
        else:
            details = f"credential_strategy={provider.credential_strategy}"
        if isinstance(provider, LegacyProvider):
            interfaces = ", ".join(provider.interfaces) or "fetch_llm"
            details = f"interfaces={interfaces}, {details}"
        else:
            checks.extend(
                DoctorCheck(DoctorStatus.INFO, f"{row.path}: interface={row.interface}")
                for row in provider.instances
                if row.enabled
            )
        checks.append(DoctorCheck(DoctorStatus.INFO, f"{label}: {details}"))
        if provider.name == "open_websearch":
            open_websearch = provider.credentials
        for index, credential in enumerate(provider.credentials):
            path = f"{label}.credentials[{index}]"
            checks.append(DoctorCheck(DoctorStatus.OK, f"{path}: configuration valid"))
            checks.append(
                DoctorCheck(DoctorStatus.INFO, f"{path}: {_credential_limits_summary(credential)}")
            )
            if credential.api_key_env is not None:
                env_names.add(credential.api_key_env)
            if credential.contact_email_env is not None:
                env_names.add(credential.contact_email_env)
    checks.extend(
        DoctorCheck(DoctorStatus.OK, f"environment variable {name} is set")
        for name in sorted(env_names)
    )
    return _DoctorConfiguration(tuple(checks), open_websearch)
