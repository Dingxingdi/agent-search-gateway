"""Resolve an immutable instance configuration without constructing clients."""

from collections.abc import Mapping
from dataclasses import dataclass

from ..contracts.instances import InstanceKey, ProviderDefinition
from ..credentials.retry import RetryPolicy
from .connections import AgentCredential, ResolvedProvider, validate_connections
from .declarations import check_migrations, validate_provider_tables, validate_public_capability
from .diagnostics import AgentCommandTarget, ConfigIssue, ConfigNote, Validation
from .loader import ResolvedInputLimits, validate_globals
from .references import ResolvedFetchLLM, validate_fetch_order, validate_processing_pools


@dataclass(frozen=True, slots=True)
class ResolvedConfig:
    providers: tuple[ResolvedProvider, ...]
    fetch_order: tuple[InstanceKey, ...]
    fetch_llm: ResolvedFetchLLM
    retry: RetryPolicy
    input_limits: ResolvedInputLimits = ResolvedInputLimits()


@dataclass(frozen=True, slots=True)
class DependencyTargets:
    """Locally checkable dependencies from validated portions of the configuration."""

    http_modes: tuple[bool, ...] = ()  # Distinct use_proxy values in declaration order.
    commands: tuple[AgentCommandTarget, ...] = ()

    @classmethod
    def from_config(cls, config: ResolvedConfig) -> "DependencyTargets":
        modes: dict[bool, None] = {}
        commands = []
        for provider in config.providers:
            if not provider.active:
                continue
            if provider.kind != "agent":
                modes[provider.use_proxy] = None
                continue
            for index, member in enumerate(provider.credentials):
                assert isinstance(member, AgentCredential)
                commands.append(AgentCommandTarget(provider.name, index, member.command))
        return cls(tuple(modes), tuple(commands))


@dataclass(frozen=True, slots=True)
class ValidationResult:
    issues: tuple[ConfigIssue, ...]
    config: ResolvedConfig | None
    targets: DependencyTargets = DependencyTargets()
    notes: tuple[ConfigNote, ...] = ()


def resolve_config(
    data: Mapping[str, object],
    catalog: Mapping[str, ProviderDefinition],
    environ: Mapping[str, str],
) -> ResolvedConfig:
    result = _validate(data, catalog, environ, Validation("first"))
    assert result.config is not None
    return result.config


def collect_config(
    data: Mapping[str, object],
    catalog: Mapping[str, ProviderDefinition],
    environ: Mapping[str, str],
) -> ValidationResult:
    return _validate(data, catalog, environ, Validation("collect"))


def _validate(
    data: Mapping[str, object],
    catalog: Mapping[str, ProviderDefinition],
    environ: Mapping[str, str],
    validation: Validation,
) -> ValidationResult:
    kinds = check_migrations(data, catalog, validation)
    retry, limits = validate_globals(data, validation)
    facts = validate_provider_tables(data, catalog, validation, kinds)
    validate_public_capability(facts, validation)
    order = validate_fetch_order(data, facts, catalog, validation)
    pools = validate_processing_pools(data, facts, validation)
    if not facts.providers_readable:
        return ValidationResult(validation.issues, None)
    providers, modes, commands = validate_connections(
        data,
        facts.providers,
        catalog,
        environ,
        validation,
        enabled_providers=facts.enabled_providers,
    )
    targets = DependencyTargets(http_modes=modes, commands=commands)
    notes = tuple(validation.notes)
    if validation.issues:
        return ValidationResult(validation.issues, None, targets, notes)
    assert retry is not None and limits is not None
    assert order is not None and pools is not None
    config = ResolvedConfig(providers, order, pools, retry, limits)
    return ValidationResult((), config, targets, notes)
