"""Provider capabilities and exact instance identities."""

from dataclasses import dataclass
from typing import Literal, TypeAlias

PublicInterface: TypeAlias = Literal["web", "academic", "fetch"]
PUBLIC_INTERFACES: tuple[PublicInterface, ...] = ("web", "academic", "fetch")


@dataclass(frozen=True, slots=True)
class InstanceKey:
    provider: str
    instance: str


@dataclass(frozen=True, slots=True)
class ProviderCapabilities:
    search: bool
    fetch: bool
