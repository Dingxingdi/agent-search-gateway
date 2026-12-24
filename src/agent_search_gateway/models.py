"""Side-effect-free domain and protocol data models."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, TypeAlias

from .contracts.instances import PublicInterface
from .contracts.options import NativeOptions, OptionsMap

ProviderInventory: TypeAlias = tuple[tuple[str, tuple[PublicInterface, ...]], ...]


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
