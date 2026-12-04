"""Assemble real Fetch scheduling around the clients used by stage-level tests."""

import logging
import time
from collections.abc import Callable, Mapping, Sequence

from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.config import ResolvedLLMInvocationPool
from agent_search_gateway.credential_pool import CredentialMember, CredentialPool
from agent_search_gateway.input_limits import PreparedInput
from agent_search_gateway.llm.stages import LLMStages
from agent_search_gateway.models import LLMInvocation
from agent_search_gateway.providers.contracts import (
    AgentTextRunner,
    ChatMessage,
    LLMClient,
    PreparedLLMClient,
)
from agent_search_gateway.providers.llm.openai_chat import OpenAIChatCompletionsClient
from agent_search_gateway.providers.pooled import PooledLLMClient
from agent_search_gateway.scheduler.llm import FetchLLMScheduler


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


def pooled_test_llm(client: LLMClient, capacity: CapacityGate | None = None) -> PooledLLMClient:
    if isinstance(client, PooledLLMClient):
        return client
    adapter: PreparedLLMClient
    if isinstance(client, OpenAIChatCompletionsClient):
        adapter = client
        prepare = client.prepare_request
    else:
        adapter = _PreparedTestClient(client)
        prepare = _PreparedTestClient.prepare_request
    pool = CredentialPool[PreparedLLMClient](
        "llm", client.name, [CredentialMember(adapter, capacity)]
    )
    return PooledLLMClient(pool, prepare)


def make_llm_stages(
    clients: Mapping[str, LLMClient],
    *,
    judge: LLMInvocation,
    safety: LLMInvocation,
    content_clean: LLMInvocation,
    focus_summary: LLMInvocation,
    agent_runners: Mapping[str, AgentTextRunner] | None = None,
    logger: logging.Logger | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> LLMStages:
    scheduler = FetchLLMScheduler(
        {name: pooled_test_llm(client) for name, client in clients.items()},
        public_pool=ResolvedLLMInvocationPool(),
        stage_pools={
            "judge": ResolvedLLMInvocationPool((judge,)),
            "safety": ResolvedLLMInvocationPool((safety,)),
            "content_clean": ResolvedLLMInvocationPool((content_clean,)),
            "focus_summary": ResolvedLLMInvocationPool((focus_summary,)),
        },
        request_timeout_seconds=1,
        monotonic=monotonic,
        logger=logger,
    )
    return LLMStages(
        clients,
        fetch_scheduler=scheduler,
        agent_runners=agent_runners,
        logger=logger,
        monotonic=monotonic,
    )
