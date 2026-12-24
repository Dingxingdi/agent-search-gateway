"""Side-effect-free domain and protocol data models."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Literal, TypeAlias

from .contracts.instances import PublicInterface
from .contracts.options import NativeOptions, OptionsMap
from .errors import ExecutionFailure
from .url_normalization import NormalizedURL

if TYPE_CHECKING:
    from .contracts.results import URLFetchCandidate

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
class RetryPolicy:
    max_attempts: int
    base_delay_seconds: float
    max_delay_seconds: float
    request_timeout_seconds: float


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
class FetchOutcome:
    kind: Literal["accepted", "semantic_failure", "execution_failure"]
    candidate: URLFetchCandidate | None = None
    failures: tuple[ExecutionFailure, ...] = ()
