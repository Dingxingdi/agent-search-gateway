"""Read-only capability index for the provider configuration namespace."""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, TypeAlias

from .academic.registry import (
    AcademicProviderRegistration,
    AcademicProviderRegistry,
    OAResolverRegistration,
    OAResolverRegistry,
)
from .registry import ProviderRegistry, WebProviderRegistration

ANTIGRAVITY = "antigravity"

ProviderInterface = Literal["web", "academic", "fetch", "resolve"]
ProviderOperation = Literal["search", "fetch", "resolve"]
NativeRegistration: TypeAlias = (
    WebProviderRegistration | AcademicProviderRegistration | OAResolverRegistration
)


@dataclass(frozen=True, slots=True)
class ProviderCapability:
    """An operation bound to its native registration, or to the built-in agent."""

    operation: ProviderOperation
    registration: NativeRegistration | None


ProviderCatalog: TypeAlias = Mapping[str, Mapping[ProviderInterface, ProviderCapability]]


def build_provider_catalog(
    registry: ProviderRegistry,
    academic_registry: AcademicProviderRegistry,
    oa_resolver_registry: OAResolverRegistry,
) -> ProviderCatalog:
    """Merge capabilities by name in Web, Academic, then OA registration order."""
    catalog: dict[str, dict[ProviderInterface, ProviderCapability]] = {}
    for web in registry.list_in_registration_order():
        interfaces = catalog.setdefault(web.name, {})
        if web.capabilities.search:
            interfaces["web"] = ProviderCapability("search", web)
        if web.capabilities.fetch:
            interfaces["fetch"] = ProviderCapability("fetch", web)
    for academic in academic_registry.list_in_registration_order():
        catalog.setdefault(academic.name, {})["academic"] = ProviderCapability("search", academic)
    for resolver in oa_resolver_registry.list_in_registration_order():
        catalog.setdefault(resolver.name, {})["resolve"] = ProviderCapability("resolve", resolver)

    if ANTIGRAVITY in catalog:
        raise ValueError("antigravity is reserved for the built-in agent provider")
    catalog[ANTIGRAVITY] = {
        "web": ProviderCapability("search", None),
        "academic": ProviderCapability("search", None),
        "fetch": ProviderCapability("fetch", None),
    }

    return MappingProxyType(
        {name: MappingProxyType(interfaces) for name, interfaces in catalog.items()}
    )


def validate_custom_llm(name: str, provider_type: object, catalog: Collection[str]) -> None:
    """Check a custom declaration against all reserved names, independent of enablement."""
    if not name.strip() or ":" in name:
        raise ValueError("Custom provider name must be non-empty and contain no colon")
    if name in catalog:
        raise ValueError(f"providers.{name} is reserved for a built-in provider")
    if not isinstance(provider_type, str) or provider_type != "llm":
        raise ValueError(f'providers.{name}.type must be "llm"')
