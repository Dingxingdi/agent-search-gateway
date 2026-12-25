"""Strict Search and Fetch fields, independent of runtime provider selection."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TypeAlias

from ..errors import ErrorCode, InputFailure
from .options import NativeOptions, OptionError, validate_native, validate_request_override


@dataclass(frozen=True, slots=True)
class SearchEntry:
    instance: str | None = field(default=None, repr=False)
    extra_body: NativeOptions | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class SearchRequest:
    keywords: tuple[str, ...] | None = field(default=None, repr=False)
    question: str | None = field(default=None, repr=False)
    providers: Mapping[str, tuple[SearchEntry, ...]] | None = field(default=None, repr=False)
    include_others: bool | None = None


_SEARCH_FIELDS = frozenset({"keywords", "question", "providers", "include_others"})
_ENTRY_FIELDS = frozenset({"instance", "extra_body"})
_INVALID_PROVIDERS = (
    "Invalid search providers. Entries accept only instance and extra_body. "
    "Use 'asg status' to choose an instance."
)
_INVALID_TEXT = "Search text must be a nonblank UTF-8 string"


def _require_text(value: object, message: str, *, allow_blank: bool = False) -> str:
    if isinstance(value, str) and (allow_blank or value.strip()):
        try:
            value.encode("utf-8")
            return value
        except UnicodeEncodeError:
            # The encoding error retains the original text.
            pass
    raise InputFailure(ErrorCode.BAD_REQUEST, message)


def _normalize_keywords(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise InputFailure(ErrorCode.BAD_REQUEST, "Keywords must be a nonempty array")
    return tuple(_require_text(term, _INVALID_TEXT).strip() for term in value)


def _parse_extra_body(row: dict[str, object], message: str) -> NativeOptions | None:
    if "extra_body" not in row:
        return None
    try:
        return validate_request_override(row["extra_body"])
    except OptionError:
        pass
    raise InputFailure(ErrorCode.BAD_REQUEST, message)


def _parse_entry(value: object) -> SearchEntry:
    if not isinstance(value, dict) or value.keys() - _ENTRY_FIELDS:
        raise InputFailure(ErrorCode.BAD_REQUEST, _INVALID_PROVIDERS)
    instance = None
    if "instance" in value:
        instance = _require_text(value["instance"], _INVALID_PROVIDERS)
    return SearchEntry(instance, _parse_extra_body(value, _INVALID_PROVIDERS))


def _parse_providers(value: object) -> dict[str, tuple[SearchEntry, ...]]:
    if not isinstance(value, dict) or not value:
        raise InputFailure(ErrorCode.BAD_REQUEST, _INVALID_PROVIDERS)

    providers: dict[str, tuple[SearchEntry, ...]] = {}
    for key, entries in value.items():
        provider = _require_text(key, _INVALID_PROVIDERS)
        if ":" in provider or not isinstance(entries, list) or not entries:
            raise InputFailure(ErrorCode.BAD_REQUEST, _INVALID_PROVIDERS)
        providers[provider] = tuple(_parse_entry(entry) for entry in entries)
    return providers


def parse_search_request(fields: object) -> SearchRequest:
    """Trim individual keywords and preserve the question and exact names verbatim."""
    if not isinstance(fields, dict) or fields.keys() - _SEARCH_FIELDS:
        raise InputFailure(
            ErrorCode.BAD_REQUEST, "Invalid search request. See 'asg status' for instances."
        )

    keywords = _normalize_keywords(fields["keywords"]) if "keywords" in fields else None
    question = _require_text(fields["question"], _INVALID_TEXT) if "question" in fields else None
    providers = _parse_providers(fields["providers"]) if "providers" in fields else None
    include_others = None
    if "include_others" in fields:
        flag = fields["include_others"]
        if type(flag) is not bool:
            raise InputFailure(ErrorCode.BAD_REQUEST, "Include others must be a boolean")
        include_others = flag
    if keywords is None and question is None:
        raise InputFailure(ErrorCode.EMPTY_QUERY, "Provide keywords or a question")
    return SearchRequest(
        keywords=keywords, question=question, providers=providers, include_others=include_others
    )


def _body_fields(body: NativeOptions | None) -> dict[str, object]:
    return {} if body is None else {"extra_body": validate_native(body)}


def _entry_fields(entry: SearchEntry) -> dict[str, object]:
    fields: dict[str, object] = {}
    if entry.instance is not None:
        fields["instance"] = entry.instance
    fields.update(_body_fields(entry.extra_body))
    return fields


def search_request_fields(request: SearchRequest) -> dict[str, object]:
    """Return independent JSON fields, preserving explicit false and empty entries."""
    fields: dict[str, object] = {}
    if request.keywords is not None:
        fields["keywords"] = list(request.keywords)
    if request.question is not None:
        fields["question"] = request.question
    if request.providers is not None:
        fields["providers"] = {
            key: [_entry_fields(entry) for entry in entries]
            for key, entries in request.providers.items()
        }
    if request.include_others is not None:
        fields["include_others"] = request.include_others
    return fields


@dataclass(frozen=True, slots=True)
class FetchInstanceOverride:
    extra_body: NativeOptions | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class FetchOverrides:
    extra_body: NativeOptions | None = field(default=None, repr=False)
    instances: Mapping[str, FetchInstanceOverride] | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class URLFetchRequest:
    url: str = field(repr=False)
    focus: str | None = field(default=None, repr=False)
    options: Mapping[str, FetchOverrides] = field(default_factory=dict, repr=False)


_FETCH_FIELDS = frozenset({"url", "focus", "options"})
_INVALID_FETCH = "Invalid fetch options. Use extra_body or instances with names from 'asg status'."


def _parse_fetch_overrides(row: object) -> FetchOverrides:
    if not isinstance(row, dict) or row.keys() - {"extra_body", "instances"}:
        raise InputFailure(ErrorCode.BAD_REQUEST, _INVALID_FETCH)
    body = _parse_extra_body(row, _INVALID_FETCH)
    if "instances" not in row:
        return FetchOverrides(body)
    entries = row["instances"]
    if not isinstance(entries, dict):
        raise InputFailure(ErrorCode.BAD_REQUEST, _INVALID_FETCH)
    instances = {}
    for key, entry in entries.items():
        name = _require_text(key, _INVALID_FETCH)
        if not isinstance(entry, dict) or entry.keys() - {"extra_body"}:
            raise InputFailure(ErrorCode.BAD_REQUEST, _INVALID_FETCH)
        instances[name] = FetchInstanceOverride(_parse_extra_body(entry, _INVALID_FETCH))
    return FetchOverrides(body, instances)


def parse_fetch_request(fields: object) -> URLFetchRequest:
    """Decode a Fetch request without selecting instances or normalizing the URL."""
    if not isinstance(fields, dict) or not {"url", "focus"} <= fields.keys() <= _FETCH_FIELDS:
        raise InputFailure(ErrorCode.BAD_REQUEST, "Invalid fetch request")
    url = _require_text(fields["url"], "Invalid fetch request", allow_blank=True)
    focus = fields["focus"]
    if focus is not None:
        focus = _require_text(focus, "Invalid fetch request", allow_blank=True)
    options = fields.get("options", {})
    if not isinstance(options, dict):
        raise InputFailure(ErrorCode.BAD_REQUEST, _INVALID_FETCH)
    return URLFetchRequest(
        url,
        focus,
        {
            _require_text(name, _INVALID_FETCH): _parse_fetch_overrides(row)
            for name, row in options.items()
        },
    )


def fetch_request_fields(request: URLFetchRequest) -> dict[str, object]:
    """Own the encoded JSON and preserve each explicitly named, even empty, target."""
    fields: dict[str, object] = {"url": request.url, "focus": request.focus}
    if request.options:
        options = {}
        for provider, override in request.options.items():
            row = _body_fields(override.extra_body)
            if override.instances is not None:
                row["instances"] = {
                    name: _body_fields(entry.extra_body)
                    for name, entry in override.instances.items()
                }
            options[provider] = row
        fields["options"] = options
    return fields


@dataclass(frozen=True, slots=True)
class ShutdownRequest:
    pass


@dataclass(frozen=True, slots=True)
class StatusRequest:
    pass


Request: TypeAlias = SearchRequest | URLFetchRequest | ShutdownRequest | StatusRequest
