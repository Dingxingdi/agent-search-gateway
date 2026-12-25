"""Contract-realistic provider and LLM fakes."""

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from copy import deepcopy

from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.contracts.execution import (
    ChatMessage,
    LLMInvocation,
    NativeAdapters,
    WebAdapter,
)
from agent_search_gateway.contracts.instances import AdapterKey, InstanceKey
from agent_search_gateway.contracts.options import NativeOptions, OperationPolicy, PreparedOptions
from agent_search_gateway.contracts.results import (
    KeywordSearchHit,
    OAResolution,
    PaperSearchHit,
    URLFetchCandidate,
)
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.credentials.rate_limit import RateGate
from agent_search_gateway.errors import ExecutionFailure
from agent_search_gateway.providers.native.pooled import PooledWebProvider
from agent_search_gateway.url_normalization import NormalizedURL


class FakeKeywordSearchProvider:
    def __init__(
        self,
        name: str,
        result: Sequence[KeywordSearchHit] = (),
        failure: ExecutionFailure | None = None,
    ) -> None:
        self.name = name
        self.result = list(result)
        self.failure = failure
        self.calls: list[str] = []
        self.options_calls: list[PreparedOptions | None] = []

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        self.calls.append(query)
        self.options_calls.append(deepcopy(effective_options))
        if self.failure is not None:
            raise self.failure
        return list(self.result)


class FakeAcademicSearchProvider:
    def __init__(
        self,
        name: str,
        result: Sequence[PaperSearchHit] = (),
        failure: ExecutionFailure | None = None,
    ) -> None:
        self.name = name
        self.result = list(result)
        self.failure = failure
        self.calls: list[str] = []
        self.options_calls: list[PreparedOptions | None] = []

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[PaperSearchHit]:
        self.calls.append(query)
        self.options_calls.append(deepcopy(effective_options))
        if self.failure is not None:
            raise self.failure
        return list(self.result)


class FakeOAResolver:
    name = "unpaywall"

    def __init__(
        self,
        result: OAResolution | None = None,
        failure: ExecutionFailure | None = None,
    ) -> None:
        self.result = result
        self.failure = failure
        self.calls: list[str] = []

    async def resolve(self, doi: str) -> OAResolution | None:
        self.calls.append(doi)
        if self.failure is not None:
            raise self.failure
        return self.result


class FakeURLFetchProvider:
    def __init__(
        self,
        name: str,
        result: URLFetchCandidate | None = None,
        failure: ExecutionFailure | None = None,
    ) -> None:
        self.name = name
        self.result = result or URLFetchCandidate(raw_content="fake raw")
        self.failure = failure
        self.calls: list[NormalizedURL] = []
        self.options_calls: list[PreparedOptions | None] = []

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        self.calls.append(url)
        self.options_calls.append(deepcopy(effective_options))
        if self.failure is not None:
            raise self.failure
        return self.result


class FakeLLMClient:
    def __init__(
        self,
        name: str,
        *,
        text_result: str = "fake text",
        json_result: Mapping[str, object] | None = None,
        failure: ExecutionFailure | None = None,
    ) -> None:
        self.name = name
        self.text_result = text_result
        self.json_result = dict(json_result or {"ok": True})
        self.failure = failure
        self.text_calls: list[tuple[LLMInvocation, tuple[ChatMessage, ...]]] = []
        self.json_calls: list[tuple[LLMInvocation, tuple[ChatMessage, ...]]] = []
        self.close_calls = 0

    async def complete_text(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> str:
        self.text_calls.append((invocation, tuple(messages)))
        if self.failure is not None:
            raise self.failure
        return self.text_result

    async def complete_json(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> Mapping[str, object]:
        self.json_calls.append((invocation, tuple(messages)))
        if self.failure is not None:
            raise self.failure
        return dict(self.json_result)

    async def aclose(self) -> None:
        self.close_calls += 1


def pooled_web(
    adapter: WebAdapter,
    capacity: CapacityGate | None = None,
    rate: RateGate | None = None,
    *,
    adapter_key: AdapterKey,
    policies: Mapping[str, OperationPolicy] | None = None,
    extra_body: Mapping[str, NativeOptions] | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> PooledWebProvider:
    return PooledWebProvider(
        CredentialPool(
            "web",
            adapter.name,
            [CredentialMember(NativeAdapters({adapter_key: adapter}), capacity, rate)],
            monotonic=monotonic,
            sleep=sleep,
        ),
        key=InstanceKey(adapter.name, adapter_key[0]),
        adapter_key=adapter_key,
        policies=policies,
        extra_body=extra_body,
    )
