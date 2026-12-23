"""Side-effect-free domain and protocol data models."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum
from typing import TYPE_CHECKING, Literal, TypeAlias

from .errors import ErrorCode, ExecutionFailure
from .provider_options import NativeOptions, OptionsMap
from .url_normalization import NormalizedURL

if TYPE_CHECKING:
    from .providers.contracts import URLFetchCandidate


PublicInterface: TypeAlias = Literal["web", "academic", "fetch"]
PUBLIC_INTERFACES: tuple[PublicInterface, ...] = ("web", "academic", "fetch")
ProviderInventory: TypeAlias = tuple[tuple[str, tuple[PublicInterface, ...]], ...]


class URLStatus(StrEnum):
    NEED_FETCH = "need_fetch"
    NEED_JUDGE = "need_judge"
    NEED_CLEAN = "need_clean"
    NEED_SAFETY = "need_safety"
    READY = "ready"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class URLRecord:
    url: NormalizedURL
    raw_content: str = ""
    content: str = ""
    abstract: str = ""
    status: URLStatus = URLStatus.NEED_FETCH


@dataclass(frozen=True, slots=True)
class SearchRecord:
    url: NormalizedURL
    abstract: str


@dataclass(frozen=True, slots=True)
class PaperIdentifiers:
    doi: str = ""
    arxiv_id: str = ""
    semantic_scholar_id: str = ""
    openalex_id: str = ""
    dblp_key: str = ""
    core_id: str = ""


@dataclass(frozen=True, slots=True)
class PaperRecord:
    title: str
    authors: tuple[str, ...]
    abstract: str
    identifiers: PaperIdentifiers
    published_date: date | None
    updated_date: date | None
    url: NormalizedURL
    pdf_url: NormalizedURL | None
    venue: str
    topics: tuple[str, ...]
    citation_counts: Mapping[str, int]
    is_open_access: bool | None
    oa_status: str
    license: str
    sources: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class OAResolution:
    landing_url: NormalizedURL | None
    pdf_url: NormalizedURL | None
    is_open_access: bool
    oa_status: str = ""
    license: str = ""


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


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_attempts: int
    base_delay_seconds: float
    max_delay_seconds: float
    request_timeout_seconds: float


@dataclass(frozen=True, slots=True)
class StageDecision:
    ok: bool
    reason: str = ""


@dataclass(frozen=True, slots=True)
class SearchEntry:
    model: str | None = field(default=None, repr=False)
    extra_body: NativeOptions | None = field(default=None, repr=False)
    interface: Literal["web", "academic"] | None = None


@dataclass(frozen=True, slots=True)
class SearchRequest:
    keywords: tuple[str, ...] | None = field(default=None, repr=False)
    question: str | None = field(default=None, repr=False)
    providers: Mapping[str, tuple[SearchEntry, ...]] | None = field(default=None, repr=False)
    include_others: bool | None = None


@dataclass(frozen=True, slots=True)
class URLFetchRequest:
    url: str
    focus: str | None = None
    options: OptionsMap = field(default_factory=dict, repr=False)


@dataclass(frozen=True, slots=True)
class ShutdownRequest:
    pass


@dataclass(frozen=True, slots=True)
class StatusRequest:
    pass


Request: TypeAlias = SearchRequest | URLFetchRequest | ShutdownRequest | StatusRequest


@dataclass(frozen=True, slots=True)
class SuccessResponse:
    text: str
    ok: bool = field(default=True, init=False)


@dataclass(frozen=True, slots=True)
class ErrorResponse:
    error: ErrorCode
    message: str
    ok: bool = field(default=False, init=False)


Response: TypeAlias = SuccessResponse | ErrorResponse


@dataclass(frozen=True, slots=True)
class FetchOutcome:
    kind: Literal["accepted", "semantic_failure", "execution_failure"]
    candidate: URLFetchCandidate | None = None
    failures: tuple[ExecutionFailure, ...] = ()
