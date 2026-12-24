"""Provider capabilities and exact instance identities."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, TypeAlias

from .execution import AcademicSearchProvider, OAResolverMember, WebAdapter
from .inputs import SearchBinder
from .options import NativeOptions, OperationPolicy
from .results import KeywordSearchHit, OAResolution, PaperSearchHit, URLFetchCandidate

if TYPE_CHECKING:
    from ..observability import SecretValue
    from ..url_normalization import NormalizedURL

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


NativeInterface: TypeAlias = Literal["web", "academic", "fetch", "resolve"]
AdapterKey: TypeAlias = tuple[str, NativeInterface]
Requirement: TypeAlias = Literal["none", "optional", "required"]
NativeAdapter: TypeAlias = WebAdapter | AcademicSearchProvider | OAResolverMember
NativeResult: TypeAlias = KeywordSearchHit | PaperSearchHit | URLFetchCandidate | OAResolution

_RESULT_TYPES: Mapping[NativeInterface, type[NativeResult]] = {
    "web": KeywordSearchHit,
    "academic": PaperSearchHit,
    "fetch": URLFetchCandidate,
    "resolve": OAResolution,
}


@dataclass(frozen=True, slots=True)
class EndpointBinding:
    """One physical adapter factory and its pure preflight rules, with no resources."""

    factory: Callable[..., NativeAdapter]
    policy: OperationPolicy | None
    result_type: type[NativeResult]
    bind_search: SearchBinder | None = None
    supports_url: Callable[[NormalizedURL], bool] | None = None


@dataclass(frozen=True, slots=True)
class EndpointDefinition:
    default_interface: NativeInterface
    bindings: Mapping[NativeInterface, EndpointBinding] = field(hash=False)

    @classmethod
    def single(cls, interface: NativeInterface, binding: EndpointBinding) -> EndpointDefinition:
        return cls(interface, {interface: binding})

    def __post_init__(self) -> None:
        bindings = dict(self.bindings)
        if not bindings:
            raise ValueError("endpoint has no bindings")
        if self.default_interface not in bindings:
            raise ValueError("unsupported default interface")
        for interface, binding in bindings.items():
            if binding.result_type is not _RESULT_TYPES.get(interface):
                raise ValueError(f"invalid result type for {interface}")
            if (interface in ("web", "academic")) != (binding.bind_search is not None):
                raise ValueError(f"invalid search binder for {interface}")
            if interface != "fetch" and binding.supports_url is not None:
                raise ValueError(f"invalid URL predicate for {interface}")
        object.__setattr__(self, "bindings", MappingProxyType(bindings))


def endpoint_map(*entries: tuple[str, EndpointDefinition]) -> Mapping[str, EndpointDefinition]:
    """Index declarations before a duplicate endpoint can silently overwrite another."""
    endpoints: dict[str, EndpointDefinition] = {}
    for name, endpoint in entries:
        if name in endpoints:
            raise ValueError(f"duplicate endpoint: {name}")
        endpoints[name] = endpoint
    return MappingProxyType(endpoints)


@dataclass(frozen=True, slots=True)
class ProviderDefinition:
    """Native connection requirements shared by all endpoints of a provider."""

    name: str
    endpoints: Mapping[str, EndpointDefinition] = field(hash=False)
    authentication: Requirement = "required"
    contact: Requirement = "none"
    allowed_config_keys: frozenset[str] = frozenset({"api_url"})
    required_config_keys: frozenset[str] = frozenset({"api_url"})
    credential_override_keys: frozenset[str] = frozenset()
    validate_config: Callable[[Mapping[str, object], bool], None] | None = None
    transport_kind: Callable[[Mapping[str, object], bool], str] | None = None
    validate_defaults: (
        Callable[[Mapping[str, object], SecretValue | None, NativeOptions], None] | None
    ) = None

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("provider name must be non-empty")
        if not self.endpoints:
            raise ValueError("provider has no endpoints")
        if any(not key.strip() for key in self.endpoints):
            raise ValueError("endpoint name must be non-empty")
        for requirement in (self.authentication, self.contact):
            if requirement not in ("none", "optional", "required"):
                raise ValueError("invalid credential requirement")
        connection_keys = self.required_config_keys | self.credential_override_keys
        if not connection_keys <= self.allowed_config_keys:
            raise ValueError("inconsistent provider connection keys")
        object.__setattr__(self, "endpoints", MappingProxyType(dict(self.endpoints)))

    @property
    def credential_option_keys(self) -> frozenset[str]:
        addresses = {"api_url", "search_api_url", "fetch_api_url"}
        return self.allowed_config_keys & (addresses | self.credential_override_keys)
