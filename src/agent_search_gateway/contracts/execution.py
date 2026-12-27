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
    search_prepared: bool = field(default=False, repr=False)

    @property
    def private(self) -> bool:
        return self.options_supplied or (self.search_prepared and bool(self.extra_body))

    @property
    def diagnostic_model(self) -> str:
        return self.model


@dataclass(frozen=True, slots=True)
class AgentInvocation:
    provider: str
    model: str | None = field(default=None, repr=False)

    @property
    def diagnostic_model(self) -> str | None:
        return self.model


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

    endpoints: Mapping[AdapterKey, NativeAdapter]

    def __post_init__(self) -> None:
        object.__setattr__(self, "endpoints", MappingProxyType(dict(self.endpoints)))

    def require_web(self, key: AdapterKey) -> WebAdapter:
        return cast(WebAdapter, self.endpoints[key])

    def require_academic(self, key: AdapterKey) -> AcademicSearchProvider:
        return cast(AcademicSearchProvider, self.endpoints[key])

    def require_resolver(self, key: AdapterKey) -> OAResolverMember:
        return cast(OAResolverMember, self.endpoints[key])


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


LLMPair = tuple[str, str]
LLM_PROTOCOL_PAIRS: frozenset[LLMPair] = frozenset(
    {
        ("openai", "chat_completions"),
        ("openai", "responses"),
        ("anthropic", "messages"),
        ("gemini", "interactions"),
    }
)
LLMAdapters = Mapping[LLMPair, PreparedLLMClient]


class ReservableLLMClient(LLMClient, Protocol):
    async def try_reserve(self) -> CredentialReservation[LLMAdapters] | None: ...

    async def wait_available(self, budget: SelectionBudget) -> None: ...

    def prepare_request(
        self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
    ) -> PreparedInput: ...

    def require_reservation(
        self, first: FetchReservation
    ) -> CredentialReservation[LLMAdapters]: ...

    async def complete_text_reserved(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
        prepared: PreparedInput,
        *,
        first: CredentialReservation[LLMAdapters],
        budget: SelectionBudget,
    ) -> str: ...

    async def complete_json_reserved(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
        prepared: PreparedInput,
        *,
        first: CredentialReservation[LLMAdapters],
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
        "CredentialReservation[LLMAdapters]",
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
