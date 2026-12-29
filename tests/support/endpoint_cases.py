"""Independent expectations for the native endpoint inventory."""

from dataclasses import dataclass, replace

from agent_search_gateway.contracts.instances import NativeInterface

CaseKey = tuple[str, str, NativeInterface]


@dataclass(frozen=True)
class EndpointCase:
    provider: str
    endpoint: str
    default_interface: NativeInterface
    interfaces: tuple[NativeInterface, ...]


# The pre-migration inventory is handwritten, independent of registry and templates.
_ORIGINAL_CASES = (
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

_RENAMED = {("zenrows", "scrape"): "fetch", ("context_dev", "web_search"): "search"}

ENDPOINT_CASES = tuple(
    replace(case, endpoint=_RENAMED.get((case.provider, case.endpoint), case.endpoint))
    for case in _ORIGINAL_CASES
)

BINDING_KEYS = tuple(
    (case.provider, case.endpoint, interface)
    for case in ENDPOINT_CASES
    for interface in case.interfaces
)

# Published configuration examples, including the two appendix-only providers.
# The matrix routes these addresses exclusively through httpx.MockTransport.
API_URLS = {
    "tavily": "https://api.tavily.com",
    "zhihu": "https://developer.zhihu.com",
    "baiduqianfan": "https://qianfan.baidubce.com",
    "alphaxiv": "https://api.alphaxiv.org/mcp/v1",
    "valyu": "https://api.valyu.ai",
    "brightdata": "https://ub.api.brightdata.com",
    "zenrows": "https://api.zenrows.com",
    "linkup": "https://api.linkup.so",
    "parallel": "https://api.parallel.ai",
    "tinyfish": "https://api.search.tinyfish.ai",
    "youcom": "https://ydc-index.io",
    "deepseek": "https://api.deepseek.com",
    "apify": "https://web-search.apify.actor",
    "arxiv": "https://export.arxiv.org/api/query",
    "semantic_scholar": "https://api.semanticscholar.org/graph/v1",
    "openalex": "https://api.openalex.org",
    "dblp": "https://api.dblp.org/v1/search/publ/api",
    "crossref": "https://api.crossref.org",
    "core": "https://api.core.ac.uk/v3",
    "unpaywall": "https://api.unpaywall.org/v2",
    "firecrawl": "https://api.firecrawl.dev",
    "exa": "https://api.exa.ai",
    "anysearch": "https://api.anysearch.com",
    "brave": "https://api.search.brave.com",
    "epochal": "https://api.epochal.com",
    "decodo": "https://data.decodo.com",
    "scrape_do": "https://api.scrape.do",
    "scraperapi": "https://api.scraperapi.com",
    "scrapingant": "https://api.scrapingant.com",
    "scrapingdog": "https://api.scrapingdog.com",
    "scrapegraphai": "https://v2-api.scrapegraphai.com",
    "serpapi": "https://serpapi.com",
    "jina": "https://r.jina.ai",
    "context_dev": "https://api.context.dev",
    "doubao": "https://open.feedcoopapi.com/search_api",
    "keenable": "https://api.keenable.ai",
    "langsearch": "https://api.langsearch.com",
    "nimble": "https://api.nimbleway.com",
    "open_websearch": "http://127.0.0.1:3210",
    "yuanbao": "https://api.wsa.cloud.tencent.com",
}

FETCH_API_URLS = {
    "apify": "https://web-fetch.apify.actor",
    "tinyfish": "https://api.fetch.tinyfish.ai",
}
