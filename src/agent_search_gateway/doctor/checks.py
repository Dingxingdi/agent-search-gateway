"""Check the on-disk configuration without constructing a runtime."""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ..config.connections import ResolvedCredential
from ..config.declarations import AgentProviderConfig
from ..config.loader import load_toml
from ..config.resolve import resolve_config
from ..config.validation import can_display_env_name, diagnostic_text
from ..errors import ConfigFailure
from ..providers.native.registry import builtin_definitions
from ..storage.paths import RuntimePaths
from .filesystem import DirectoryProbe, probe_directory_writable
from .health import _probe_open_websearch_health
from .report import DoctorCheck, DoctorReport, DoctorStatus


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
    config = _configuration_checks(paths.config_file, environ)
    checks = list(config.checks)
    for directory in (paths.socket_file.parent, paths.results_dir, paths.logs_dir):
        checks.append(directory_probe(directory))
    for index, credential in enumerate(config.open_websearch):
        api_url = credential.options.get("api_url", "http://127.0.0.1:3210")
        health = await _probe_open_websearch_health(api_url)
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


def _configuration_checks(config_file: Path, environ: Mapping[str, str]) -> _DoctorConfiguration:
    try:
        exists = config_file.exists()
    except OSError:
        return _DoctorConfiguration(
            (DoctorCheck(DoctorStatus.FAIL, "unable to inspect config file"),)
        )
    if not exists:
        return _DoctorConfiguration(
            (DoctorCheck(DoctorStatus.FAIL, f"config file not found: {config_file}"),)
        )
    try:
        data = load_toml(config_file)
    except ConfigFailure as exc:
        return _DoctorConfiguration(
            (DoctorCheck(DoctorStatus.FAIL, f"config parse failed: {exc.message}"),)
        )
    try:
        providers = resolve_config(data, builtin_definitions(), environ).providers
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
        label = f"providers.{diagnostic_text(provider.name)}"
        if provider.agent is not None:
            details = _credential_limits_summary(provider.agent)
        else:
            details = f"credential_strategy={provider.credential_strategy}"
        checks.extend(
            DoctorCheck(
                DoctorStatus.INFO, f"{diagnostic_text(row.path)}: interface={row.interface}"
            )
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
            for key, name in (
                ("api_key_env", credential.api_key_env),
                ("contact_email_env", credential.contact_email_env),
            ):
                if name is None:
                    continue
                if can_display_env_name(name):
                    env_names.add(name)
                else:
                    checks.append(DoctorCheck(DoctorStatus.OK, f"{path}.{key} is set"))
    checks.extend(
        DoctorCheck(DoctorStatus.OK, f"environment variable {name} is set")
        for name in sorted(env_names)
    )
    return _DoctorConfiguration(tuple(checks), open_websearch)
