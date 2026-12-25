"""Ordered native provider catalog, assembled without discovery or I/O."""

from collections.abc import Mapping
from types import MappingProxyType

from ...contracts.instances import ProviderDefinition
from .alphaxiv import DEFINITION as ALPHAXIV
from .anysearch import DEFINITION as ANYSEARCH
from .apify import DEFINITION as APIFY
from .arxiv import DEFINITION as ARXIV
from .baiduqianfan import DEFINITION as BAIDUQIANFAN
from .brave import DEFINITION as BRAVE
from .brightdata import DEFINITION as BRIGHTDATA
from .context_dev import DEFINITION as CONTEXT_DEV
from .core import DEFINITION as CORE
from .crossref import DEFINITION as CROSSREF
from .dblp import DEFINITION as DBLP
from .decodo import DEFINITION as DECODO
from .deepseek import DEFINITION as DEEPSEEK
from .doubao import DEFINITION as DOUBAO
from .epochal import DEFINITION as EPOCHAL
from .exa import DEFINITION as EXA
from .firecrawl import DEFINITION as FIRECRAWL
from .jina import DEFINITION as JINA
from .keenable import DEFINITION as KEENABLE
from .langsearch import DEFINITION as LANGSEARCH
from .linkup import DEFINITION as LINKUP
from .nimble import DEFINITION as NIMBLE
from .open_websearch import DEFINITION as OPEN_WEBSEARCH
from .openalex import DEFINITION as OPENALEX
from .parallel import DEFINITION as PARALLEL
from .scrape_do import DEFINITION as SCRAPE_DO
from .scrapegraphai import DEFINITION as SCRAPEGRAPHAI
from .scraperapi import DEFINITION as SCRAPERAPI
from .scrapingant import DEFINITION as SCRAPINGANT
from .scrapingdog import DEFINITION as SCRAPINGDOG
from .semantic_scholar import DEFINITION as SEMANTIC_SCHOLAR
from .serpapi import DEFINITION as SERPAPI
from .tavily import DEFINITION as TAVILY
from .tinyfish import DEFINITION as TINYFISH
from .unpaywall import DEFINITION as UNPAYWALL
from .valyu import DEFINITION as VALYU
from .youcom import DEFINITION as YOUCOM
from .yuanbao import DEFINITION as YUANBAO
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
        ARXIV,
        SEMANTIC_SCHOLAR,
        OPENALEX,
        DBLP,
        CROSSREF,
        CORE,
        UNPAYWALL,
        FIRECRAWL,
        EXA,
        ANYSEARCH,
        BRAVE,
        EPOCHAL,
        DECODO,
        SCRAPE_DO,
        SCRAPERAPI,
        SCRAPINGANT,
        SCRAPINGDOG,
        SCRAPEGRAPHAI,
        SERPAPI,
        JINA,
        CONTEXT_DEV,
        DOUBAO,
        KEENABLE,
        LANGSEARCH,
        NIMBLE,
        OPEN_WEBSEARCH,
        YUANBAO,
    )
