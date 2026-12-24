"""Provider candidates, domain results and protocol responses."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import TypeAlias

from ..errors import ErrorCode
from ..url_normalization import NormalizedURL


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
class StageDecision:
    ok: bool
    reason: str = ""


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
