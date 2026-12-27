"""Assemble real Fetch scheduling around the clients used by stage-level tests."""

import logging
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from typing import Literal

from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.config.references import resolve_processing_pools
from agent_search_gateway.contracts.execution import (
    ChatMessage,
    FetchLLMStage,
    LLMAdapters,
    LLMClient,
    LLMInvocation,
    LLMPair,
    PreparedLLMClient,
)
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.credentials.pool import (
    CredentialMember,
    CredentialPool,
    CredentialStrategy,
)
from agent_search_gateway.errors import ErrorCode
from agent_search_gateway.fetch.processing import (
    ProcessingCandidate,
    ProcessingPool,
    ProcessingScheduler,
)
from agent_search_gateway.input_limits import PreparedInput
from agent_search_gateway.llm.stages import LLMStages
from agent_search_gateway.providers.llm.common import NativeLLMClient, ProtocolLLMClient
from agent_search_gateway.providers.llm.pooled import PooledLLMClient
from agent_search_gateway.runtime.bindings import BoundInstance, bind_processing
from tests.support.instance_config import PROCESSOR_TOML, declare


class _PreparedTestClient:
    def __init__(self, client: LLMClient) -> None:
        self.client = client

    @staticmethod
    def prepare_request(
        invocation: LLMInvocation, messages: Sequence[ChatMessage]
    ) -> PreparedInput:
        return PreparedInput(b"{}", 2, False)

    async def complete_text_prepared(
        self, invocation: LLMInvocation, messages: Sequence[ChatMessage], prepared: PreparedInput
    ) -> str:
        return await self.client.complete_text(invocation, messages)

    async def complete_json_prepared(
        self, invocation: LLMInvocation, messages: Sequence[ChatMessage], prepared: PreparedInput
    ) -> Mapping[str, object]:
        return await self.client.complete_json(invocation, messages)


def single_pair_client(
    name: str,
    members: Sequence[CredentialMember[PreparedLLMClient]],
    *,
    pair: LLMPair | None = None,
    strategy: CredentialStrategy = "round_robin",
    request_timeout_seconds: float = 30,
    error_code: ErrorCode = ErrorCode.ALL_PROVIDERS_FAILED,
) -> PooledLLMClient:
    """Wrap single-protocol fixtures in the same member layout as runtime assembly."""
    first = members[0].adapter
    if pair is None:
        pair = (
            (first._protocol, first._api_endpoint)
            if isinstance(first, NativeLLMClient)
            else ("openai", "chat_completions")
        )
    mapped = [CredentialMember[LLMAdapters]({pair: m.adapter}, m.capacity, m.rate) for m in members]
    pool = CredentialPool(
        "llm",
        name,
        mapped,
        strategy=strategy,
        request_timeout_seconds=request_timeout_seconds,
        error_code=error_code,
    )
    return PooledLLMClient(pool, pair, mapped[0].adapter)


def pooled_test_llm(client: LLMClient, capacity: CapacityGate | None = None) -> PooledLLMClient:
    if isinstance(client, PooledLLMClient):
        return client
    adapter = client if isinstance(client, ProtocolLLMClient) else _PreparedTestClient(client)
    return single_pair_client(client.name, [CredentialMember(adapter, capacity)])


def processing_pool(
    clients: Mapping[str, PooledLLMClient],
    *instances: tuple[str, LLMInvocation],
    strategy: Literal["round_robin", "fill_first"] = "round_robin",
) -> ProcessingPool[InstanceKey]:
    """Bind named processing instances with independent cursor state per pool."""
    return ProcessingPool(
        tuple(
            ProcessingCandidate(
                InstanceKey(call.provider, name), call, clients[call.provider], index
            )
            for index, (name, call) in enumerate(instances)
        ),
        strategy,
    )


def make_llm_stages(
    clients: Mapping[str, LLMClient],
    *,
    judge: LLMInvocation,
    safety: LLMInvocation,
    content_clean: LLMInvocation,
    focus_summary: LLMInvocation,
    logger: logging.Logger | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> LLMStages:
    pooled = {name: pooled_test_llm(client) for name, client in clients.items()}
    calls: dict[FetchLLMStage, LLMInvocation] = {
        "judge": judge,
        "safety": safety,
        "content_clean": content_clean,
        "focus_summary": focus_summary,
    }
    scheduler = ProcessingScheduler(
        public_pool=ProcessingPool[InstanceKey](),
        stage_pools={
            stage: processing_pool(pooled, (stage, call)) for stage, call in calls.items()
        },
        request_timeout_seconds=1,
        monotonic=monotonic,
        logger=logger,
    )
    return LLMStages(fetch_scheduler=scheduler)


def same_model_scheduler(
    client: PooledLLMClient,
    stage: FetchLLMStage,
    strategy: str,
    *,
    monotonic: Callable[[], float] = time.monotonic,
) -> ProcessingScheduler[InstanceKey]:
    """Use real references and a single pool shared by two named processing instances."""
    data = tomllib.loads(
        PROCESSOR_TOML
        + """
        extra_body = {temperature = 0.1}

        [[providers.local.instances]]
        protocol = "openai"
        endpoint = "responses"
        name = "B"
        enabled = true
        interface = "processing"
        model = "same"
        extra_body = {temperature = 0.8}
        """
    )
    a = {"provider": "local", "instance": "A"}
    b = {"provider": "local", "instance": "B"}
    data["fetch_llm"] = {
        "providers": [a, b],
        "provider_strategy": strategy,
        stage: {"providers": [a], "provider_strategy": strategy},
    }
    declarations = declare(data)
    directory = {item.key: BoundInstance(item, client) for item in declarations[0].instances}
    return bind_processing(
        directory,
        resolve_processing_pools(data, declarations),
        request_timeout_seconds=1,
        monotonic=monotonic,
    )
