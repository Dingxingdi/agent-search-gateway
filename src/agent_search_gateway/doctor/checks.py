"""Check the on-disk configuration without constructing a runtime."""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ..config.connections import AgentCredential, ResolvedCredential
from ..config.diagnostics import Validation
from ..config.loader import load_toml
from ..config.resolve import DependencyTargets, collect_config
from ..config.validation import can_display_env_name, diagnostic_text
from ..errors import ConfigFailure
from ..providers.native.registry import builtin_definitions
from ..runtime.preflight import prepare_local, startup_cwd
from ..storage.paths import RuntimePaths
from .filesystem import DirectoryProbe, probe_directory_writable
from .health import _probe_open_websearch_health
from .report import DoctorCheck, DoctorReport, DoctorStatus


@dataclass(frozen=True, slots=True)
class _DoctorConfiguration:
    checks: tuple[DoctorCheck, ...]
    open_websearch: tuple[ResolvedCredential, ...] = ()
    targets: DependencyTargets = DependencyTargets()


async def run_doctor(
    paths: RuntimePaths,
    *,
    environ: Mapping[str, str],
    directory_probe: DirectoryProbe = probe_directory_writable,
) -> DoctorReport:
    config = _configuration_checks(paths.config_file, environ)
    checks = list(config.checks)
    validation = Validation("collect")
    await prepare_local(config.targets, environ, startup_cwd(), validation)
    checks.extend(DoctorCheck(DoctorStatus.FAIL, issue.message) for issue in validation.issues)
    for directory in (paths.socket_file.parent, paths.results_dir, paths.logs_dir):
        checks.append(directory_probe(directory))
    if validation.issues:
        return DoctorReport(tuple(checks))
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


def _display_count(value: int) -> str:
    # Bound decimal conversion even for arbitrarily long hexadecimal TOML integers.
    return str(value) if value < 10**64 else "<too large to display>"


def _credential_limits_summary(credential: ResolvedCredential | AgentCredential) -> str:
    limit = credential.max_concurrency
    capacity = _display_count(limit) if limit is not None else "unlimited"
    policy = credential.rate_policy
    windows = ", ".join(
        f"{_display_count(window.requests)} requests/{window.period_seconds}s"
        for window in policy.windows
    )
    rate_limits = f"[{windows}]" if windows else "none"
    interval = (
        str(policy.min_interval_seconds) if policy.min_interval_seconds is not None else "none"
    )
    return f"max_concurrency={capacity}, rate_limits={rate_limits}, min_interval_seconds={interval}"


def _configuration_checks(config_file: Path, environ: Mapping[str, str]) -> _DoctorConfiguration:
    try:
        data = load_toml(config_file)
    except ConfigFailure as exc:
        prefix = "config parse failed: " if exc.reason == "toml_parse" else ""
        return _DoctorConfiguration((DoctorCheck(DoctorStatus.FAIL, prefix + exc.message),))
    result = collect_config(data, builtin_definitions(), environ)
    if result.config is None:
        return _DoctorConfiguration(
            tuple(
                DoctorCheck(DoctorStatus.FAIL, f"configuration invalid: {issue.message}")
                for issue in result.issues
            ),
            targets=result.targets,
        )

    checks = [DoctorCheck(DoctorStatus.OK, "configuration valid")]
    env_names: set[str] = set()
    open_websearch: tuple[ResolvedCredential, ...] = ()
    for provider in result.config.providers:
        if not provider.active:
            continue
        label = f"providers.{diagnostic_text(provider.name)}"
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
            open_websearch = provider.http_credentials
        members: tuple[ResolvedCredential | AgentCredential, ...] = provider.credentials
        for index, credential in enumerate(members):
            path = f"{label}.credentials[{index}]"
            checks.append(DoctorCheck(DoctorStatus.OK, f"{path}: configuration valid"))
            checks.append(
                DoctorCheck(DoctorStatus.INFO, f"{path}: {_credential_limits_summary(credential)}")
            )
            if not isinstance(credential, ResolvedCredential):
                continue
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
    return _DoctorConfiguration(tuple(checks), open_websearch, result.targets)
