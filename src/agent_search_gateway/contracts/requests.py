"""Strict search request fields, independent of runtime provider selection."""

from collections.abc import Mapping
from dataclasses import dataclass, field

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


def _require_text(value: object, message: str) -> str:
    if isinstance(value, str) and value.strip():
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


def _parse_entry(value: object) -> SearchEntry:
    if not isinstance(value, dict) or value.keys() - _ENTRY_FIELDS:
        raise InputFailure(ErrorCode.BAD_REQUEST, _INVALID_PROVIDERS)
    instance = None
    if "instance" in value:
        instance = _require_text(value["instance"], _INVALID_PROVIDERS)
    if "extra_body" not in value:
        return SearchEntry(instance)
    try:
        return SearchEntry(instance, validate_request_override(value["extra_body"]))
    except OptionError:
        pass
    raise InputFailure(ErrorCode.BAD_REQUEST, _INVALID_PROVIDERS)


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


def _entry_fields(entry: SearchEntry) -> dict[str, object]:
    fields: dict[str, object] = {}
    if entry.instance is not None:
        fields["instance"] = entry.instance
    if entry.extra_body is not None:
        fields["extra_body"] = validate_native(entry.extra_body)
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
