"""Expand explicit and default search entries before checking input eligibility."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..contracts.instances import InstanceKey
from ..contracts.requests import SearchEntry, SearchRequest
from ..errors import ErrorCode, InputFailure

if TYPE_CHECKING:
    from ..runtime.bindings import BoundInstance


@dataclass(frozen=True, slots=True)
class Selected:
    key: InstanceKey
    ordinal: int
    position: int
    entry: SearchEntry = field(repr=False)


def _group_keys(
    search_view: Mapping[InstanceKey, "BoundInstance"],
) -> dict[str, list[InstanceKey]]:
    """Keep provider order and stably place web before academic within each provider."""
    grouped: dict[str, list[InstanceKey]] = {}
    for key in search_view:
        grouped.setdefault(key.provider, []).append(key)
    for keys in grouped.values():
        keys.sort(key=lambda key: search_view[key].resolved.interface == "academic")
    return grouped


def resolve_selection(
    request: SearchRequest, search_view: Mapping[InstanceKey, "BoundInstance"]
) -> tuple[Selected, ...]:
    """Validate all selectors against the enabled search view before expanding any entry."""
    grouped = _group_keys(search_view)
    claimed = request.providers or {}
    for name, entries in claimed.items():
        if name not in grouped or any(
            entry.instance is not None and InstanceKey(name, entry.instance) not in search_view
            for entry in entries
        ):
            raise InputFailure(ErrorCode.BAD_REQUEST, "Search selector has no enabled match")

    include_defaults = request.providers is None or request.include_others is True
    defaults = (SearchEntry(),) if include_defaults else ()
    selected: list[Selected] = []
    for name, keys in grouped.items():
        for ordinal, entry in enumerate(claimed.get(name, defaults)):
            matches = keys if entry.instance is None else (InstanceKey(name, entry.instance),)
            for key in matches:
                selected.append(Selected(key, ordinal, len(selected), entry))
    return tuple(selected)
