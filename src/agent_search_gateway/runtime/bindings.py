"""Build the enabled instance directory and its ordered views without probing upstreams."""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

import httpx

from ..academic.cached_resolver import CachedOAResolver
from ..config.declarations import ResolvedInstance
from ..config.resolve import ResolvedConfig
from ..contracts.instances import EndpointBinding, InstanceKey
from ..contracts.options import prepare_options
from ..providers.native.pooled import PooledAcademicProvider, PooledOAResolver, PooledWebProvider
from .resources import (
    HttpClientFactory,
    HTTPPoolBuilder,
    ProviderResources,
    RuntimeResources,
    _prepare_direct_ssl_context,
    native_adapter_key,
)


@dataclass(frozen=True, slots=True)
class BoundInstance:
    resolved: ResolvedInstance
    target: PooledWebProvider | PooledAcademicProvider | CachedOAResolver


@dataclass(frozen=True, slots=True)
class RuntimeBindings:
    resources: RuntimeResources
    directory: Mapping[InstanceKey, BoundInstance]
    search_view: Mapping[InstanceKey, BoundInstance]
    fetch_view: Mapping[InstanceKey, BoundInstance]
    resolver: CachedOAResolver | None

    async def aclose(self) -> None:
        await self.resources.aclose()


def _bind_native(shared: ProviderResources, item: ResolvedInstance) -> BoundInstance:
    key = native_adapter_key(item)
    binding = item.binding
    assert isinstance(binding, EndpointBinding)
    if item.interface == "resolve":
        options = (
            prepare_options(item.policy, item.defaults, {}, transport_kinds=shared.transport_kinds)
            if item.policy
            else None
        )
        resolver = PooledOAResolver(shared.pool, adapter_key=key, effective_options=options)
        return BoundInstance(item, CachedOAResolver(resolver))

    operation = "fetch" if item.interface == "fetch" else "search"
    facade = PooledAcademicProvider if item.interface == "academic" else PooledWebProvider
    target = facade(
        shared.pool,
        adapter_key=key,
        policies={operation: item.policy} if item.policy else {},
        extra_body={operation: item.defaults},
        transport_kinds=shared.transport_kinds,
        bind_search=binding.bind_search,
        supports_url=binding.supports_url,
    )
    return BoundInstance(item, target)


async def build_bindings(
    config: ResolvedConfig, *, http_client_factory: HttpClientFactory = httpx.AsyncClient
) -> RuntimeBindings:
    """Own all transport state for one assembly, including a fresh quota index."""
    resources = RuntimeResources()
    active = tuple(p for p in config.providers if p.active and p.kind == "native")
    direct = _prepare_direct_ssl_context() if any(not p.use_proxy for p in active) else None
    builder = HTTPPoolBuilder(resources, http_client_factory, direct, config.retry)
    async with resources.close_on_error():
        directory: dict[InstanceKey, BoundInstance] = {}
        resolver = None
        for provider in active:
            shared = await ProviderResources.build(provider, builder)
            for item in provider.instances:
                if not item.enabled:
                    continue
                bound = _bind_native(shared, item)
                directory[item.key] = bound
                if isinstance(bound.target, CachedOAResolver):
                    resolver = bound.target
        search = {
            key: bound
            for key, bound in directory.items()
            if bound.resolved.interface in ("web", "academic")
        }
        fetch = {key: directory[key] for key in config.fetch_order if key in directory}
        return RuntimeBindings(
            resources,
            MappingProxyType(directory),
            MappingProxyType(search),
            MappingProxyType(fetch),
            resolver,
        )
