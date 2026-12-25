"""Ordered Fetch bindings for tests that supply their own credential pools."""

from agent_search_gateway.config.declarations import ResolvedInstance
from agent_search_gateway.contracts.instances import EndpointBinding, InstanceKey
from agent_search_gateway.contracts.results import URLFetchCandidate
from agent_search_gateway.fetch.sources import FetchScheduler
from agent_search_gateway.fetch.workflow import FetchWorkflow
from agent_search_gateway.llm.stages import LLMStages
from agent_search_gateway.providers.native.pooled import PooledWebProvider
from agent_search_gateway.runtime.bindings import BoundInstance
from agent_search_gateway.storage.url_store import URLStore
from tests.support.fakes import FakeURLFetchProvider


def _native_binding(provider: PooledWebProvider, order: int) -> BoundInstance:
    endpoint, interface = provider._adapter_key
    assert interface == "fetch"
    policy = provider._policies.get("fetch")
    resolved = ResolvedInstance(
        key=provider._key,
        endpoint=endpoint,
        interface=interface,
        order=order,
        enabled=True,
        path=f"providers.{provider.name}.{endpoint}[0]",
        binding=EndpointBinding(
            FakeURLFetchProvider, policy, URLFetchCandidate, supports_url=provider.supports_url
        ),
        policy=policy,
        _defaults=provider._configured.get("fetch", {}),
    )
    return BoundInstance(resolved, provider)


def fetch_view(*providers: PooledWebProvider | BoundInstance) -> dict[InstanceKey, BoundInstance]:
    """Preserve the requested source order and reject accidental duplicate instances."""
    view: dict[InstanceKey, BoundInstance] = {}
    for order, provider in enumerate(providers):
        item = provider if isinstance(provider, BoundInstance) else _native_binding(provider, order)
        assert item.resolved.enabled and item.resolved.interface == "fetch"
        assert item.resolved.key not in view
        view[item.resolved.key] = item
    return view


def fetch_workflow(
    store: URLStore, stages: LLMStages, *providers: PooledWebProvider | BoundInstance
) -> FetchWorkflow:
    """Use the same ordered bindings for request preflight and source selection."""
    view = fetch_view(*providers)
    return FetchWorkflow(
        store=store, scheduler=FetchScheduler(view, stages), stages=stages, fetch_view=view
    )
