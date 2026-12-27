"""Inspect native responses at the real search planner and batch collection boundaries."""

import logging
from collections.abc import Mapping
from unittest.mock import Mock

from agent_search_gateway.contracts.execution import KeywordSearchProvider, NativeAdapters
from agent_search_gateway.contracts.instances import (
    AdapterKey,
    EndpointBinding,
    InstanceKey,
    NativeAdapter,
)
from agent_search_gateway.contracts.requests import SearchRequest
from agent_search_gateway.contracts.results import KeywordSearchHit
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.observability.context import current_invocation
from agent_search_gateway.observability.diagnostics import CandidateCounts
from agent_search_gateway.providers.native.pooled import PooledAcademicProvider, PooledWebProvider
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime.bindings import BoundInstance
from agent_search_gateway.runtime.resources import native_adapter_key
from agent_search_gateway.search.execution import SearchExecutor, StagedKeyword, WebBatch
from agent_search_gateway.search.plan import prepare_plan
from agent_search_gateway.storage.result_writer import ResultWriter
from agent_search_gateway.storage.url_store import URLStore
from tests.support.instance_config import declare

_LOGGER = logging.getLogger("agent_search_gateway.search.execution")


def native_view(
    pool: CredentialPool[NativeAdapters],
    defaults: Mapping[str, dict[str, object]],
    *,
    interface: str,
) -> dict[InstanceKey, BoundInstance]:
    rows = [
        {"name": endpoint, "endpoint": endpoint, "interface": interface, "extra_body": values}
        for endpoint, values in defaults.items()
    ]
    [provider] = declare({"providers": {pool.name: {"instances": rows}}})
    view = {}
    for item in provider.instances:
        assert isinstance(item.binding, EndpointBinding) and item.policy
        facade = PooledWebProvider if item.interface == "web" else PooledAcademicProvider
        target = facade(
            pool,
            key=item.key,
            adapter_key=native_adapter_key(item),
            policies={"search": item.policy},
            extra_body={"search": item.defaults},
            bind_search=item.binding.bind_search,
        )
        view[item.key] = BoundInstance(item, target)
    return view


def web_view(
    name: str, endpoints: tuple[str, ...], **connection: object
) -> dict[InstanceKey, BoundInstance]:
    definitions = builtin_definitions()[name].endpoints
    members: dict[AdapterKey, NativeAdapter] = {}
    for endpoint in endpoints:
        adapter = definitions[endpoint].bindings["web"].factory(name=name, **connection)
        assert isinstance(adapter, KeywordSearchProvider)
        assert not hasattr(adapter, "fetch")
        members[endpoint, "web"] = adapter
    pool = CredentialPool("native", name, [CredentialMember(NativeAdapters(members))])
    return native_view(pool, {endpoint: {} for endpoint in endpoints}, interface="web")


class _WebProbe(SearchExecutor):
    """Retain adapter titles and snippets before URL staging combines them."""

    def __init__(self, view: Mapping[InstanceKey, BoundInstance], logger: logging.Logger) -> None:
        super().__init__(
            search_view=view, store=URLStore(), result_writer=Mock(spec=ResultWriter), logger=logger
        )
        self.raw: dict[int, list[KeywordSearchHit]] = {}

    def _stage_keyword_hit(
        self, hit: KeywordSearchHit, *, provider: str, counts: CandidateCounts
    ) -> StagedKeyword | None:
        identity = current_invocation()
        assert identity is not None and identity.position is not None
        self.raw.setdefault(identity.position, []).append(hit)
        return super()._stage_keyword_hit(hit, provider=provider, counts=counts)


async def run_web_plan(
    view: Mapping[InstanceKey, BoundInstance],
    question: str,
    *,
    logger: logging.Logger = _LOGGER,
) -> list[KeywordSearchHit]:
    plan = prepare_plan(SearchRequest(question=question), view)
    assert [call.key for call in plan.calls] == list(view)
    assert not plan.skipped
    probe = _WebProbe(view, logger)
    batches = await probe._collect_calls(plan.require_calls())
    hits = []
    for batch in batches:
        assert isinstance(batch, WebBatch) and batch.position is not None
        assert plan.calls[batch.position].key == batch.key
        hits.extend(probe.raw.get(batch.position, []))
    return hits
