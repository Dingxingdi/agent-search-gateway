"""Validate and normalize the unified search request fields."""

from collections.abc import Mapping

from .contracts.options import OptionError, validate_native
from .errors import ErrorCode, InputFailure
from .models import SearchEntry, SearchRequest

_SEARCH_FIELDS = frozenset({"keywords", "question", "providers", "include_others"})
_ENTRY_FIELDS = frozenset({"model", "extra_body", "interface"})
_INVALID_PROVIDERS = "Invalid search providers"


def _require_text(value: object, message: str) -> str:
    if isinstance(value, str) and value.strip():
        try:
            value.encode("utf-8")
            return value
        except UnicodeEncodeError:
            # The encoding error retains the original text.
            pass
    raise InputFailure(ErrorCode.BAD_REQUEST, message)


def _normalize_text(value: object) -> str:
    return _require_text(value, "Search text must be a nonblank UTF-8 string").strip()


def _normalize_keywords(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise InputFailure(ErrorCode.BAD_REQUEST, "Keywords must be a nonempty array")
    return tuple(_normalize_text(term) for term in value)


def _parse_entry(value: object) -> SearchEntry:
    if not isinstance(value, dict) or value.keys() - _ENTRY_FIELDS:
        raise InputFailure(ErrorCode.BAD_REQUEST, _INVALID_PROVIDERS)
    interface = value.get("interface")
    if "interface" in value and interface not in ("web", "academic"):
        raise InputFailure(ErrorCode.BAD_REQUEST, _INVALID_PROVIDERS)
    model = _require_text(value["model"], _INVALID_PROVIDERS) if "model" in value else None
    try:
        extra_body = validate_native(value["extra_body"]) if "extra_body" in value else None
    except OptionError:
        pass
    else:
        return SearchEntry(model=model, extra_body=extra_body, interface=interface)
    raise InputFailure(ErrorCode.BAD_REQUEST, _INVALID_PROVIDERS)


def _parse_providers(value: object) -> dict[str, tuple[SearchEntry, ...]]:
    if not isinstance(value, dict) or not value:
        raise InputFailure(ErrorCode.BAD_REQUEST, _INVALID_PROVIDERS)

    providers: dict[str, tuple[SearchEntry, ...]] = {}
    for key, entries in value.items():
        selector = _require_text(key, _INVALID_PROVIDERS)
        if ":" in selector or not isinstance(entries, list) or not entries:
            raise InputFailure(ErrorCode.BAD_REQUEST, _INVALID_PROVIDERS)
        providers[selector] = tuple(_parse_entry(entry) for entry in entries)
    return providers


def parse_search_request(fields: Mapping[str, object]) -> SearchRequest:
    """Validate the supplied fields and preserve omitted wrappers."""
    if fields.keys() - _SEARCH_FIELDS:
        raise InputFailure(ErrorCode.BAD_REQUEST, "Unknown search request field")

    keywords = _normalize_keywords(fields["keywords"]) if "keywords" in fields else None
    question = _normalize_text(fields["question"]) if "question" in fields else None
    if keywords is None and question is None:
        raise InputFailure(ErrorCode.EMPTY_QUERY, "Provide keywords or a question")

    providers = _parse_providers(fields["providers"]) if "providers" in fields else None
    include_others = None
    if "include_others" in fields:
        flag = fields["include_others"]
        if type(flag) is not bool:
            raise InputFailure(ErrorCode.BAD_REQUEST, "Include others must be a boolean")
        include_others = flag
    return SearchRequest(
        keywords=keywords, question=question, providers=providers, include_others=include_others
    )
