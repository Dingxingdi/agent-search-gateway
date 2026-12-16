"""Business provider interfaces backed by logical credential pools."""

import logging
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from typing import Generic, Protocol, TypeVar, runtime_checkable

from ..credential_pool import CredentialPool, CredentialReservation
from ..input_limits import PreparedInput
from ..models import LLMInvocation, OAResolution
from ..observability import log_event
from ..provider_options import (
    NativeOptions,
    OperationPolicy,
    OptionError,
    PreparedOptions,
    prepare_options,
)
from ..rate_limit import SelectionBudget
from ..url_normalization import NormalizedURL
from .contracts import (
    AcademicSearchProvider,
    ChatMessage,
    KeywordSearchHit,
    KeywordSearchProvider,
    OAResolverMember,
    PaperSearchHit,
    PreparedLLMClient,
    URLFetchCandidate,
    URLFetchProvider,
    WebAdapter,
)
from .http import seconds_to_ms

_Adapter = TypeVar("_Adapter")


@runtime_checkable
class _QueryValidator(Protocol):
    def validate_query(self, operation: str, target: str, options: PreparedOptions) -> None: ...


class _PooledProvider(Generic[_Adapter]):
    def __init__(
        self,
        pool: CredentialPool[_Adapter],
        *,
        policies: Mapping[str, OperationPolicy] | None = None,
        extra_body: Mapping[str, NativeOptions] | None = None,
        transport_kinds: tuple[str, ...] = (),
    ) -> None:
        self.name = pool.name
        self._pool = pool
        self._policies = dict(policies or {})
        self._configured = deepcopy(dict(extra_body or {}))
        self._transport_kinds = transport_kinds

    def supports_options(self, operation: str) -> bool:
        return operation in self._policies

    def prepare_options(
        self, operation: str, override: NativeOptions, *, target: str | None = None
    ) -> PreparedOptions:
        policy = self._policies.get(operation)
        if policy is None:
            raise OptionError("Unsupported provider operation")
        options = prepare_options(
            policy,
            self._configured.get(operation, {}),
            override,
            transport_kinds=self._transport_kinds,
        )
        if options.private and policy.query_paths and target is not None:

            def validate(adapter: _Adapter) -> None:
                if isinstance(adapter, _QueryValidator):
                    adapter.validate_query(operation, target, options)

            self._pool.validate_members(validate)
        return options

    def _snapshot(self, operation: str, supplied: PreparedOptions | None) -> PreparedOptions | None:
        if not self.supports_options(operation):
            if supplied is not None:
                raise OptionError("Unsupported provider operation")
            return None
        if supplied is None:
            return self.prepare_options(operation, {})
        return deepcopy(supplied)


class PooledWebProvider(_PooledProvider[WebAdapter]):
    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = self._snapshot("search", effective_options)

        async def search_member(adapter: WebAdapter) -> list[KeywordSearchHit]:
            if not isinstance(adapter, KeywordSearchProvider):
                raise TypeError("Web adapter does not support search")
            if options is None:
                return await adapter.search(query)
            return await adapter.search(query, effective_options=deepcopy(options))

        return await self._pool.invoke(search_member)

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = self._snapshot("fetch", effective_options)
        return await self._pool.invoke(lambda adapter: self._fetch(adapter, url, options))

    async def try_reserve_fetch(self) -> CredentialReservation[WebAdapter] | None:
        return await self._pool.try_reserve(set())

    async def wait_fetch_available(self, budget: SelectionBudget) -> None:
        def log_wait(delay: float) -> None:
            log_event(
                logging.getLogger(__name__),
                logging.DEBUG,
                "rate_limit_waiting",
                provider=self.name,
                stage="fetch",
                attempt=1,
                estimated_wait_ms=seconds_to_ms(delay),
            )

        await self._pool.wait_available(set(), budget, on_rate_wait=log_wait)

    async def fetch_reserved(
        self,
        url: NormalizedURL,
        first: CredentialReservation[WebAdapter],
        budget: SelectionBudget,
        *,
        effective_options: PreparedOptions | None = None,
    ) -> URLFetchCandidate:
        try:
            options = self._snapshot("fetch", effective_options)
        except Exception:
            await first.release()
            raise
        return await self._pool.invoke(
            lambda adapter: self._fetch(adapter, url, options), first=first, budget=budget
        )

    @staticmethod
    async def _fetch(
        adapter: WebAdapter, url: NormalizedURL, options: PreparedOptions | None
    ) -> URLFetchCandidate:
        if not isinstance(adapter, URLFetchProvider):
            raise TypeError("Web adapter does not support fetch")
        if options is None:
            return await adapter.fetch(url)
        return await adapter.fetch(url, effective_options=deepcopy(options))


class PooledAcademicProvider(_PooledProvider[AcademicSearchProvider]):
    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[PaperSearchHit]:
        options = self._snapshot("search", effective_options)
        if options is None:
            return await self._pool.invoke(lambda adapter: adapter.search(query))
        return await self._pool.invoke(
            lambda adapter: adapter.search(query, effective_options=deepcopy(options))
        )


class PooledOAResolver:
    def __init__(
        self,
        pool: CredentialPool[OAResolverMember],
        *,
        effective_options: PreparedOptions | None = None,
    ) -> None:
        self.name = pool.name
        self._pool = pool
        self._options = deepcopy(effective_options)

    async def resolve(self, doi: str) -> OAResolution | None:
        if self._options is None:
            return await self._pool.invoke(lambda adapter: adapter.resolve(doi))
        return await self._pool.invoke(
            lambda adapter: adapter.resolve(doi, effective_options=deepcopy(self._options))
        )


class PooledLLMClient:
    def __init__(
        self,
        pool: CredentialPool[PreparedLLMClient],
        prepare_request: Callable[[LLMInvocation, Sequence[ChatMessage]], PreparedInput],
    ) -> None:
        self.name = pool.name
        self._pool = pool
        self._prepare_request = prepare_request

    async def try_reserve(self) -> CredentialReservation[PreparedLLMClient] | None:
        return await self._pool.try_reserve(set())

    async def wait_available(self, budget: SelectionBudget) -> None:
        await self._pool.wait_available(set(), budget)

    def prepare_request(
        self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
    ) -> PreparedInput:
        return self._prepare_request(invocation, messages)

    async def complete_text_reserved(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
        prepared: PreparedInput,
        *,
        first: CredentialReservation[PreparedLLMClient],
        budget: SelectionBudget,
    ) -> str:
        return await self._pool.invoke(
            lambda client: client.complete_text_prepared(invocation, messages, prepared),
            first=first,
            budget=budget,
        )

    async def complete_json_reserved(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
        prepared: PreparedInput,
        *,
        first: CredentialReservation[PreparedLLMClient],
        budget: SelectionBudget,
    ) -> Mapping[str, object]:
        return await self._pool.invoke(
            lambda client: client.complete_json_prepared(invocation, messages, prepared),
            first=first,
            budget=budget,
        )

    async def complete_text(
        self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
    ) -> str:
        prepared = self._prepare_request(invocation, messages)
        return await self._pool.invoke(
            lambda client: client.complete_text_prepared(invocation, messages, prepared)
        )

    async def complete_json(
        self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
    ) -> Mapping[str, object]:
        prepared = self._prepare_request(invocation, messages)
        return await self._pool.invoke(
            lambda client: client.complete_json_prepared(invocation, messages, prepared)
        )
