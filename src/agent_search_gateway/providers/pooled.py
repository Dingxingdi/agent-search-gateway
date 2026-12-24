"""Business provider interfaces backed by logical credential pools."""

import logging
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import replace
from typing import Protocol, runtime_checkable

from ..contracts.execution import (
    AcademicSearchProvider,
    ChatMessage,
    FetchReservation,
    KeywordSearchProvider,
    LLMInvocation,
    NativeAdapters,
    PreparedLLMClient,
    URLFetchProvider,
    WebAdapter,
)
from ..contracts.inputs import BoundSearch, SearchBinder, SearchInputs, prefer_question
from ..contracts.options import (
    EncodedQueryTooLarge,
    NativeOptions,
    OperationPolicy,
    OptionError,
    PreparedOptions,
    prepare_options,
)
from ..contracts.results import KeywordSearchHit, OAResolution, PaperSearchHit, URLFetchCandidate
from ..credentials.pool import CredentialPool, CredentialReservation
from ..credentials.rate_limit import SelectionBudget
from ..input_limits import PreparedInput
from ..models import SearchEntry
from ..observability.logging import log_event, seconds_to_ms
from ..url_normalization import NormalizedURL


@runtime_checkable
class _QueryValidator(Protocol):
    def validate_query(self, operation: str, target: str, options: PreparedOptions) -> None: ...


class _PooledProvider(ABC):
    def __init__(
        self,
        pool: CredentialPool[NativeAdapters],
        *,
        policies: Mapping[str, OperationPolicy] | None = None,
        extra_body: Mapping[str, NativeOptions] | None = None,
        transport_kinds: tuple[str, ...] = (),
        bind_search: SearchBinder = prefer_question,
        supports_url: Callable[[NormalizedURL], bool] | None = None,
    ) -> None:
        self.name = pool.name
        self._pool = pool
        self._policies = dict(policies or {})
        self._configured = deepcopy(dict(extra_body or {}))
        self._transport_kinds = transport_kinds
        self._bind_search = bind_search
        self._supports_url = supports_url

    def prepare_search(self, inputs: SearchInputs, entry: SearchEntry) -> BoundSearch | None:
        """Validate static settings even when the selected input will be ineligible."""
        if entry.model is not None:
            raise OptionError("Unsupported search entry field")
        policy = self._policies.get("search")
        if policy is None:
            if entry.extra_body is not None:
                raise OptionError("Unsupported provider operation")
            return self._bind_search(inputs, None, None)

        options = self.prepare_options("search", entry.extra_body or {})
        binding = self._bind_search(inputs, options, policy)
        if binding is None or binding.options is None or not policy.query_paths:
            return binding
        if binding.options.goal is None:
            self._validate_target("search", binding.query, binding.options)
            return binding

        primary = replace(binding.options, goal=None, private=options.private)
        self._validate_target("search", binding.query, primary)
        if self._validate_target("search", binding.query, binding.options, optional_goal=True):
            return binding
        return BoundSearch(binding.query, primary)

    @staticmethod
    @abstractmethod
    def _adapter(member: NativeAdapters, /) -> WebAdapter | AcademicSearchProvider: ...

    def _validate_target(
        self, operation: str, target: str, options: PreparedOptions, *, optional_goal: bool = False
    ) -> bool:
        """Only tolerate overflow after every member accepted the primary request."""
        fits = True

        def validate(member: NativeAdapters) -> None:
            nonlocal fits
            adapter = self._adapter(member)
            if isinstance(adapter, _QueryValidator):
                try:
                    adapter.validate_query(operation, target, deepcopy(options))
                except EncodedQueryTooLarge:
                    if not optional_goal:
                        raise
                    fits = False

        self._pool.validate_members(validate)
        return fits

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
            self._validate_target(operation, target, options)
        return options

    def _snapshot(self, operation: str, supplied: PreparedOptions | None) -> PreparedOptions | None:
        if not self.supports_options(operation):
            if supplied is not None:
                raise OptionError("Unsupported provider operation")
            return None
        if supplied is None:
            return self.prepare_options(operation, {})
        return deepcopy(supplied)


class PooledWebProvider(_PooledProvider):
    _adapter = staticmethod(NativeAdapters.require_web)

    def supports_url(self, url: NormalizedURL) -> bool:
        return self._supports_url is None or self._supports_url(url)

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = self._snapshot("search", effective_options)

        async def search_member(member: NativeAdapters) -> list[KeywordSearchHit]:
            adapter = self._adapter(member)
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
        return await self._pool.invoke(lambda member: self._fetch(member, url, options))

    async def try_reserve_fetch(self) -> CredentialReservation[NativeAdapters] | None:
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
        first: FetchReservation,
        budget: SelectionBudget,
        *,
        effective_options: PreparedOptions | None = None,
    ) -> URLFetchCandidate:
        reservation = self._pool.require_reservation(first)
        try:
            options = self._snapshot("fetch", effective_options)
        except Exception:
            await reservation.release()
            raise
        return await self._pool.invoke(
            lambda member: self._fetch(member, url, options),
            first=reservation,
            budget=budget,
        )

    async def _fetch(
        self, member: NativeAdapters, url: NormalizedURL, options: PreparedOptions | None
    ) -> URLFetchCandidate:
        adapter = self._adapter(member)
        if not isinstance(adapter, URLFetchProvider):
            raise TypeError("Web adapter does not support fetch")
        if options is None:
            return await adapter.fetch(url)
        return await adapter.fetch(url, effective_options=deepcopy(options))


class PooledAcademicProvider(_PooledProvider):
    _adapter = staticmethod(NativeAdapters.require_academic)

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[PaperSearchHit]:
        options = self._snapshot("search", effective_options)
        if options is None:
            return await self._pool.invoke(lambda member: self._adapter(member).search(query))
        return await self._pool.invoke(
            lambda member: self._adapter(member).search(query, effective_options=deepcopy(options))
        )


class PooledOAResolver:
    def __init__(
        self,
        pool: CredentialPool[NativeAdapters],
        *,
        effective_options: PreparedOptions | None = None,
    ) -> None:
        self.name = pool.name
        self._pool = pool
        self._options = deepcopy(effective_options)

    async def resolve(self, doi: str) -> OAResolution | None:
        if self._options is None:
            return await self._pool.invoke(lambda member: member.require_resolver().resolve(doi))
        return await self._pool.invoke(
            lambda member: member.require_resolver().resolve(
                doi, effective_options=deepcopy(self._options)
            )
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

    def require_reservation(
        self, first: FetchReservation
    ) -> CredentialReservation[PreparedLLMClient]:
        return self._pool.require_reservation(first)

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

        async def complete(client: PreparedLLMClient) -> str:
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
            lambda client: client.complete_json_prepared(invocation, messages, prepared)
        )
