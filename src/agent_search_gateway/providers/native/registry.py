"""Ordered native provider catalog, assembled without discovery or I/O."""

from collections.abc import Mapping
from types import MappingProxyType

from ...contracts.instances import ProviderDefinition
from .alphaxiv import DEFINITION as ALPHAXIV
from .apify import DEFINITION as APIFY
from .baiduqianfan import DEFINITION as BAIDUQIANFAN
from .brightdata import DEFINITION as BRIGHTDATA
from .deepseek import DEFINITION as DEEPSEEK
from .linkup import DEFINITION as LINKUP
from .parallel import DEFINITION as PARALLEL
from .tavily import DEFINITION as TAVILY
from .tinyfish import DEFINITION as TINYFISH
from .valyu import DEFINITION as VALYU
from .youcom import DEFINITION as YOUCOM
from .zenrows import DEFINITION as ZENROWS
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
    return definition_map(
        TAVILY,
        ZHIHU,
        BAIDUQIANFAN,
        ALPHAXIV,
        VALYU,
        BRIGHTDATA,
        ZENROWS,
        LINKUP,
        PARALLEL,
        TINYFISH,
        YOUCOM,
        DEEPSEEK,
        APIFY,
    )
