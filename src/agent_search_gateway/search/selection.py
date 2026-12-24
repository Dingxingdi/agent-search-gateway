"""Expand explicit and default search entries before checking input eligibility."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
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


@dataclass(frozen=True, slots=True)
class SelectionIndex:
    """The ordered, enabled selectors without targets, credentials or options."""

    groups: Mapping[str, tuple[InstanceKey, ...]]
    keys: frozenset[InstanceKey]

    @classmethod
    def from_view(cls, view: Mapping[InstanceKey, "BoundInstance"]) -> "SelectionIndex":
        grouped: dict[str, list[InstanceKey]] = {}
        for key in view:
            grouped.setdefault(key.provider, []).append(key)
        for keys in grouped.values():
            keys.sort(key=lambda key: view[key].resolved.interface == "academic")
        groups = {name: tuple(keys) for name, keys in grouped.items()}
        return cls(MappingProxyType(groups), frozenset(view))


def resolve_selection(
    request: SearchRequest, search_view: Mapping[InstanceKey, "BoundInstance"] | SelectionIndex
) -> tuple[Selected, ...]:
    """Validate all selectors against the enabled search view before expanding any entry."""
    index = (
        search_view
        if isinstance(search_view, SelectionIndex)
        else SelectionIndex.from_view(search_view)
    )
    grouped = index.groups
    claimed = request.providers or {}
    for name, entries in claimed.items():
        if name not in grouped or any(
            entry.instance is not None and InstanceKey(name, entry.instance) not in index.keys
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
