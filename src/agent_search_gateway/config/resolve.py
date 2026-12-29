"""Resolve an immutable instance configuration without constructing clients."""

from collections.abc import Mapping
from dataclasses import dataclass

from ..contracts.instances import InstanceKey, ProviderDefinition
from ..credentials.retry import RetryPolicy
from .connections import ResolvedProvider, bind_connections
from .declarations import validate_declarations
from .diagnostics import ConfigIssue, Validation
from .loader import ResolvedInputLimits, validate_globals
from .migration import check_roots
from .references import ResolvedFetchLLM, resolve_fetch_order, resolve_processing_pools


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


@dataclass(frozen=True, slots=True)
class ValidationResult:
    issues: tuple[ConfigIssue, ...]
    config: ResolvedConfig | None
    targets: DependencyTargets = DependencyTargets()
    notes: tuple[str, ...] = ()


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
    check_roots(data, validation)
    retry, limits = validate_globals(data, validation)
    before = validation.issue_count
    facts = validate_declarations(data, catalog, validation)
    if validation.issue_count != before:
        return ValidationResult(validation.issues, None)
    declarations = facts.providers

    order = validation.check("fetch", "order", resolve_fetch_order, data, declarations, catalog)
    pools = validation.check("fetch_llm", "pools", resolve_processing_pools, data, declarations)
    providers = validation.check(
        "providers", "credentials", bind_connections, data, declarations, catalog, environ
    )
    if validation.issues:
        return ValidationResult(validation.issues, None)
    assert retry is not None and limits is not None
    assert order is not None and pools is not None and providers is not None
    return ValidationResult((), ResolvedConfig(providers, order, pools, retry, limits))
