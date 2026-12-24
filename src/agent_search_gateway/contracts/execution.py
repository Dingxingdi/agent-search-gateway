"""Execution protocols, invocations and provider reservations."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, Protocol, TypeVar, cast, runtime_checkable

from ..url_normalization import NormalizedURL
from .results import KeywordSearchHit, OAResolution, PaperSearchHit, URLFetchCandidate

if TYPE_CHECKING:
    from ..credentials.pool import CredentialReservation
    from ..credentials.rate_limit import SelectionBudget
    from ..input_limits import PreparedInput
    from .instances import AdapterKey, NativeAdapter
    from .options import PreparedOptions

ChatMessage = Mapping[str, str]
AgentTextRunner = Callable[[str | None, Sequence[ChatMessage]], Awaitable[str]]


@dataclass(frozen=True, slots=True)
class LLMInvocation:
    provider: str
    model: str = field(repr=False)
    extra_body: Mapping[str, object] = field(default_factory=dict, repr=False)
    options_supplied: bool = field(default=False, repr=False)
    model_supplied: bool = field(default=False, repr=False)
    search_prepared: bool = field(default=False, repr=False)

    @property
    def private(self) -> bool:
        return (
            self.model_supplied
            or self.options_supplied
            or (self.search_prepared and bool(self.extra_body))
        )

    @property
    def diagnostic_model(self) -> str:
        return "-" if self.model_supplied else self.model


@dataclass(frozen=True, slots=True)
class AgentInvocation:
    provider: str
    model: str | None = field(default=None, repr=False)
    model_supplied: bool = field(default=False, repr=False)

    @property
    def diagnostic_model(self) -> str | None:
        return "-" if self.model_supplied else self.model


@runtime_checkable
class KeywordSearchProvider(Protocol):
    name: str

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]: ...


@runtime_checkable
class URLFetchProvider(Protocol):
    name: str

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate: ...


WebAdapter = KeywordSearchProvider | URLFetchProvider


class FetchReservation(Protocol):
    """A provider-owned ticket. Releasing it after handoff must be safe."""

    async def release(self) -> None: ...


class ReservableFetchProvider(URLFetchProvider, Protocol):
    async def try_reserve_fetch(self) -> FetchReservation | None: ...

    async def wait_fetch_available(self, budget: SelectionBudget) -> None: ...

    async def fetch_reserved(
        self,
        url: NormalizedURL,
        first: FetchReservation,
        budget: SelectionBudget,
        *,
        effective_options: PreparedOptions | None = None,
    ) -> URLFetchCandidate: ...


@runtime_checkable
class AcademicSearchProvider(Protocol):
    name: str

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[PaperSearchHit]: ...


@runtime_checkable
class OAResolver(Protocol):
    name: str

    async def resolve(self, doi: str) -> OAResolution | None: ...


class OAResolverMember(Protocol):
    """Physical OA adapter behind the DOI-only resolver facade."""

    name: str

    async def resolve(
        self, doi: str, *, effective_options: PreparedOptions | None = None
    ) -> OAResolution | None: ...


@dataclass(frozen=True, slots=True, repr=False)
class NativeAdapters:
    """Capabilities bound to one HTTP credential and executor."""

    web: WebAdapter | None = None
    academic: AcademicSearchProvider | None = None
    resolve: OAResolverMember | None = None

    endpoints: Mapping[AdapterKey, NativeAdapter] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "endpoints", MappingProxyType(dict(self.endpoints)))

    def require_web(self, key: AdapterKey | None = None) -> WebAdapter:
        if key is not None:
            return cast(WebAdapter, self.endpoints[key])
        if self.web is None:
            raise TypeError("Missing web adapter")
        return self.web

    def require_academic(self, key: AdapterKey | None = None) -> AcademicSearchProvider:
        if key is not None:
            return cast(AcademicSearchProvider, self.endpoints[key])
        if self.academic is None:
            raise TypeError("Missing academic adapter")
        return self.academic

    def require_resolver(self, key: AdapterKey | None = None) -> OAResolverMember:
        if key is not None:
            return cast(OAResolverMember, self.endpoints[key])
        if self.resolve is None:
            raise TypeError("Missing OA resolver")
        return self.resolve


@runtime_checkable
class LLMClient(Protocol):
    name: str

    async def complete_text(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> str: ...

    async def complete_json(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> Mapping[str, object]: ...


class PreparedLLMClient(Protocol):
    def prepare_request(
        self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
    ) -> PreparedInput: ...

    async def complete_text_prepared(
        self, invocation: LLMInvocation, messages: Sequence[ChatMessage], prepared: PreparedInput
    ) -> str: ...

    async def complete_json_prepared(
        self, invocation: LLMInvocation, messages: Sequence[ChatMessage], prepared: PreparedInput
    ) -> Mapping[str, object]: ...


class ReservableLLMClient(LLMClient, Protocol):
    async def try_reserve(self) -> CredentialReservation[PreparedLLMClient] | None: ...

    async def wait_available(self, budget: SelectionBudget) -> None: ...

    def prepare_request(
        self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
    ) -> PreparedInput: ...

    def require_reservation(
        self, first: FetchReservation
    ) -> CredentialReservation[PreparedLLMClient]: ...

    async def complete_text_reserved(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
        prepared: PreparedInput,
        *,
        first: CredentialReservation[PreparedLLMClient],
        budget: SelectionBudget,
    ) -> str: ...

    async def complete_json_reserved(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
        prepared: PreparedInput,
        *,
        first: CredentialReservation[PreparedLLMClient],
        budget: SelectionBudget,
    ) -> Mapping[str, object]: ...


FetchLLMStage = Literal["judge", "safety", "content_clean", "focus_summary"]
RawT = TypeVar("RawT")
ResultT = TypeVar("ResultT")
StageExecutor = Callable[
    [
        ReservableLLMClient,
        LLMInvocation,
        Sequence[ChatMessage],
        "PreparedInput",
        "CredentialReservation[PreparedLLMClient]",
        "SelectionBudget",
    ],
    Awaitable[RawT],
]


class StageScheduler(Protocol):
    """Run one logical stage, including selection and validation of each attempt."""

    async def run_stage(
        self,
        stage: FetchLLMStage,
        messages: Sequence[ChatMessage],
        execute: StageExecutor[RawT],
        validate: Callable[[RawT], ResultT],
        *,
        input_chars: int,
        focus_chars: int = 0,
    ) -> ResultT: ...
