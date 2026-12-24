"""Independent expectations for the native endpoint inventory."""

from dataclasses import dataclass

from agent_search_gateway.contracts.instances import NativeInterface

CaseKey = tuple[str, str, NativeInterface]


@dataclass(frozen=True)
class EndpointCase:
    provider: str
    endpoint: str
    default_interface: NativeInterface
    interfaces: tuple[NativeInterface, ...]


ENDPOINT_CASES = (
    EndpointCase("tavily", "search", "web", ("web",)),
    EndpointCase("tavily", "extract", "fetch", ("fetch",)),
    EndpointCase("zhihu", "zhihu_search", "web", ("web",)),
    EndpointCase("zhihu", "global_search", "web", ("web",)),
    EndpointCase("baiduqianfan", "web_search", "web", ("web",)),
    EndpointCase("baiduqianfan", "agentic_search", "web", ("web",)),
    EndpointCase("alphaxiv", "discover_papers", "academic", ("academic",)),
    EndpointCase("alphaxiv", "lookup_paper", "academic", ("academic",)),
    EndpointCase("alphaxiv", "get_paper_content", "fetch", ("fetch",)),
    EndpointCase("valyu", "search", "web", ("web", "academic")),
    EndpointCase("valyu", "contents", "fetch", ("fetch",)),
    EndpointCase("brightdata", "request", "web", ("web", "fetch")),
    EndpointCase("zenrows", "scrape", "fetch", ("web", "fetch")),
    EndpointCase("linkup", "search", "web", ("web",)),
    EndpointCase("linkup", "fetch", "fetch", ("fetch",)),
    EndpointCase("parallel", "search", "web", ("web",)),
    EndpointCase("parallel", "extract", "fetch", ("fetch",)),
    EndpointCase("tinyfish", "search", "web", ("web",)),
    EndpointCase("tinyfish", "fetch", "fetch", ("fetch",)),
    EndpointCase("youcom", "search", "web", ("web",)),
    EndpointCase("youcom", "contents", "fetch", ("fetch",)),
    EndpointCase("deepseek", "search", "web", ("web",)),
    EndpointCase("deepseek", "fetch", "fetch", ("fetch",)),
    EndpointCase("apify", "web_search", "web", ("web",)),
    EndpointCase("apify", "web_fetch", "fetch", ("fetch",)),
    EndpointCase("arxiv", "query", "academic", ("academic",)),
    EndpointCase("semantic_scholar", "paper_search", "academic", ("academic",)),
    EndpointCase("openalex", "works", "academic", ("academic",)),
    EndpointCase("dblp", "search_publ", "academic", ("academic",)),
    EndpointCase("crossref", "works", "academic", ("academic",)),
    EndpointCase("core", "search_works", "academic", ("academic",)),
    EndpointCase("unpaywall", "doi", "resolve", ("resolve",)),
    EndpointCase("firecrawl", "search", "web", ("web",)),
    EndpointCase("firecrawl", "scrape", "fetch", ("fetch",)),
    EndpointCase("exa", "search", "web", ("web",)),
    EndpointCase("exa", "contents", "fetch", ("fetch",)),
    EndpointCase("anysearch", "search", "web", ("web",)),
    EndpointCase("brave", "web_search", "web", ("web",)),
    EndpointCase("epochal", "search", "web", ("web",)),
    EndpointCase("epochal", "fetch", "fetch", ("fetch",)),
    EndpointCase("decodo", "search", "web", ("web",)),
    EndpointCase("decodo", "scrape", "fetch", ("fetch",)),
    EndpointCase("scrape_do", "google_search", "web", ("web",)),
    EndpointCase("scrape_do", "scrape", "fetch", ("fetch",)),
    EndpointCase("scraperapi", "google_search", "web", ("web",)),
    EndpointCase("scraperapi", "scrape", "fetch", ("fetch",)),
    EndpointCase("scrapingant", "markdown", "fetch", ("fetch",)),
    EndpointCase("scrapingdog", "google", "web", ("web",)),
    EndpointCase("scrapingdog", "scrape", "fetch", ("fetch",)),
    EndpointCase("scrapegraphai", "search", "web", ("web",)),
    EndpointCase("scrapegraphai", "scrape", "fetch", ("fetch",)),
    EndpointCase("serpapi", "search", "web", ("web",)),
    EndpointCase("jina", "reader", "fetch", ("fetch",)),
    EndpointCase("context_dev", "web_search", "web", ("web",)),
    EndpointCase("context_dev", "web_scrape", "fetch", ("fetch",)),
    EndpointCase("doubao", "web_search", "web", ("web",)),
    EndpointCase("doubao", "fetch", "fetch", ("fetch",)),
    EndpointCase("keenable", "search", "web", ("web",)),
    EndpointCase("keenable", "fetch", "fetch", ("fetch",)),
    EndpointCase("langsearch", "web_search", "web", ("web",)),
    EndpointCase("nimble", "search", "web", ("web",)),
    EndpointCase("nimble", "extract", "fetch", ("fetch",)),
    EndpointCase("open_websearch", "search", "web", ("web",)),
    EndpointCase("open_websearch", "fetch_web", "fetch", ("fetch",)),
    EndpointCase("yuanbao", "search_pro", "web", ("web",)),
)

BINDING_KEYS = tuple(
    (case.provider, case.endpoint, interface)
    for case in ENDPOINT_CASES
    for interface in case.interfaces
)
