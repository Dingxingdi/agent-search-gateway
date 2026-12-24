"""Built-in first-version web provider registrations."""

from dataclasses import replace

from ..contracts.inputs import prefer_terms
from ..contracts.instances import ProviderCapabilities
from .http import validate_https_config
from .native.alphaxiv.get_paper_content import AlphaXivFetchAdapter
from .native.anysearch.search import AnySearchAdapter
from .native.apify.web_fetch import ApifyWebFetch
from .native.apify.web_search import ApifyWebSearch
from .native.brave.web_search import BraveWebSearch
from .native.brightdata.request import BrightDataFetch, BrightDataSearch
from .native.context_dev.web_scrape import ContextDevWebScrape
from .native.context_dev.web_search import ContextDevWebSearch
from .native.decodo.scrape import DecodoScrape
from .native.decodo.search import DecodoSearch
from .native.deepseek.fetch import DeepSeekFetch
from .native.deepseek.search import DeepSeekSearch
from .native.doubao.fetch import DoubaoFetch
from .native.doubao.web_search import DoubaoWebSearch
from .native.epochal.fetch import EpochalFetch
from .native.epochal.search import EpochalSearch
from .native.exa.contents import ExaContents
from .native.exa.search import ExaSearch
from .native.firecrawl.scrape import FirecrawlScrape
from .native.firecrawl.search import FirecrawlSearch
from .native.jina.reader import JinaReaderAdapter
from .native.keenable.fetch import KeenableFetch
from .native.keenable.search import KeenableSearch
from .native.langsearch.web_search import LangSearchAdapter
from .native.linkup.fetch import LinkupFetch
from .native.linkup.search import LinkupSearch
from .native.linkup.search import bind_search as bind_linkup
from .native.nimble.extract import NimbleExtract
from .native.nimble.search import NimbleSearch
from .native.open_websearch.fetch_web import OpenWebFetch
from .native.open_websearch.search import OpenWebSearch
from .native.parallel.extract import ParallelExtract
from .native.parallel.search import ParallelSearch
from .native.parallel.search import bind_search as bind_parallel
from .native.scrape_do.google_search import ScrapeDoGoogleSearch
from .native.scrape_do.scrape import ScrapeDoScrape
from .native.scrapegraphai.scrape import ScrapeGraphAIScrape
from .native.scrapegraphai.search import ScrapeGraphAISearch
from .native.scraperapi.google_search import ScraperAPIGoogleSearch
from .native.scraperapi.scrape import ScraperAPIScrape
from .native.scrapingant.markdown import ScrapingAntAdapter
from .native.scrapingdog.google import ScrapingDogGoogle
from .native.scrapingdog.scrape import ScrapingDogScrape
from .native.serpapi.search import SerpApiAdapter
from .native.tavily.extract import TavilyExtract
from .native.tavily.search import TavilySearch
from .native.tinyfish.fetch import TinyFishFetch
from .native.tinyfish.search import TinyFishSearch
from .native.tinyfish.search import bind_search as bind_tinyfish
from .native.valyu.contents import ValyuContents
from .native.valyu.search import ValyuSearch
from .native.youcom.contents import YouComContents
from .native.youcom.search import YouComSearch
from .native.yuanbao.search_pro import YuanbaoAdapter
from .native.zenrows.scrape import ZenRowsFetch, ZenRowsSearch
from .registry import ProviderRegistry, WebProviderRegistration
from .web.baiduqianfan import BaiduQianfanAdapter
from .web.zhihu import ZhihuAdapter


class ContextDevAdapter(ContextDevWebSearch, ContextDevWebScrape):
    """Combined factory for the legacy web registry until the instance cutover."""


class DoubaoAdapter(DoubaoWebSearch, DoubaoFetch):
    """Combined factory for the legacy web registry until the instance cutover."""


class KeenableAdapter(KeenableSearch, KeenableFetch):
    """Combined factory for the legacy web registry until the instance cutover."""


class NimbleAdapter(NimbleSearch, NimbleExtract):
    """Combined factory for the legacy web registry until the instance cutover."""


class OpenWebSearchAdapter(OpenWebSearch, OpenWebFetch):
    """Combined factory for the legacy web registry until the instance cutover."""


class ScrapeDoAdapter(ScrapeDoGoogleSearch, ScrapeDoScrape):
    """Combined factory for the legacy web registry until the instance cutover."""


class ScraperAPIAdapter(ScraperAPIGoogleSearch, ScraperAPIScrape):
    """Combined factory for the legacy web registry until the instance cutover."""


class ScrapingDogAdapter(ScrapingDogGoogle, ScrapingDogScrape):
    """Combined factory for the legacy web registry until the instance cutover."""


class ScrapeGraphAIAdapter(ScrapeGraphAISearch, ScrapeGraphAIScrape):
    """Combined factory for the legacy web registry until the instance cutover."""


class FirecrawlAdapter(FirecrawlSearch, FirecrawlScrape):
    """Combined factory for the legacy web registry until the instance cutover."""


class ExaAdapter(ExaSearch, ExaContents):
    """Combined factory for the legacy web registry until the instance cutover."""


class EpochalAdapter(EpochalSearch, EpochalFetch):
    """Combined factory for the legacy web registry until the instance cutover."""


class DecodoAdapter(DecodoSearch, DecodoScrape):
    """Combined factory for the legacy web registry until the instance cutover."""


class YouComAdapter(YouComSearch, YouComContents):
    """Combined factory for the legacy web registry until the instance cutover."""


class DeepSeekAdapter(DeepSeekSearch, DeepSeekFetch):
    """Combined factory for the legacy web registry until the instance cutover."""

    # Legacy pools can retry unsupported Vercel options on a native member.
    search_policy = replace(DeepSeekSearch.search_policy, validate_transport=None)
    fetch_policy = replace(DeepSeekFetch.fetch_policy, validate_transport=None)


class ApifyAdapter(ApifyWebSearch, ApifyWebFetch):
    """Combined factory for the legacy web registry until the instance cutover."""


class LinkupAdapter(LinkupSearch, LinkupFetch):
    """Combined factory for the legacy web registry until the instance cutover."""


class ParallelAdapter(ParallelSearch, ParallelExtract):
    """Combined factory for the legacy web registry until the instance cutover."""


class TinyFishAdapter(TinyFishSearch, TinyFishFetch):
    """Combined factory for the legacy web registry until the instance cutover."""


class TavilyAdapter(TavilySearch, TavilyExtract):
    """Combined factory for the legacy web registry until the instance cutover."""


class ValyuAdapter(ValyuSearch, ValyuContents):
    """Combined factory for the legacy web registry until the instance cutover."""


class BrightDataAdapter(BrightDataSearch, BrightDataFetch):
    """Combined factory for the legacy web registry until the instance cutover."""


class ZenRowsAdapter(ZenRowsSearch, ZenRowsFetch):
    """Combined factory for the legacy web registry until the instance cutover."""


def build_default_registry() -> ProviderRegistry:
    registry = ProviderRegistry()
    registrations = (
        WebProviderRegistration(
            "tavily",
            ProviderCapabilities(search=True, fetch=True),
            TavilyAdapter,
            frozenset({"api_url"}),
            required_config_keys=frozenset({"api_url"}),
            operation_policies={
                "search": TavilyAdapter.search_policy,
                "fetch": TavilyAdapter.fetch_policy,
            },
        ),
        WebProviderRegistration(
            "firecrawl",
            ProviderCapabilities(search=True, fetch=True),
            FirecrawlAdapter,
            frozenset({"api_url"}),
            required_config_keys=frozenset({"api_url"}),
            operation_policies={
                "search": FirecrawlAdapter.search_policy,
                "fetch": FirecrawlAdapter.fetch_policy,
            },
        ),
        WebProviderRegistration(
            "exa",
            ProviderCapabilities(search=True, fetch=True),
            ExaAdapter,
            frozenset({"api_url"}),
            required_config_keys=frozenset({"api_url"}),
            operation_policies={
                "search": ExaAdapter.search_policy,
                "fetch": ExaAdapter.fetch_policy,
            },
        ),
        WebProviderRegistration(
            "linkup",
            ProviderCapabilities(search=True, fetch=True),
            LinkupAdapter,
            frozenset({"api_url"}),
            required_config_keys=frozenset({"api_url"}),
            operation_policies={
                "search": LinkupAdapter.search_policy,
                "fetch": LinkupAdapter.fetch_policy,
            },
            bind_search=bind_linkup,
        ),
        WebProviderRegistration(
            "brave",
            ProviderCapabilities(search=True, fetch=False),
            BraveWebSearch,
            frozenset({"api_url"}),
            required_config_keys=frozenset({"api_url"}),
            operation_policies={"search": BraveWebSearch.search_policy},
        ),
        WebProviderRegistration(
            "anysearch",
            ProviderCapabilities(search=True, fetch=False),
            AnySearchAdapter,
            frozenset({"api_url"}),
            required_config_keys=frozenset({"api_url"}),
            operation_policies={"search": AnySearchAdapter.search_policy},
        ),
        WebProviderRegistration(
            "tinyfish",
            ProviderCapabilities(search=True, fetch=True),
            TinyFishAdapter,
            frozenset({"search_api_url", "fetch_api_url"}),
            required_config_keys=frozenset({"search_api_url", "fetch_api_url"}),
            operation_policies={
                "search": TinyFishAdapter.search_policy,
                "fetch": TinyFishAdapter.fetch_policy,
            },
            bind_search=bind_tinyfish,
        ),
        WebProviderRegistration(
            "parallel",
            ProviderCapabilities(search=True, fetch=True),
            ParallelAdapter,
            frozenset({"api_url"}),
            required_config_keys=frozenset({"api_url"}),
            operation_policies={
                "search": ParallelAdapter.search_policy,
                "fetch": ParallelAdapter.fetch_policy,
            },
            bind_search=bind_parallel,
        ),
        WebProviderRegistration(
            "brightdata",
            ProviderCapabilities(search=True, fetch=True),
            BrightDataAdapter,
            frozenset({"api_url", "search_zone", "fetch_zone"}),
            required_config_keys=frozenset({"api_url", "search_zone", "fetch_zone"}),
            credential_override_keys=frozenset({"search_zone", "fetch_zone"}),
            operation_policies={
                "search": BrightDataAdapter.search_policy,
                "fetch": BrightDataAdapter.fetch_policy,
            },
        ),
        WebProviderRegistration(
            "scrape_do",
            ProviderCapabilities(search=True, fetch=True),
            ScrapeDoAdapter,
            frozenset({"api_url"}),
            required_config_keys=frozenset({"api_url"}),
            operation_policies={
                "search": ScrapeDoAdapter.search_policy,
                "fetch": ScrapeDoAdapter.fetch_policy,
            },
        ),
        WebProviderRegistration(
            "zenrows",
            ProviderCapabilities(search=True, fetch=True),
            ZenRowsAdapter,
            frozenset({"api_url"}),
            required_config_keys=frozenset({"api_url"}),
            transport_kind=ZenRowsAdapter.transport_kind,
            operation_policies={
                "search": ZenRowsAdapter.search_policy,
                "fetch": ZenRowsAdapter.fetch_policy,
            },
        ),
        WebProviderRegistration(
            "decodo",
            ProviderCapabilities(search=True, fetch=True),
            DecodoAdapter,
            frozenset({"api_url"}),
            required_config_keys=frozenset({"api_url"}),
            operation_policies={
                "search": DecodoAdapter.search_policy,
                "fetch": DecodoAdapter.fetch_policy,
            },
        ),
        WebProviderRegistration(
            "scrapingdog",
            ProviderCapabilities(search=True, fetch=True),
            ScrapingDogAdapter,
            frozenset({"api_url"}),
            required_config_keys=frozenset({"api_url"}),
            operation_policies={
                "search": ScrapingDogAdapter.search_policy,
                "fetch": ScrapingDogAdapter.fetch_policy,
            },
        ),
        WebProviderRegistration(
            "scrapegraphai",
            ProviderCapabilities(search=True, fetch=True),
            ScrapeGraphAIAdapter,
            frozenset({"api_url"}),
            required_config_keys=frozenset({"api_url"}),
            operation_policies={
                "search": ScrapeGraphAIAdapter.search_policy,
                "fetch": ScrapeGraphAIAdapter.fetch_policy,
            },
        ),
        WebProviderRegistration(
            "scraperapi",
            ProviderCapabilities(search=True, fetch=True),
            ScraperAPIAdapter,
            frozenset({"api_url"}),
            required_config_keys=frozenset({"api_url"}),
            operation_policies={
                "search": ScraperAPIAdapter.search_policy,
                "fetch": ScraperAPIAdapter.fetch_policy,
            },
        ),
        WebProviderRegistration(
            "scrapingant",
            ProviderCapabilities(search=False, fetch=True),
            ScrapingAntAdapter,
            frozenset({"api_url"}),
            required_config_keys=frozenset({"api_url"}),
            operation_policies={"fetch": ScrapingAntAdapter.fetch_policy},
        ),
        WebProviderRegistration(
            "serpapi",
            ProviderCapabilities(search=True, fetch=False),
            SerpApiAdapter,
            frozenset({"api_url"}),
            required_config_keys=frozenset({"api_url"}),
            operation_policies={"search": SerpApiAdapter.search_policy},
        ),
        WebProviderRegistration(
            "jina",
            ProviderCapabilities(search=False, fetch=True),
            JinaReaderAdapter,
            frozenset({"api_url"}),
            required_config_keys=frozenset({"api_url"}),
            requires_api_key=False,
            operation_policies={"fetch": JinaReaderAdapter.fetch_policy},
        ),
        WebProviderRegistration(
            "yuanbao",
            ProviderCapabilities(search=True, fetch=False),
            YuanbaoAdapter,
            frozenset({"api_url"}),
            operation_policies={"search": YuanbaoAdapter.search_policy},
        ),
        WebProviderRegistration(
            "zhihu",
            ProviderCapabilities(search=True, fetch=False),
            ZhihuAdapter,
            frozenset({"api_url"}),
            operation_policies={"search": ZhihuAdapter.search_policy},
            bind_search=ZhihuAdapter.bind_search,
        ),
        WebProviderRegistration(
            "doubao",
            ProviderCapabilities(search=True, fetch=True),
            DoubaoAdapter,
            frozenset({"api_url"}),
            operation_policies={
                "search": DoubaoAdapter.search_policy,
                "fetch": DoubaoAdapter.fetch_policy,
            },
        ),
        WebProviderRegistration(
            "youcom",
            ProviderCapabilities(search=True, fetch=True),
            YouComAdapter,
            frozenset({"api_url"}),
            requires_api_key=False,
            supports_optional_api_key=True,
            transport_kind=YouComAdapter.transport_kind,
            operation_policies={
                "search": YouComAdapter.search_policy,
                "fetch": YouComAdapter.fetch_policy,
            },
        ),
        WebProviderRegistration(
            "keenable",
            ProviderCapabilities(search=True, fetch=True),
            KeenableAdapter,
            frozenset({"api_url"}),
            operation_policies={
                "search": KeenableAdapter.search_policy,
                "fetch": KeenableAdapter.fetch_policy,
            },
        ),
        WebProviderRegistration(
            "open_websearch",
            ProviderCapabilities(search=True, fetch=True),
            OpenWebSearchAdapter,
            frozenset({"api_url"}),
            requires_api_key=False,
            operation_policies={
                "search": OpenWebSearchAdapter.search_policy,
                "fetch": OpenWebSearchAdapter.fetch_policy,
            },
        ),
        WebProviderRegistration(
            "baiduqianfan",
            ProviderCapabilities(search=True, fetch=False),
            BaiduQianfanAdapter,
            frozenset({"api_url"}),
            operation_policies={"search": BaiduQianfanAdapter.search_policy},
        ),
        WebProviderRegistration(
            "langsearch",
            ProviderCapabilities(search=True, fetch=False),
            LangSearchAdapter,
            frozenset({"api_url"}),
            required_config_keys=frozenset({"api_url"}),
            operation_policies={"search": LangSearchAdapter.search_policy},
        ),
        WebProviderRegistration(
            "nimble",
            ProviderCapabilities(search=True, fetch=True),
            NimbleAdapter,
            frozenset({"api_url"}),
            required_config_keys=frozenset({"api_url"}),
            operation_policies={
                "search": NimbleAdapter.search_policy,
                "fetch": NimbleAdapter.fetch_policy,
            },
        ),
        WebProviderRegistration(
            "context_dev",
            ProviderCapabilities(search=True, fetch=True),
            ContextDevAdapter,
            frozenset({"api_url"}),
            required_config_keys=frozenset({"api_url"}),
            operation_policies={
                "search": ContextDevAdapter.search_policy,
                "fetch": ContextDevAdapter.fetch_policy,
            },
        ),
        WebProviderRegistration(
            "valyu",
            ProviderCapabilities(search=True, fetch=True),
            ValyuAdapter,
            frozenset({"api_url"}),
            required_config_keys=frozenset({"api_url"}),
            operation_policies={
                "search": ValyuAdapter.search_policy,
                "fetch": ValyuAdapter.fetch_policy,
            },
            bind_search=prefer_terms,
        ),
        WebProviderRegistration(
            "apify",
            ProviderCapabilities(search=True, fetch=True),
            ApifyAdapter,
            frozenset({"search_api_url", "fetch_api_url"}),
            required_config_keys=frozenset({"search_api_url", "fetch_api_url"}),
            validate_config=ApifyAdapter.validate_config,
            operation_policies={
                "search": ApifyAdapter.search_policy,
                "fetch": ApifyAdapter.fetch_policy,
            },
        ),
        WebProviderRegistration(
            "deepseek",
            ProviderCapabilities(search=True, fetch=True),
            DeepSeekAdapter,
            frozenset({"api_url"}),
            required_config_keys=frozenset({"api_url"}),
            operation_policies={
                "search": DeepSeekAdapter.search_policy,
                "fetch": DeepSeekAdapter.fetch_policy,
            },
            transport_kind=DeepSeekAdapter.transport_kind,
            bind_search=DeepSeekAdapter.bind_search,
        ),
        WebProviderRegistration(
            "alphaxiv",
            ProviderCapabilities(search=False, fetch=True),
            AlphaXivFetchAdapter,
            frozenset({"api_url"}),
            required_config_keys=frozenset({"api_url"}),
            operation_policies={"fetch": AlphaXivFetchAdapter.fetch_policy},
            supports_url=AlphaXivFetchAdapter.supports_url,
            validate_config=validate_https_config,
        ),
        WebProviderRegistration(
            "epochal",
            ProviderCapabilities(search=True, fetch=True),
            EpochalAdapter,
            frozenset({"api_url"}),
            required_config_keys=frozenset({"api_url"}),
            validate_config=validate_https_config,
            operation_policies={
                "search": EpochalAdapter.search_policy,
                "fetch": EpochalAdapter.fetch_policy,
            },
        ),
    )
    for registration in registrations:
        registry.register(registration)
    return registry
