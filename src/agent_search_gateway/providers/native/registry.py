"""Ordered native provider catalog, assembled without discovery or I/O."""

from collections.abc import Mapping
from types import MappingProxyType

from ...contracts.instances import ProviderDefinition
from .alphaxiv import DEFINITION as ALPHAXIV
from .baiduqianfan import DEFINITION as BAIDUQIANFAN
from .tavily import DEFINITION as TAVILY
from .zhihu import DEFINITION as ZHIHU


def definition_map(*providers: ProviderDefinition) -> Mapping[str, ProviderDefinition]:
    catalog: dict[str, ProviderDefinition] = {}
    for provider in providers:
        if provider.name == "antigravity":
            raise ValueError("antigravity is reserved for the built-in agent provider")
        if provider.name in catalog:
            raise ValueError(f"duplicate provider: {provider.name}")
        catalog[provider.name] = provider
    return MappingProxyType(catalog)


def builtin_definitions() -> Mapping[str, ProviderDefinition]:
    return definition_map(TAVILY, ZHIHU, BAIDUQIANFAN, ALPHAXIV)
