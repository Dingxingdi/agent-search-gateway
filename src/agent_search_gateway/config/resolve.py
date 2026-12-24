"""Resolve an immutable instance configuration without constructing clients."""

from collections.abc import Mapping
from dataclasses import dataclass

from ..contracts.instances import InstanceKey, ProviderDefinition
from ..credentials.retry import RetryPolicy
from ..provider_config import _config_error
from .connections import ResolvedProvider, bind_connections
from .declarations import parse_declarations
from .loader import ResolvedInputLimits, resolve_input_limits, resolve_retry_policy
from .references import ResolvedFetchLLM, resolve_fetch_order, resolve_processing_pools


@dataclass(frozen=True, slots=True)
class ResolvedConfig:
    providers: tuple[ResolvedProvider, ...]
    fetch_order: tuple[InstanceKey, ...]
    fetch_llm: ResolvedFetchLLM
    retry: RetryPolicy
    input_limits: ResolvedInputLimits = ResolvedInputLimits()


def resolve_config(
    data: Mapping[str, object],
    catalog: Mapping[str, ProviderDefinition],
    environ: Mapping[str, str],
) -> ResolvedConfig:
    declarations = parse_declarations(data, catalog)
    resolvers = [
        item.path
        for provider in declarations
        for item in provider.instances
        if item.enabled and item.interface == "resolve"
    ]
    if len(resolvers) > 1:
        raise _config_error(
            f"{resolvers[1]} conflicts with {resolvers[0]}. Only one OA resolver may be enabled."
        )
    order = resolve_fetch_order(data, declarations, catalog)
    pools = resolve_processing_pools(data, declarations)
    return ResolvedConfig(
        providers=bind_connections(data, declarations, catalog, environ),
        fetch_order=order,
        fetch_llm=pools,
        retry=resolve_retry_policy(data),
        input_limits=resolve_input_limits(data),
    )
