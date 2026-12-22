"""Provider-facing contracts and candidate value objects."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from ..models import LLMInvocation, OAResolution
from ..url_normalization import NormalizedURL

if TYPE_CHECKING:
    from ..credential_pool import CredentialReservation
    from ..input_limits import PreparedInput
    from ..provider_options import PreparedOptions
    from ..rate_limit import SelectionBudget

ChatMessage = Mapping[str, str]
AgentTextRunner = Callable[[str | None, Sequence[ChatMessage]], Awaitable[str]]


@dataclass(frozen=True, slots=True)
class KeywordSearchHit:
    url: str
    title: str = ""
    snippet: str = ""
    raw_content: str = ""
    content: str = ""


@dataclass(frozen=True, slots=True)
class URLFetchCandidate:
    raw_content: str
    content: str = ""


@dataclass(frozen=True, slots=True)
class PaperSearchHit:
    source: str
    source_id: str
    title: str
    authors: tuple[str, ...] = ()
    abstract: str = ""
    doi: str = ""
    arxiv_id: str = ""
    published_date: date | None = None
    updated_date: date | None = None
    url: str = ""
    pdf_url: str = ""
    venue: str = ""
    topics: tuple[str, ...] = ()
    citation_count: int | None = None
    is_open_access: bool | None = None
    oa_status: str = ""
    license: str = ""


@dataclass(frozen=True, slots=True)
class ProviderCapabilities:
    search: bool
    fetch: bool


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

    def require_web(self) -> WebAdapter:
        if self.web is None:
            raise TypeError("Missing web adapter")
        return self.web

    def require_academic(self) -> AcademicSearchProvider:
        if self.academic is None:
            raise TypeError("Missing academic adapter")
        return self.academic

    def require_resolver(self) -> OAResolverMember:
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
