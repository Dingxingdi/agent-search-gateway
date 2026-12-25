"""Build an ordered Search view around test adapters and shared execution targets."""

from collections.abc import Sequence
from dataclasses import replace
from typing import Literal

from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.config.declarations import ResolvedInstance
from agent_search_gateway.contracts.execution import (
    AcademicSearchProvider,
    AgentInvocation,
    AgentTextRunner,
    ChatMessage,
    KeywordSearchProvider,
    LLMInvocation,
    NativeAdapters,
)
from agent_search_gateway.contracts.inputs import SearchBinder, prefer_question, prefer_terms
from agent_search_gateway.contracts.instances import AdapterKey, EndpointBinding, InstanceKey
from agent_search_gateway.contracts.results import KeywordSearchHit, PaperSearchHit
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.providers.agent.runner import AntigravityRunner
from agent_search_gateway.providers.llm.options import llm_policy
from agent_search_gateway.providers.llm.pooled import PooledLLMClient
from agent_search_gateway.providers.native.pooled import PooledAcademicProvider, PooledWebProvider
from agent_search_gateway.runtime.bindings import BoundInstance
from tests.support.fakes import FakeAcademicSearchProvider, FakeKeywordSearchProvider


def web_instance(
    adapter: KeywordSearchProvider,
    *,
    instance: str = "search",
    bind_search: SearchBinder = prefer_question,
    capacity: CapacityGate | None = None,
) -> PooledWebProvider:
    key: AdapterKey = ("search", "web")
    pool = CredentialPool(
        "native", adapter.name, [CredentialMember(NativeAdapters({key: adapter}), capacity)]
    )
    return PooledWebProvider(
        pool, key=InstanceKey(adapter.name, instance), adapter_key=key, bind_search=bind_search
    )


def paper_instance(
    adapter: AcademicSearchProvider,
    *,
    instance: str = "search",
    bind_search: SearchBinder = prefer_terms,
    capacity: CapacityGate | None = None,
) -> PooledAcademicProvider:
    key: AdapterKey = ("search", "academic")
    pool = CredentialPool(
        "native", adapter.name, [CredentialMember(NativeAdapters({key: adapter}), capacity)]
    )
    return PooledAcademicProvider(
        pool, key=InstanceKey(adapter.name, instance), adapter_key=key, bind_search=bind_search
    )


def _native_binding(provider: PooledWebProvider | PooledAcademicProvider) -> BoundInstance:
    endpoint, interface = provider._adapter_key
    policy = provider._policies.get("search")
    if isinstance(provider, PooledWebProvider):
        assert interface == "web"
        binding = EndpointBinding(
            FakeKeywordSearchProvider, policy, KeywordSearchHit, provider._bind_search
        )
    else:
        assert interface == "academic"
        binding = EndpointBinding(
            FakeAcademicSearchProvider, policy, PaperSearchHit, provider._bind_search
        )
    resolved = ResolvedInstance(
        key=provider._key,
        endpoint=endpoint,
        interface=interface,
        order=0,
        enabled=True,
        path=f"providers.{provider.name}.{endpoint}[0]",
        binding=binding,
        policy=policy,
        _defaults=provider._configured.get("search", {}),
    )
    return BoundInstance(resolved, provider)


def llm_instance(
    client: PooledLLMClient,
    invocation: LLMInvocation,
    *,
    instance: str = "web",
    interface: Literal["web", "academic"] = "web",
    protocol: str = "openai",
    api_endpoint: str = "responses",
) -> BoundInstance:
    assert client.name == invocation.provider
    item = ResolvedInstance(
        key=InstanceKey(invocation.provider, instance),
        endpoint=None,
        interface=interface,
        order=0,
        enabled=True,
        path=f"providers.{invocation.provider}.instances[0]",
        binding=LLMInvocation,
        policy=llm_policy(protocol, api_endpoint),
        _defaults=dict(invocation.extra_body),
        kind="llm",
        model=invocation.model,
    )
    return BoundInstance(item, client, protocol, api_endpoint)


class SearchRunnerAdapter(AntigravityRunner):
    """Forward Search calls to a deterministic process substitute."""

    def __init__(self, run: AgentTextRunner) -> None:
        self.run = run

    async def __call__(self, model: str | None, messages: Sequence[ChatMessage]) -> str:
        return await self.run(model, messages)


def agent_instance(
    runner: AgentTextRunner,
    invocation: AgentInvocation,
    *,
    instance: str = "web",
    interface: Literal["web", "academic"] = "web",
) -> BoundInstance:
    item = ResolvedInstance(
        key=InstanceKey(invocation.provider, instance),
        endpoint=None,
        interface=interface,
        order=0,
        enabled=True,
        path=f"providers.{invocation.provider}.instances[0]",
        binding=AgentInvocation,
        policy=None,
        _defaults={},
        kind="agent",
        model=invocation.model,
    )
    return BoundInstance(
        item, runner if isinstance(runner, AntigravityRunner) else SearchRunnerAdapter(runner)
    )


def search_view(
    *items: PooledWebProvider | PooledAcademicProvider | BoundInstance,
) -> dict[InstanceKey, BoundInstance]:
    """Index enabled instances in declaration order. A provider may share a single target."""
    view: dict[InstanceKey, BoundInstance] = {}
    counts: dict[str, int] = {}
    for item in items:
        bound = item if isinstance(item, BoundInstance) else _native_binding(item)
        resolved = bound.resolved
        key = resolved.key
        assert resolved.enabled and resolved.interface in ("web", "academic")
        assert key not in view
        order = counts.get(key.provider, 0)
        view[key] = replace(bound, resolved=replace(resolved, order=order))
        counts[key.provider] = order + 1
    return view
