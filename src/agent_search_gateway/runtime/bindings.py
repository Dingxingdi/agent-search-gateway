"""Build the enabled instance directory and its ordered views without probing upstreams."""

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType

import httpx

from ..academic.cached_resolver import CachedOAResolver
from ..config.declarations import ResolvedInstance
from ..config.references import ResolvedFetchLLM, ResolvedProcessingPool
from ..config.resolve import ResolvedConfig
from ..contracts.execution import AgentInvocation, LLMInvocation, ReservableFetchProvider
from ..contracts.instances import EndpointBinding, InstanceKey
from ..contracts.options import prepare_options
from ..errors import ConfigFailure, ErrorCode
from ..fetch.generated import AgentFetchProvider, LLMFetchProvider
from ..fetch.processing import ProcessingCandidate, ProcessingPool, ProcessingScheduler
from ..providers.agent.runner import AntigravityRunner
from ..providers.llm.pooled import PooledLLMClient
from ..providers.native.pooled import PooledAcademicProvider, PooledOAResolver, PooledWebProvider
from .preflight import PreparedDependencies
from .resources import (
    HttpClientFactory,
    HTTPPoolBuilder,
    ProviderResources,
    RuntimeResources,
    _prepare_direct_ssl_context,
    llm_adapter_key,
    native_adapter_key,
)


@dataclass(frozen=True, slots=True)
class BoundInstance:
    resolved: ResolvedInstance
    target: (
        PooledWebProvider
        | PooledAcademicProvider
        | CachedOAResolver
        | AntigravityRunner
        | PooledLLMClient
    )

    def fetch_provider(self) -> ReservableFetchProvider:
        """Bind generation to this instance without creating a new pool or process runner."""
        if self.resolved.interface != "fetch":
            raise TypeError("Expected a Fetch instance")
        if isinstance(self.target, PooledWebProvider):
            return self.target
        invocation = self.resolved.invocation
        if isinstance(self.target, PooledLLMClient) and isinstance(invocation, LLMInvocation):
            protocol, endpoint = llm_adapter_key(self.resolved)
            return LLMFetchProvider(
                self.target, invocation, key=self.resolved.key, protocol=protocol, endpoint=endpoint
            )
        if isinstance(self.target, AntigravityRunner) and isinstance(invocation, AgentInvocation):
            return AgentFetchProvider(self.target, invocation, key=self.resolved.key)
        raise TypeError("Invalid Fetch binding")


@dataclass(frozen=True, slots=True)
class RuntimeBindings:
    resources: RuntimeResources
    directory: Mapping[InstanceKey, BoundInstance]
    search_view: Mapping[InstanceKey, BoundInstance]
    fetch_view: Mapping[InstanceKey, BoundInstance]
    resolver: CachedOAResolver | None

    async def aclose(self) -> None:
        await self.resources.aclose()


def bind_processing(
    directory: Mapping[InstanceKey, BoundInstance],
    fetch_llm: ResolvedFetchLLM,
    *,
    request_timeout_seconds: float,
    monotonic: Callable[[], float] = time.monotonic,
    logger: logging.Logger | None = None,
) -> ProcessingScheduler[InstanceKey]:
    """Bind references once, sharing the provider's existing credential pool."""

    def bind(pool: ResolvedProcessingPool) -> ProcessingPool[InstanceKey]:
        entries = []
        for index, key in enumerate(pool.keys):
            bound = directory[key]
            invocation = bound.resolved.invocation
            if (
                bound.resolved.key != key
                or bound.resolved.interface != "processing"
                or not isinstance(invocation, LLMInvocation)
                or not isinstance(bound.target, PooledLLMClient)
            ):
                raise TypeError("Expected an enabled processing instance")
            if invocation.extra_body:
                invocation = replace(invocation, options_supplied=True)
            entries.append(ProcessingCandidate(key, invocation, bound.target, index))
        return ProcessingPool(tuple(entries), pool.provider_strategy)

    return ProcessingScheduler(
        public_pool=bind(fetch_llm.public_pool),
        stage_pools={
            "judge": bind(fetch_llm.judge),
            "safety": bind(fetch_llm.safety),
            "content_clean": bind(fetch_llm.content_clean),
            "focus_summary": bind(fetch_llm.focus_summary),
        },
        request_timeout_seconds=request_timeout_seconds,
        monotonic=monotonic,
        logger=logger,
    )


def _bind_instance(shared: ProviderResources, item: ResolvedInstance) -> BoundInstance:
    """Keep invocation defaults on the instance and transport state on the provider."""
    if isinstance(shared.target, Mapping):
        pair = llm_adapter_key(item)
        try:
            client = shared.target[pair]
        except KeyError:
            raise ConfigFailure(
                ErrorCode.CONFIG_ERROR, f"Missing LLM adapter for {item.key.provider}"
            ) from None
        return BoundInstance(item, client)
    if isinstance(shared.target, AntigravityRunner):
        return BoundInstance(item, shared.target)

    key = native_adapter_key(item)
    binding = item.binding
    assert isinstance(binding, EndpointBinding)
    if item.interface == "resolve":
        options = (
            prepare_options(item.policy, item.defaults, {}, transport_kinds=shared.transport_kinds)
            if item.policy
            else None
        )
        resolver = PooledOAResolver(
            shared.target, key=item.key, adapter_key=key, effective_options=options
        )
        cached = CachedOAResolver(
            resolver, key=item.key, private_options=options is not None and options.private
        )
        return BoundInstance(item, cached)

    operation = "fetch" if item.interface == "fetch" else "search"
    facade = PooledAcademicProvider if item.interface == "academic" else PooledWebProvider
    target = facade(
        shared.target,
        key=item.key,
        adapter_key=key,
        policies={operation: item.policy} if item.policy else {},
        extra_body={operation: item.defaults},
        transport_kinds=shared.transport_kinds,
        bind_search=binding.bind_search,
        supports_url=binding.supports_url,
    )
    return BoundInstance(item, target)


async def build_bindings(
    config: ResolvedConfig,
    *,
    prepared: PreparedDependencies | None = None,
    http_client_factory: HttpClientFactory = httpx.AsyncClient,
) -> RuntimeBindings:
    """Own all transport state for one assembly, including a fresh quota index."""
    resources = RuntimeResources()
    active = tuple(p for p in config.providers if p.active)
    if prepared is not None:
        direct = prepared.direct_ssl_context
    else:
        needs_tls = any(not p.use_proxy for p in active if p.kind != "agent")
        direct = _prepare_direct_ssl_context() if needs_tls else None
    builder = HTTPPoolBuilder(resources, http_client_factory, direct, config.retry)
    async with resources.close_on_error():
        directory: dict[InstanceKey, BoundInstance] = {}
        resolver = None
        for provider in active:
            shared = await ProviderResources.build(provider, builder, config.input_limits, prepared)
            for item in provider.instances:
                if not item.enabled:
                    continue
                bound = _bind_instance(shared, item)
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
