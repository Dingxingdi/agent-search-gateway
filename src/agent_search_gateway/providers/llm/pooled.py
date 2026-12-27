"""Logical LLM client sharing a credential pool."""

from collections.abc import Mapping, Sequence
from copy import deepcopy

from ...contracts.execution import (
    ChatMessage,
    FetchReservation,
    LLMAdapters,
    LLMInvocation,
    LLMPair,
)
from ...credentials.pool import CredentialPool, CredentialReservation
from ...credentials.rate_limit import SelectionBudget
from ...input_limits import PreparedInput


class PooledLLMClient:
    def __init__(
        self,
        pool: CredentialPool[LLMAdapters],
        pair: LLMPair,
        first: LLMAdapters,
    ) -> None:
        self.name = pool.name
        self._pool = pool
        self._pair = pair
        self._prepare_request = first[pair].prepare_request

    async def try_reserve(self) -> CredentialReservation[LLMAdapters] | None:
        return await self._pool.try_reserve(set())

    async def wait_available(self, budget: SelectionBudget) -> None:
        await self._pool.wait_available(set(), budget)

    def prepare_request(
        self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
    ) -> PreparedInput:
        return self._prepare_request(invocation, messages)

    def require_reservation(self, first: FetchReservation) -> CredentialReservation[LLMAdapters]:
        return self._pool.require_reservation(first)

    async def complete_text_reserved(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
        prepared: PreparedInput,
        *,
        first: CredentialReservation[LLMAdapters],
        budget: SelectionBudget,
    ) -> str:
        return await self._pool.invoke(
            lambda adapters: adapters[self._pair].complete_text_prepared(
                invocation, messages, prepared
            ),
            first=first,
            budget=budget,
        )

    async def complete_json_reserved(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
        prepared: PreparedInput,
        *,
        first: CredentialReservation[LLMAdapters],
        budget: SelectionBudget,
    ) -> Mapping[str, object]:
        return await self._pool.invoke(
            lambda adapters: adapters[self._pair].complete_json_prepared(
                invocation, messages, prepared
            ),
            first=first,
            budget=budget,
        )

    async def complete_text(
        self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
    ) -> str:
        prepared = self._prepare_request(invocation, messages)

        async def complete(adapters: LLMAdapters) -> str:
            client = adapters[self._pair]
            if invocation.search_prepared:
                return await client.complete_text_prepared(
                    deepcopy(invocation), deepcopy(messages), prepared
                )
            return await client.complete_text_prepared(invocation, messages, prepared)

        return await self._pool.invoke(complete)

    async def complete_json(
        self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
    ) -> Mapping[str, object]:
        prepared = self._prepare_request(invocation, messages)
        return await self._pool.invoke(
            lambda adapters: adapters[self._pair].complete_json_prepared(
                invocation, messages, prepared
            )
        )
