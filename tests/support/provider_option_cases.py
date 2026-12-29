"""Independent fixture, option and wire expectations by registered operation."""

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from agent_search_gateway.contracts.instances import NativeInterface
from agent_search_gateway.contracts.options import PreparedOptions, prepare_options
from agent_search_gateway.contracts.results import (
    KeywordSearchHit,
    OAResolution,
    PaperSearchHit,
    URLFetchCandidate,
)
from agent_search_gateway.providers.native.linkup.search import LinkupSearch
from tests.support.endpoint_cases import CaseKey


def linkup_search_options() -> PreparedOptions:
    defaults = CASES["linkup", "search", "web"].required_defaults
    return prepare_options(LinkupSearch.search_policy, defaults, {})


@dataclass(frozen=True)
class MigrationCase:
    provider: str
    legacy: str
    replacement: str
    original: str
    conflict: str

    @property
    def hint(self) -> str:
        endpoint, field = self.replacement.split(".", 1)
        return (
            f"{self.provider}.{self.legacy} was removed. "
            f"Move it to {self.provider}.instances[].{field} in "
            f'[[{self.provider}.instances]] with endpoint = "{endpoint}".'
        )

    def toml(self, variant: str) -> bytes:
        endpoint, field = self.replacement.split(".", 1)
        lines = [f"[{self.provider}]"]
        if variant == "disabled":
            lines.append(f'{self.legacy} = "private-marker"')
        else:
            lines.append(f"{self.legacy} = {self.original}")
            interface = {
                "query": "academic",
                "search": "web",
                "scrape": "fetch",
                "extract": "fetch",
            }[endpoint]
            lines.extend(
                [
                    f"[[{self.provider}.instances]]",
                    f'name = "{endpoint}"',
                    f'interface = "{interface}"',
                    f'endpoint = "{endpoint}"',
                    "enabled = true",
                ]
            )
            if variant in ("equal", "conflict"):
                new = self.original if variant == "equal" else self.conflict
                lines.append(f"{field} = {new}")
        return "\n".join(lines).encode()


MIGRATIONS = (
    MigrationCase("providers.arxiv", "max_results", "query.extra_body.max_results", "8", "25"),
    MigrationCase(
        "providers.arxiv", "sort_by", "query.extra_body.sortBy", '"submittedDate"', '"relevance"'
    ),
    MigrationCase(
        "providers.arxiv",
        "sort_order",
        "query.extra_body.sortOrder",
        '"ascending"',
        '"descending"',
    ),
    MigrationCase("providers.firecrawl", "search_limit", "search.extra_body.limit", "25", "10"),
    MigrationCase(
        "providers.firecrawl", "search_highlights", "search.extra_body.highlights", "false", "true"
    ),
    MigrationCase(
        "providers.firecrawl",
        "scrape_formats",
        "scrape.extra_body.formats",
        '["rawHtml"]',
        '["markdown"]',
    ),
    MigrationCase(
        "providers.firecrawl", "scrape_parsers", "scrape.extra_body.parsers", '["pdf"]', '["image"]'
    ),
    MigrationCase("providers.parallel", "mode", "search.extra_body.mode", '"turbo"', '"advanced"'),
    MigrationCase(
        "providers.parallel",
        "search_fetch_policy",
        "search.extra_body.advanced_settings.fetch_policy",
        "{ max_age_seconds = 3600 }",
        "{ max_age_seconds = 600 }",
    ),
    MigrationCase(
        "providers.parallel",
        "extract_fetch_policy",
        "extract.extra_body.advanced_settings.fetch_policy",
        "{ timeout_seconds = 30 }",
        "{ timeout_seconds = 15 }",
    ),
    MigrationCase(
        "providers.open_websearch",
        "engines",
        "search.extra_body.engines",
        '["bing"]',
        '["duckduckgo"]',
    ),
)


# Snapshot the v7.2.0 requests produced by config.example.toml before migrating it.
PARALLEL_EXAMPLE_SEARCH = {
    "search_queries": ["hello world"],
    "mode": "turbo",
    "advanced_settings": {
        "fetch_policy": {
            "max_age_seconds": 3600,
            "timeout_seconds": 15,
            "disable_cache_fallback": False,
        }
    },
}
PARALLEL_EXAMPLE_FETCH: dict[str, object] = {
    "urls": ["https://example.com/parallel"],
    "advanced_settings": {
        "full_content": True,
        "fetch_policy": {
            "max_age_seconds": 600,
            "timeout_seconds": 30,
            "disable_cache_fallback": True,
        },
    },
}


@dataclass(frozen=True)
class Probe:
    fields: dict[str, object]
    expected: dict[str, object]


@dataclass(frozen=True, kw_only=True)
class OperationCase:
    target: str
    fixture: str | bytes
    result: list[KeywordSearchHit] | list[PaperSearchHit] | URLFetchCandidate | OAResolution
    method: str
    path: str
    headers: dict[str, str]
    baseline: dict[str, object]
    configured: Probe
    override: Probe
    synthetic: Probe
    protected: dict[str, object]
    required_defaults: dict[str, object] = field(default_factory=dict)
    api_url: str = "https://api.example.test"
    # Full path on the published base when it differs from the custom gateway fixture.
    default_path: str | None = None

    def response_bytes(self, directory: Path) -> bytes:
        if isinstance(self.fixture, bytes):
            return self.fixture
        return (directory / self.fixture).read_bytes()


_SCHOLAR_QUERY = {
    "query": "graph",
    "fields": (
        "title,abstract,citationCount,authors,url,publicationDate,"
        "externalIds,fieldsOfStudy,openAccessPdf"
    ),
}
_CROSSREF_QUERY = {"query": "graph", "mailto": "contact@example.test"}
_OPENALEX_QUERY = {"search": "graph", "mailto": "contact@example.test"}
_NIMBLE_METADATA = {"query": "graph", "full_content": False, "include_answer": False}
_WEB_QUERY = {"query": "graph", "search_type": "web"}
_VALYU_CONTENTS = {
    "urls": ["https://example.test/page"],
    "summary": False,
    "screenshot": False,
    "async": False,
}
_KEENABLE_URL = "https://example.com/final?tag=雪+%25&tag="
_TINYFISH_FETCH = {
    "urls": ["https://example.com/tiny"],
    "format": "markdown",
    "links": False,
    "image_links": False,
}
_SERPAPI_QUERY = {"engine": "google", "q": "雪 +%&", "api_key": "PRIVATE_AUTH"}
_PAPER_QUERY = {"query": "graph", "search_type": "proprietary", "included_sources": ["academic"]}


_PROXY_QUERY = "雪 +%&"
_PROXY_URL = "https://example.test/page?tag=雪+%25&tag="
_PROXY_TEXT = '{"page": "unchanged"}\n'
_PROXY_PAGE = URLFetchCandidate(_PROXY_TEXT, _PROXY_TEXT)
_PROXY_ORGANIC = (
    b'{"organic_results":[{"link":"https://example.com/a","title":"A","snippet":"Snippet A"}]}'
)
_PROXY_HIT = KeywordSearchHit("https://example.com/a", "A", "Snippet A")


def _proxy_query_case(
    path: str,
    baseline: dict[str, object],
    protected: dict[str, object],
    *,
    target: str = _PROXY_URL,
    fixture: bytes = _PROXY_TEXT.encode(),
    result: list[KeywordSearchHit] | URLFetchCandidate = _PROXY_PAGE,
) -> OperationCase:
    return OperationCase(
        target=target,
        fixture=fixture,
        result=result,
        method="GET",
        api_url="https://api.example.test/custom/",
        path="/custom" + path,
        default_path=path or "/",
        headers={},
        baseline=baseline,
        configured=Probe(
            {"country": "us", "limit": 3}, {**baseline, "country": "us", "limit": "3"}
        ),
        override=Probe({"limit": 5}, {**baseline, "country": "us", "limit": "5"}),
        synthetic=Probe(
            {"future": "雪 +%&", "blank": "", "futureFlag": False},
            {**baseline, "future": "雪 +%&", "blank": "", "futureFlag": "False"},
        ),
        protected=protected,
    )


def _proxy_json_case(
    path: str,
    baseline: dict[str, object],
    protected: dict[str, object],
    *,
    target: str,
    fixture: bytes,
    result: list[KeywordSearchHit] | URLFetchCandidate,
) -> OperationCase:
    return OperationCase(
        target=target,
        fixture=fixture,
        result=result,
        method="POST",
        api_url="https://api.example.test/custom/",
        path="/custom" + path,
        default_path=path or "/",
        headers={"Authorization": "Bearer PRIVATE_AUTH"},
        baseline=baseline,
        configured=Probe({"country": "us", "limit": 3}, {**baseline, "country": "us", "limit": 3}),
        override=Probe({"limit": 5}, {**baseline, "country": "us", "limit": 5}),
        synthetic=Probe(
            {"future": {"keys": ["雪 +%&", False, None]}},
            {**baseline, "future": {"keys": ["雪 +%&", False, None]}},
        ),
        protected=protected,
    )


_YOU_CONTENTS: dict[str, object] = {"urls": ["https://example.com/page"], "formats": ["markdown"]}


_BAIDU_WEB: dict[str, object] = {
    "messages": [{"role": "user", "content": "graph"}],
    "search_source": "baidu_search_v2",
}
_BAIDU_AGENTIC: dict[str, object] = {"query": "graph"}
_ZHIHU_QUERY: dict[str, object] = {"Query": "雪 +%&"}
_BRANCH_HEADERS = {"Authorization": "Bearer PRIVATE_AUTH", "Content-Type": "application/json"}

_DECLARED_KEYS: set[CaseKey] = set()


def _case_key(provider: str, endpoint: str, interface: NativeInterface) -> CaseKey:
    # A dict literal alone would silently discard an earlier fixture with the same key.
    key = (provider, endpoint, interface)
    if key in _DECLARED_KEYS:
        raise AssertionError(f"Duplicate provider option case {key}")
    _DECLARED_KEYS.add(key)
    return key


_ALPHA_ENDPOINT = "https://api.example.test/mcp/v1"
_PAPER_URL = "https://arxiv.org/abs/1706.03762v2"
_DISCOVERY: dict[str, object] = {
    "keywords": ["graph"],
    "question": "Which graphs?",
    "difficulty": 5,
}
_EPOCHAL_AUTH = {"x-api-key": "PRIVATE_AUTH"}
_EPOCHAL_URL = "https://example.org/article"
_FUTURE: dict[str, object] = {"future": {"choices": ["a", False]}}


_CONTACT = {"email": "contact@example.test"}

CASES: dict[CaseKey, OperationCase] = {
    _case_key("unpaywall", "doi", "resolve"): OperationCase(
        target="10.1234/graph",
        fixture=b'{"is_oa":false,"oa_status":"closed"}',
        result=OAResolution(None, None, False, "closed"),
        method="GET",
        path="/10.1234%2Fgraph",
        default_path="/v2/10.1234%2Fgraph",
        headers={},
        baseline={**_CONTACT},
        configured=Probe({"extra": 5}, {**_CONTACT, "extra": "5"}),
        override=Probe({"extra": 3}, {**_CONTACT, "extra": "3"}),
        synthetic=Probe({"future": "雪 +%&"}, {**_CONTACT, "future": "雪 +%&"}),
        protected={"doi": "other"},
    ),
    _case_key("alphaxiv", "discover_papers", "academic"): OperationCase(
        target="graph",
        fixture="discovery.json",
        result=[
            PaperSearchHit(
                "alphaxiv",
                "2402.12345",
                "Example discovery",
                arxiv_id="2402.12345",
                url="https://www.alphaxiv.org/abs/2402.12345",
                published_date=date(2024, 2, 1),
            ),
        ],
        method="POST",
        api_url=_ALPHA_ENDPOINT,
        path="/mcp/v1",
        headers=_BRANCH_HEADERS,
        required_defaults={"difficulty": 5},
        baseline=_DISCOVERY,
        configured=Probe(
            {"difficulty": 8, "prioritize": "recency"},
            {**_DISCOVERY, "difficulty": 8, "prioritize": "recency"},
        ),
        override=Probe({"difficulty": 3}, {**_DISCOVERY, "difficulty": 3, "prioritize": "recency"}),
        synthetic=Probe(_FUTURE, {**_DISCOVERY, **_FUTURE}),
        protected={"keywords": ["other"]},
    ),
    _case_key("alphaxiv", "lookup_paper", "academic"): OperationCase(
        target="graph",
        fixture="lookup.json",
        result=[
            PaperSearchHit(
                "alphaxiv",
                "2401.12345",
                "Example lookup",
                arxiv_id="2401.12345",
                url="https://www.alphaxiv.org/abs/2401.12345",
            ),
        ],
        method="POST",
        api_url=_ALPHA_ENDPOINT,
        path="/mcp/v1",
        headers=_BRANCH_HEADERS,
        baseline={"query": "graph"},
        configured=Probe({"difficulty": 5}, {}),
        override=Probe({"prioritize": "recency"}, {}),
        synthetic=Probe(_FUTURE, {}),
        protected={"query": "other"},
    ),
    _case_key("alphaxiv", "get_paper_content", "fetch"): OperationCase(
        target=_PAPER_URL,
        fixture="content.json",
        result=URLFetchCandidate("Synthetic paper text.", "Synthetic paper text."),
        method="POST",
        api_url=_ALPHA_ENDPOINT,
        path="/mcp/v1",
        headers=_BRANCH_HEADERS,
        baseline={"url": _PAPER_URL, "fullText": True},
        configured=Probe({"format": "pdf"}, {}),
        override=Probe({"report": True}, {}),
        synthetic=Probe(_FUTURE, {}),
        protected={"fullText": True},
    ),
    _case_key("epochal", "search", "web"): OperationCase(
        target="graph",
        fixture="search.json",
        result=[
            KeywordSearchHit("https://example.com/a", "Live result", "Search summary"),
            KeywordSearchHit("https://example.com/b", "Second hit", "短い説明"),
        ],
        method="POST",
        path="/v1/search",
        headers=_EPOCHAL_AUTH,
        baseline={"query": "graph"},
        configured=Probe({"num_results": 8}, {"query": "graph", "num_results": 8}),
        override=Probe(
            {"num_results": 3, "max_snippet_characters": 500},
            {"query": "graph", "num_results": 3, "max_snippet_characters": 500},
        ),
        synthetic=Probe(_FUTURE, {"query": "graph", **_FUTURE}),
        protected={"include_text": False},
    ),
    _case_key("epochal", "fetch", "fetch"): OperationCase(
        target=_EPOCHAL_URL,
        fixture="fetch.json",
        result=URLFetchCandidate(
            "  # 阅读\n\nAn extracted page.\n", "  # 阅读\n\nAn extracted page.\n"
        ),
        method="POST",
        path="/v1/fetch",
        headers=_EPOCHAL_AUTH,
        baseline={"url": _EPOCHAL_URL},
        configured=Probe({"max_characters": 1200}, {"url": _EPOCHAL_URL, "max_characters": 1200}),
        override=Probe({"max_characters": 450}, {"url": _EPOCHAL_URL, "max_characters": 450}),
        synthetic=Probe(_FUTURE, {"url": _EPOCHAL_URL, **_FUTURE}),
        protected={"url": _EPOCHAL_URL},
    ),
    _case_key("baiduqianfan", "web_search", "web"): OperationCase(
        target="graph",
        fixture="web_success.json",
        result=[KeywordSearchHit("https://example.test/web", "Web title", "Web snippet")],
        method="POST",
        path="/v2/ai_search/web_search",
        headers=_BRANCH_HEADERS,
        baseline=_BAIDU_WEB,
        configured=Probe(
            {"edition": "pro", "resource_type_filter": [{"type": "web", "top_k": 4}]},
            {**_BAIDU_WEB, "edition": "pro", "resource_type_filter": [{"type": "web", "top_k": 4}]},
        ),
        override=Probe(
            {"edition": "standard"},
            {
                **_BAIDU_WEB,
                "edition": "standard",
                "resource_type_filter": [{"type": "web", "top_k": 4}],
            },
        ),
        synthetic=Probe(
            {"future": {"web": [1, False, None]}},
            {**_BAIDU_WEB, "future": {"web": [1, False, None]}},
        ),
        protected={"messages": []},
    ),
    _case_key("baiduqianfan", "agentic_search", "web"): OperationCase(
        target="graph",
        fixture="agentic_success.json",
        result=[
            KeywordSearchHit(
                "https://example.test/agentic",
                "Agentic title",
                "Agentic snippet",
                raw_content="Original page text.",
            )
        ],
        method="POST",
        path="/v2/ai_search/agentic_search",
        headers=_BRANCH_HEADERS,
        baseline=_BAIDU_AGENTIC,
        configured=Probe({"count": 4, "offset": 2}, {"query": "graph", "count": 4, "offset": 2}),
        override=Probe({"count": 7}, {"query": "graph", "count": 7, "offset": 2}),
        synthetic=Probe({"future": ["agentic"]}, {**_BAIDU_AGENTIC, "future": ["agentic"]}),
        protected={"query": "graph"},
    ),
    _case_key("zhihu", "zhihu_search", "web"): OperationCase(
        target="雪 +%&",
        fixture="zhihu_search.json",
        result=[
            KeywordSearchHit(
                "https://example.com/zhihu-result?utm_medium=openapi_platform&utm_source=fixture",
                "示例标题",
                "简短示例摘要",
            )
        ],
        method="GET",
        path="/api/v1/content/zhihu_search",
        headers=_BRANCH_HEADERS,
        baseline=_ZHIHU_QUERY,
        configured=Probe({"Count": 5, "Offset": 2}, {**_ZHIHU_QUERY, "Count": "5", "Offset": "2"}),
        override=Probe({"Count": 6}, {**_ZHIHU_QUERY, "Count": "6", "Offset": "2"}),
        synthetic=Probe({"future": "站 +%&"}, {**_ZHIHU_QUERY, "future": "站 +%&"}),
        protected={"Query": "other"},
    ),
    _case_key("zhihu", "global_search", "web"): OperationCase(
        target="雪 +%&",
        fixture="global_search.json",
        result=[
            KeywordSearchHit(
                "https://example.org/global-result?utm_medium=openapi_platform&utm_source=fixture",
                "全网示例标题",
                "包含 <em>关键词</em> 的摘要",
            )
        ],
        method="GET",
        path="/api/v1/content/global_search",
        headers=_BRANCH_HEADERS,
        baseline=_ZHIHU_QUERY,
        configured=Probe({"Count": 3, "Offset": 9}, {**_ZHIHU_QUERY, "Count": "3", "Offset": "9"}),
        override=Probe({"Offset": 1}, {**_ZHIHU_QUERY, "Count": "3", "Offset": "1"}),
        synthetic=Probe({"future": "网 +%&"}, {**_ZHIHU_QUERY, "future": "网 +%&"}),
        protected={"Query": "other"},
    ),
    _case_key("youcom", "search", "web"): OperationCase(
        target="graph",
        fixture="search_success.json",
        result=[
            KeywordSearchHit("https://EXAMPLE.com/one#section", "First page", "first\n\nsecond"),
            KeywordSearchHit("https://example.com/two", "Second page", "third"),
        ],
        method="POST",
        path="/v1/search",
        headers={"X-API-Key": "PRIVATE_AUTH"},
        baseline={"query": "graph"},
        configured=Probe(
            {"count": 4, "country": "US"}, {"query": "graph", "count": 4, "country": "US"}
        ),
        override=Probe({"count": 7}, {"query": "graph", "count": 7, "country": "US"}),
        synthetic=Probe(
            {"future": {"values": [False, None]}},
            {"query": "graph", "future": {"values": [False, None]}},
        ),
        protected={"queries": ["graph"]},
    ),
    _case_key("youcom", "contents", "fetch"): OperationCase(
        target="https://example.com/page",
        fixture="fetch_success.json",
        result=URLFetchCandidate("  # Page\n\nSelected body.\n", "  # Page\n\nSelected body.\n"),
        method="POST",
        path="/v1/contents",
        headers={"X-API-Key": "PRIVATE_AUTH"},
        baseline=_YOU_CONTENTS,
        configured=Probe(
            {"trim": True, "language": "en"}, {**_YOU_CONTENTS, "trim": True, "language": "en"}
        ),
        override=Probe({"trim": False}, {**_YOU_CONTENTS, "trim": False, "language": "en"}),
        synthetic=Probe(
            {"future": {"values": [False, None]}},
            {**_YOU_CONTENTS, "future": {"values": [False, None]}},
        ),
        protected={"url": "https://example.com/page"},
    ),
    _case_key("brightdata", "request", "web"): _proxy_json_case(
        "/request",
        {
            "zone": "search-zone",
            "url": "https://www.google.com/search?q=%E9%9B%AA+%2B%25%26&brd_json=1",
            "format": "raw",
        },
        {"zone": "other"},
        target=_PROXY_QUERY,
        fixture=(
            b'{"organic":[{"link":"https://example.com/a","title":"A","description":"Snippet A"}]}'
        ),
        result=[_PROXY_HIT],
    ),
    _case_key("brightdata", "request", "fetch"): _proxy_json_case(
        "/request",
        {"zone": "fetch-zone", "url": _PROXY_URL, "format": "raw", "data_format": "markdown"},
        {"data_format": "other"},
        target=_PROXY_URL,
        fixture=_PROXY_TEXT.encode(),
        result=_PROXY_PAGE,
    ),
    _case_key("decodo", "search", "web"): _proxy_json_case(
        "/v1/search",
        {"query": _PROXY_QUERY},
        {"query": "other"},
        target=_PROXY_QUERY,
        fixture=(
            b'{"status":"done","search_results":['
            b'{"link":"https://example.com/b","title":"B","description":"Snippet B"},'
            b'{"link":"https://example.com/a","title":"A","description":"Snippet A"}]}'
        ),
        result=[KeywordSearchHit("https://example.com/b", "B", "Snippet B"), _PROXY_HIT],
    ),
    _case_key("decodo", "scrape", "fetch"): _proxy_json_case(
        "/v1/scrape",
        {"url": _PROXY_URL, "markdown": True},
        {"markdown": False},
        target=_PROXY_URL,
        fixture=(
            b'{"results":[{"task_id":"task","status_code":200,"content":"# Extracted body\\n"}]}'
        ),
        result=URLFetchCandidate("# Extracted body\n", "# Extracted body\n"),
    ),
    _case_key("scrape_do", "google_search", "web"): _proxy_query_case(
        "/plugin/google/search",
        {"token": "PRIVATE_AUTH", "q": _PROXY_QUERY},
        {"q": "other"},
        target=_PROXY_QUERY,
        fixture=_PROXY_ORGANIC,
        result=[_PROXY_HIT],
    ),
    _case_key("scrape_do", "scrape", "fetch"): _proxy_query_case(
        "",
        {"token": "PRIVATE_AUTH", "url": _PROXY_URL, "output": "markdown"},
        {"output": "other"},
    ),
    _case_key("zenrows", "fetch", "web"): _proxy_query_case(
        "/v1/",
        {
            "apikey": "PRIVATE_AUTH",
            "url": "https://www.google.com/search?q=%E9%9B%AA+%2B%25%26",
            "extract": "auto",
        },
        {"extract": "other"},
        target=_PROXY_QUERY,
        fixture=(
            b'{"parsed":{"organic_results":[{"url":"https://example.com/asyncio",'
            b'"title":"Asyncio","snippet":"First result"}]}}'
        ),
        result=[KeywordSearchHit("https://example.com/asyncio", "Asyncio", "First result")],
    ),
    _case_key("zenrows", "fetch", "fetch"): _proxy_query_case(
        "/v1/",
        {"apikey": "PRIVATE_AUTH", "url": _PROXY_URL, "response_type": "markdown"},
        {"response_type": "other"},
    ),
    _case_key("scrapingdog", "google", "web"): _proxy_query_case(
        "/google",
        {"api_key": "PRIVATE_AUTH", "query": _PROXY_QUERY},
        {"query": "other"},
        target=_PROXY_QUERY,
        fixture=_PROXY_ORGANIC,
        result=[_PROXY_HIT],
    ),
    _case_key("scrapingdog", "scrape", "fetch"): _proxy_query_case(
        "/scrape", {"api_key": "PRIVATE_AUTH", "url": _PROXY_URL}, {"url": "other"}
    ),
    _case_key("scraperapi", "google_search", "web"): _proxy_query_case(
        "/structured/google/search",
        {"api_key": "PRIVATE_AUTH", "query": _PROXY_QUERY},
        {"query": "other"},
        target=_PROXY_QUERY,
        fixture=_PROXY_ORGANIC,
        result=[_PROXY_HIT],
    ),
    _case_key("scraperapi", "scrape", "fetch"): _proxy_query_case(
        "", {"api_key": "PRIVATE_AUTH", "url": _PROXY_URL}, {"url": "other"}
    ),
    _case_key("scrapingant", "markdown", "fetch"): _proxy_query_case(
        "/v2/markdown",
        {"url": _PROXY_URL, "x-api-key": "PRIVATE_AUTH"},
        {"url": "other"},
        fixture=b'{"url":"https://example.test/page","markdown":"# page\\nbody"}',
        result=URLFetchCandidate("# page\nbody", "# page\nbody"),
    ),
    _case_key("keenable", "fetch", "fetch"): OperationCase(
        target=_KEENABLE_URL,
        fixture="fetch_success.json",
        result=URLFetchCandidate(
            "  # Synthetic page\n\nA neutral body.\n", "  # Synthetic page\n\nA neutral body.\n"
        ),
        method="GET",
        path="/v1/fetch",
        headers={"X-API-Key": "PRIVATE_AUTH"},
        baseline={"url": _KEENABLE_URL},
        configured=Probe(
            {"language": "en", "limit": 3},
            {"url": _KEENABLE_URL, "language": "en", "limit": "3"},
        ),
        override=Probe({"limit": 5}, {"url": _KEENABLE_URL, "language": "en", "limit": "5"}),
        synthetic=Probe(
            {"futureFetch": "雪 +%&", "blank": "", "futureFlag": True},
            {"url": _KEENABLE_URL, "futureFetch": "雪 +%&", "blank": "", "futureFlag": "True"},
        ),
        protected={"url": "https://other.test/"},
    ),
    _case_key("keenable", "search", "web"): OperationCase(
        target="graph",
        fixture="search_success.json",
        result=[
            KeywordSearchHit("https://EXAMPLE.com/one#section", "First page", "first"),
            KeywordSearchHit("https://example.com/two", "Second page", "second"),
        ],
        method="POST",
        path="/v1/search",
        headers={"X-API-Key": "PRIVATE_AUTH"},
        baseline={"query": "graph"},
        configured=Probe(
            {"max_results": 3, "filters": {"language": "en"}},
            {"query": "graph", "max_results": 3, "filters": {"language": "en"}},
        ),
        override=Probe(
            {"max_results": 5},
            {"query": "graph", "max_results": 5, "filters": {"language": "en"}},
        ),
        synthetic=Probe(
            {"futureSearch": {"kinds": ["news", "docs"]}},
            {"query": "graph", "futureSearch": {"kinds": ["news", "docs"]}},
        ),
        protected={"query": "other"},
    ),
    _case_key("tinyfish", "fetch", "fetch"): OperationCase(
        target="https://example.com/tiny",
        fixture="fetch.json",
        result=URLFetchCandidate("TinyFish fetched markdown", "TinyFish fetched markdown"),
        method="POST",
        path="/custom-fetch",
        default_path="/",
        headers={"X-API-Key": "PRIVATE_AUTH"},
        baseline=_TINYFISH_FETCH,
        configured=Probe(
            {"settings": {"language": "en", "render": True}},
            {**_TINYFISH_FETCH, "settings": {"language": "en", "render": True}},
        ),
        override=Probe(
            {"settings": {"render": False}},
            {**_TINYFISH_FETCH, "settings": {"language": "en", "render": False}},
        ),
        synthetic=Probe(
            {"futureFetch": {"flags": [False, None]}},
            {**_TINYFISH_FETCH, "futureFetch": {"flags": [False, None]}},
        ),
        protected={"format": "html"},
    ),
    _case_key("tinyfish", "search", "web"): OperationCase(
        target="雪 +%&",
        fixture="search.json",
        result=[
            KeywordSearchHit("https://example.com/tiny", "TinyFish result", "TinyFish snippet")
        ],
        method="GET",
        path="/custom-search",
        default_path="/",
        headers={"X-API-Key": "PRIVATE_AUTH"},
        baseline={"query": "雪 +%&"},
        configured=Probe(
            {"page": 2, "country": "us"},
            {"query": "雪 +%&", "page": "2", "country": "us"},
        ),
        override=Probe({"page": 0}, {"query": "雪 +%&", "page": "0", "country": "us"}),
        synthetic=Probe(
            {"futureSearch": "雪 +%&", "blank": "", "futureFlag": False},
            {"query": "雪 +%&", "futureSearch": "雪 +%&", "blank": "", "futureFlag": "False"},
        ),
        protected={"query": "other"},
    ),
    _case_key("serpapi", "search", "web"): OperationCase(
        target="雪 +%&",
        fixture=(
            b'{"organic_results":[{"link":"https://example.com/a","title":"A",'
            b'"snippet":"Snippet A"}]}'
        ),
        result=[KeywordSearchHit("https://example.com/a", "A", "Snippet A")],
        method="GET",
        path="/search",
        headers={},
        baseline={**_SERPAPI_QUERY},
        configured=Probe({"num": 3, "gl": "us"}, {**_SERPAPI_QUERY, "num": "3", "gl": "us"}),
        override=Probe({"num": 5}, {**_SERPAPI_QUERY, "num": "5", "gl": "us"}),
        synthetic=Probe(
            {"futureSearch": "雪 +%&", "blank": ""},
            {**_SERPAPI_QUERY, "futureSearch": "雪 +%&", "blank": ""},
        ),
        protected={"api_key": "other"},
    ),
    _case_key("brave", "web_search", "web"): OperationCase(
        target="graph",
        fixture="search.json",
        result=[KeywordSearchHit("https://example.com/brave", "Brave result", "Brave snippet")],
        method="GET",
        path="/res/v1/web/search",
        headers={"X-Subscription-Token": "PRIVATE_AUTH"},
        baseline={"q": "graph"},
        configured=Probe(
            {"count": 3, "country": "us"},
            {"q": "graph", "count": "3", "country": "us"},
        ),
        override=Probe({"count": 5}, {"q": "graph", "count": "5", "country": "us"}),
        synthetic=Probe(
            {"futureSearch": "雪 +%&", "blank": ""},
            {"q": "graph", "futureSearch": "雪 +%&", "blank": ""},
        ),
        protected={"q": "graph"},
    ),
    _case_key("deepseek", "search", "web"): OperationCase(
        target="graph",
        fixture=(
            b'{"results":[{"url":"https://example.org/article",'
            b'"summary":"Summary","snippet":"Fallback"}]}'
        ),
        result=[KeywordSearchHit("https://example.org/article", snippet="Summary")],
        method="POST",
        path="/v1/tools/search",
        headers={"Authorization": "Bearer PRIVATE_AUTH"},
        baseline={"query": "graph"},
        configured=Probe(
            {"count": 3, "filters": {"language": "en", "recent": True}},
            {"query": "graph", "count": 3, "filters": {"language": "en", "recent": True}},
        ),
        override=Probe(
            {"filters": {"recent": False}},
            {"query": "graph", "count": 3, "filters": {"language": "en", "recent": False}},
        ),
        synthetic=Probe(
            {"future": {"labels": ["private-search-value"]}},
            {"query": "graph", "future": {"labels": ["private-search-value"]}},
        ),
        protected={"query": "graph"},
    ),
    _case_key("deepseek", "fetch", "fetch"): OperationCase(
        target="https://example.org/article",
        fixture=b'{"content":"# Native Markdown"}',
        result=URLFetchCandidate("# Native Markdown", "# Native Markdown"),
        method="POST",
        path="/v1/tools/fetch",
        headers={"Authorization": "Bearer PRIVATE_AUTH"},
        baseline={"url": "https://example.org/article"},
        configured=Probe(
            {"language": "fr", "maxAge": 60},
            {"url": "https://example.org/article", "language": "fr", "maxAge": 60},
        ),
        override=Probe(
            {"maxAge": 0},
            {"url": "https://example.org/article", "language": "fr", "maxAge": 0},
        ),
        synthetic=Probe(
            {"future": {"labels": ["private-fetch-value"]}},
            {"url": "https://example.org/article", "future": {"labels": ["private-fetch-value"]}},
        ),
        protected={"url": "https://example.org/article"},
    ),
    _case_key("apify", "web_search", "web"): OperationCase(
        target="graph",
        fixture="search.json",
        result=[
            KeywordSearchHit("https://first.test/", "First", "First snippet"),
            KeywordSearchHit("https://second.test/", "Second", "Second snippet"),
        ],
        method="POST",
        path="/custom-search",
        default_path="/",
        headers={"Authorization": "Bearer PRIVATE_AUTH"},
        baseline={"query": "graph"},
        configured=Probe(
            {"countryCode": "us", "languageCode": "en"},
            {"query": "graph", "countryCode": "us", "languageCode": "en"},
        ),
        override=Probe(
            {"languageCode": "fr"},
            {"query": "graph", "countryCode": "us", "languageCode": "fr"},
        ),
        synthetic=Probe(
            {"future": {"kinds": ["news", None]}},
            {"query": "graph", "future": {"kinds": ["news", None]}},
        ),
        protected={"query": "graph"},
    ),
    _case_key("apify", "web_fetch", "fetch"): OperationCase(
        target="https://origin.test/page",
        fixture="fetch.json",
        result=URLFetchCandidate("  # Article\n\n正文。\n", "  # Article\n\n正文。\n"),
        method="POST",
        path="/custom-fetch",
        default_path="/",
        headers={"Authorization": "Bearer PRIVATE_AUTH"},
        baseline={"url": "https://origin.test/page", "formats": ["markdown"]},
        configured=Probe(
            {"render": True, "language": "de"},
            {
                "url": "https://origin.test/page",
                "formats": ["markdown"],
                "render": True,
                "language": "de",
            },
        ),
        override=Probe(
            {"render": False},
            {
                "url": "https://origin.test/page",
                "formats": ["markdown"],
                "render": False,
                "language": "de",
            },
        ),
        synthetic=Probe(
            {"future": {"offsets": [1, 2]}},
            {
                "url": "https://origin.test/page",
                "formats": ["markdown"],
                "future": {"offsets": [1, 2]},
            },
        ),
        protected={"formats": ["markdown"]},
    ),
    _case_key("scrapegraphai", "search", "web"): OperationCase(
        target="graph",
        fixture=(
            b'{"id":"search-id","results":[{"url":"https://example.com/a",'
            b'"title":"A","content":"# Full page\\nbody"}]}'
        ),
        result=[
            KeywordSearchHit(
                "https://example.com/a", "A", "", "# Full page\nbody", "# Full page\nbody"
            )
        ],
        method="POST",
        path="/api/search",
        headers={"SGAI-APIKEY": "PRIVATE_AUTH"},
        baseline={"query": "graph"},
        configured=Probe(
            {"limit": 7, "language": "en"},
            {"query": "graph", "limit": 7, "language": "en"},
        ),
        override=Probe(
            {"limit": 3},
            {"query": "graph", "limit": 3, "language": "en"},
        ),
        synthetic=Probe(
            {"future": {"labels": [1, False]}},
            {"query": "graph", "future": {"labels": [1, False]}},
        ),
        protected={"query": "graph"},
    ),
    _case_key("scrapegraphai", "scrape", "fetch"): OperationCase(
        target="https://example.com/path",
        fixture=b'{"id":"scrape-id","results":{"markdown":{"data":["# page\\nbody"]}}}',
        result=URLFetchCandidate("# page\nbody", "# page\nbody"),
        method="POST",
        path="/api/scrape",
        headers={"SGAI-APIKEY": "PRIVATE_AUTH"},
        baseline={"url": "https://example.com/path", "formats": [{"type": "markdown"}]},
        configured=Probe(
            {"render": True, "wait": 250},
            {
                "url": "https://example.com/path",
                "formats": [{"type": "markdown"}],
                "render": True,
                "wait": 250,
            },
        ),
        override=Probe(
            {"wait": 0},
            {
                "url": "https://example.com/path",
                "formats": [{"type": "markdown"}],
                "render": True,
                "wait": 0,
            },
        ),
        synthetic=Probe(
            {"future": {"labels": ["a"]}},
            {
                "url": "https://example.com/path",
                "formats": [{"type": "markdown"}],
                "future": {"labels": ["a"]},
            },
        ),
        protected={"formats": [{"type": "markdown"}]},
    ),
    _case_key("jina", "reader", "fetch"): OperationCase(
        target="https://example.com/path",
        fixture=b'{"page": "unchanged"}\n',
        result=URLFetchCandidate('{"page": "unchanged"}\n', '{"page": "unchanged"}\n'),
        method="POST",
        api_url="https://api.example.test/reader/",
        path="/reader",
        default_path="/",
        headers={"X-No-Cache": "true"},
        baseline={"url": "https://example.com/path"},
        configured=Probe(
            {"locale": "fr", "targetSelector": "main"},
            {"url": "https://example.com/path", "locale": "fr", "targetSelector": "main"},
        ),
        override=Probe(
            {"targetSelector": "article"},
            {"url": "https://example.com/path", "locale": "fr", "targetSelector": "article"},
        ),
        synthetic=Probe(
            {"future": {"labels": ["abc"]}},
            {"url": "https://example.com/path", "future": {"labels": ["abc"]}},
        ),
        protected={"url": "https://example.com/path"},
    ),
    _case_key("exa", "search", "web"): OperationCase(
        target="graph",
        fixture="search.json",
        result=[
            KeywordSearchHit(
                "https://example.com/exa",
                "Exa result",
                "First highlight",
                "Full Exa text",
                "Full Exa text",
            )
        ],
        method="POST",
        path="/search",
        headers={"x-api-key": "PRIVATE_AUTH"},
        baseline={"query": "graph", "contents": {"highlights": True}},
        configured=Probe(
            {"numResults": 4, "contents": {"summary": True}},
            {"query": "graph", "numResults": 4, "contents": {"highlights": True, "summary": True}},
        ),
        override=Probe(
            {"contents": {"summary": False}},
            {"query": "graph", "numResults": 4, "contents": {"highlights": True, "summary": False}},
        ),
        synthetic=Probe(
            {"contents": {"future": ["a", False]}},
            {"query": "graph", "contents": {"highlights": True, "future": ["a", False]}},
        ),
        protected={"contents": {"highlights": True}},
    ),
    _case_key("exa", "contents", "fetch"): OperationCase(
        target="https://example.com/exa",
        fixture="contents.json",
        result=URLFetchCandidate("Fetched Exa text", "Fetched Exa text"),
        method="POST",
        path="/contents",
        headers={"x-api-key": "PRIVATE_AUTH"},
        baseline={"urls": ["https://example.com/exa"], "text": True},
        configured=Probe(
            {"summary": True, "maxAgeHours": 4},
            {"urls": ["https://example.com/exa"], "text": True, "summary": True, "maxAgeHours": 4},
        ),
        override=Probe(
            {"maxAgeHours": 0},
            {"urls": ["https://example.com/exa"], "text": True, "summary": True, "maxAgeHours": 0},
        ),
        synthetic=Probe(
            {"future": {"labels": ["a"]}},
            {"urls": ["https://example.com/exa"], "text": True, "future": {"labels": ["a"]}},
        ),
        protected={"text": False},
    ),
    _case_key("linkup", "search", "web"): OperationCase(
        target="graph",
        fixture="search.json",
        result=[
            KeywordSearchHit("https://example.com/linkup", "Linkup result", "Linkup search snippet")
        ],
        method="POST",
        path="/v1/search",
        headers={"Authorization": "Bearer PRIVATE_AUTH"},
        baseline={"q": "graph", "depth": "standard", "outputType": "searchResults"},
        required_defaults={"depth": "standard"},
        configured=Probe(
            {"depth": "deep", "includeImages": False},
            {"q": "graph", "depth": "deep", "outputType": "searchResults", "includeImages": False},
        ),
        override=Probe(
            {"includeImages": True},
            {"q": "graph", "depth": "deep", "outputType": "searchResults", "includeImages": True},
        ),
        synthetic=Probe(
            {"future": [1, None]},
            {"q": "graph", "depth": "standard", "outputType": "searchResults", "future": [1, None]},
        ),
        protected={"outputType": "searchResults"},
    ),
    _case_key("linkup", "fetch", "fetch"): OperationCase(
        target="https://example.com/linkup",
        fixture="fetch.json",
        result=URLFetchCandidate("<article>Linkup raw</article>", "Linkup markdown"),
        method="POST",
        path="/v1/fetch",
        headers={"Authorization": "Bearer PRIVATE_AUTH"},
        baseline={
            "url": "https://example.com/linkup",
            "includeRawContent": True,
        },
        configured=Probe(
            {"extractImages": True, "renderJs": True},
            {
                "url": "https://example.com/linkup",
                "includeRawContent": True,
                "extractImages": True,
                "renderJs": True,
            },
        ),
        override=Probe(
            {"extractImages": False},
            {
                "url": "https://example.com/linkup",
                "includeRawContent": True,
                "extractImages": False,
                "renderJs": True,
            },
        ),
        synthetic=Probe(
            {"future": [False]},
            {
                "url": "https://example.com/linkup",
                "includeRawContent": True,
                "future": [False],
            },
        ),
        protected={"includeRawContent": False},
    ),
    _case_key("anysearch", "search", "web"): OperationCase(
        target="graph",
        fixture="search.json",
        result=[
            KeywordSearchHit("https://example.com/any", "AnySearch result", "AnySearch snippet")
        ],
        method="POST",
        path="/v1/search",
        headers={"Authorization": "Bearer PRIVATE_AUTH"},
        baseline={"query": "graph", "format": "json"},
        configured=Probe(
            {"max_results": 8, "language": "en"},
            {"query": "graph", "format": "json", "max_results": 8, "language": "en"},
        ),
        override=Probe(
            {"max_results": 3},
            {"query": "graph", "format": "json", "max_results": 3, "language": "en"},
        ),
        synthetic=Probe(
            {"future": {"labels": ["a", "b"]}},
            {
                "query": "graph",
                "format": "json",
                "future": {"labels": ["a", "b"]},
            },
        ),
        protected={"format": "json"},
    ),
    _case_key("yuanbao", "search_pro", "web"): OperationCase(
        target="示例查询",
        fixture="search.json",
        result=[
            KeywordSearchHit("https://example.com/article", "示例标题", "动态摘要"),
            KeywordSearchHit("https://example.org/article", "另一篇示例", "备用摘要"),
        ],
        method="POST",
        path="/SearchPro",
        headers={"Authorization": "Bearer PRIVATE_AUTH"},
        baseline={"Query": "示例查询"},
        configured=Probe(
            {"Count": 8, "Offset": 4},
            {"Query": "示例查询", "Count": 8, "Offset": 4},
        ),
        override=Probe(
            {"Offset": 0},
            {"Query": "示例查询", "Count": 8, "Offset": 0},
        ),
        synthetic=Probe(
            {"Future": {"Labels": ["a", "b"]}},
            {"Query": "示例查询", "Future": {"Labels": ["a", "b"]}},
        ),
        protected={"Query": "示例查询"},
    ),
    _case_key("doubao", "web_search", "web"): OperationCase(
        target="graph",
        fixture="search_success.json",
        result=[
            KeywordSearchHit("https://EXAMPLE.com/one#section", "First page", "First summary"),
            KeywordSearchHit("https://example.com/two", "Second page", "Second snippet"),
        ],
        method="POST",
        path="/web_search",
        default_path="/search_api/web_search",
        headers={"Authorization": "Bearer PRIVATE_AUTH"},
        baseline={"Query": "graph", "SearchType": "web"},
        configured=Probe(
            {"Count": 8, "Offset": 4},
            {"Query": "graph", "SearchType": "web", "Count": 8, "Offset": 4},
        ),
        override=Probe(
            {"Count": 2},
            {"Query": "graph", "SearchType": "web", "Count": 2, "Offset": 4},
        ),
        synthetic=Probe(
            {"Future": {"Labels": ["a", "b"]}},
            {"Query": "graph", "SearchType": "web", "Future": {"Labels": ["a", "b"]}},
        ),
        protected={"SearchType": "web"},
    ),
    _case_key("doubao", "fetch", "fetch"): OperationCase(
        target="https://example.com/article?q=synthetic",
        fixture="fetch_success.json",
        result=URLFetchCandidate(
            "  First synthetic paragraph.\n\nSecond synthetic paragraph.\n",
            "  First synthetic paragraph.\n\nSecond synthetic paragraph.\n",
        ),
        method="POST",
        path="/fetch",
        default_path="/search_api/fetch",
        headers={"Authorization": "Bearer PRIVATE_AUTH"},
        baseline={"Url": "https://example.com/article?q=synthetic"},
        configured=Probe(
            {"MaxLength": 400, "Language": "en"},
            {"Url": "https://example.com/article?q=synthetic", "MaxLength": 400, "Language": "en"},
        ),
        override=Probe(
            {"MaxLength": 250},
            {"Url": "https://example.com/article?q=synthetic", "MaxLength": 250, "Language": "en"},
        ),
        synthetic=Probe(
            {"Future": {"Trim": False}},
            {"Url": "https://example.com/article?q=synthetic", "Future": {"Trim": False}},
        ),
        protected={"Url": "https://example.com/article?q=synthetic"},
    ),
    _case_key("langsearch", "web_search", "web"): OperationCase(
        target="graph",
        fixture="search.json",
        result=[
            KeywordSearchHit("https://first.example.test/", "First title", "First snippet"),
            KeywordSearchHit("https://second.example.test/", "Second title", "Second snippet"),
        ],
        method="POST",
        path="/v1/web-search",
        headers={"Authorization": "Bearer PRIVATE_AUTH"},
        baseline={"query": "graph"},
        configured=Probe(
            {"count": 6, "freshness": "oneMonth"},
            {"query": "graph", "count": 6, "freshness": "oneMonth"},
        ),
        override=Probe(
            {"count": 2},
            {"query": "graph", "count": 2, "freshness": "oneMonth"},
        ),
        synthetic=Probe(
            {"future": {"labels": ["news"]}},
            {"query": "graph", "future": {"labels": ["news"]}},
        ),
        protected={"query": "other"},
    ),
    _case_key("nimble", "search", "web"): OperationCase(
        target="graph",
        fixture="search.json",
        result=[
            KeywordSearchHit("https://first.example.test/", "First title", "First description"),
            KeywordSearchHit("https://second.example.test/", "Second title", "Second description"),
        ],
        method="POST",
        path="/v2/search",
        headers={"Authorization": "Bearer PRIVATE_AUTH"},
        baseline=_NIMBLE_METADATA,
        configured=Probe(
            {"max_results": 6, "search_depth": "deep"},
            {**_NIMBLE_METADATA, "max_results": 6, "search_depth": "deep"},
        ),
        override=Probe(
            {"max_results": 3},
            {**_NIMBLE_METADATA, "max_results": 3, "search_depth": "deep"},
        ),
        synthetic=Probe(
            {"future": {"labels": ["a"]}},
            {**_NIMBLE_METADATA, "future": {"labels": ["a"]}},
        ),
        protected={"full_content": True},
    ),
    _case_key("nimble", "extract", "fetch"): OperationCase(
        target="https://example.test/guide",
        fixture="extract.json",
        result=URLFetchCandidate("# Guide\n\n  Example code.\n", "# Guide\n\n  Example code.\n"),
        method="POST",
        path="/v2/extract",
        headers={"Authorization": "Bearer PRIVATE_AUTH"},
        baseline={"url": "https://example.test/guide", "formats": ["markdown"]},
        configured=Probe(
            {"locale": "en", "render": True},
            {
                "url": "https://example.test/guide",
                "formats": ["markdown"],
                "locale": "en",
                "render": True,
            },
        ),
        override=Probe(
            {"render": False},
            {
                "url": "https://example.test/guide",
                "formats": ["markdown"],
                "locale": "en",
                "render": False,
            },
        ),
        synthetic=Probe(
            {"future": [0, False]},
            {"url": "https://example.test/guide", "formats": ["markdown"], "future": [0, False]},
        ),
        protected={"formats": ["markdown"]},
    ),
    _case_key("context_dev", "search", "web"): OperationCase(
        target="graph",
        fixture="search.json",
        result=[
            KeywordSearchHit("https://example.test/first", "First", "First description"),
            KeywordSearchHit("https://example.test/second", "Second", "Second description"),
        ],
        method="POST",
        path="/v1/search",
        headers={"Authorization": "Bearer PRIVATE_AUTH"},
        baseline={"query": "graph"},
        configured=Probe(
            {"limit": 4, "index": "web"},
            {"query": "graph", "limit": 4, "index": "web"},
        ),
        override=Probe(
            {"limit": 2},
            {"query": "graph", "limit": 2, "index": "web"},
        ),
        synthetic=Probe(
            {"future": [True, "b"]},
            {"query": "graph", "future": [True, "b"]},
        ),
        protected={"query": "graph"},
    ),
    _case_key("context_dev", "web_scrape", "fetch"): OperationCase(
        target="https://example.test/guide",
        fixture="scrape.json",
        result=URLFetchCandidate(
            "# Guide\n\n  Context example.\n", "# Guide\n\n  Context example.\n"
        ),
        method="POST",
        path="/v1/web/scrape",
        headers={"Authorization": "Bearer PRIVATE_AUTH"},
        baseline={
            "url": "https://example.test/guide",
            "formats": {"markdown": True},
        },
        configured=Probe(
            {"sharedParams": {"mainContentOnly": False, "language": "en"}},
            {
                "url": "https://example.test/guide",
                "formats": {"markdown": True},
                "sharedParams": {"mainContentOnly": False, "language": "en"},
            },
        ),
        override=Probe(
            {"sharedParams": {"language": "fr"}},
            {
                "url": "https://example.test/guide",
                "formats": {"markdown": True},
                "sharedParams": {"mainContentOnly": False, "language": "fr"},
            },
        ),
        synthetic=Probe(
            {"formats": {"future": {"labels": ["a"]}}},
            {
                "url": "https://example.test/guide",
                "formats": {"markdown": True, "future": {"labels": ["a"]}},
            },
        ),
        protected={"formats": {"markdown": True}},
    ),
    _case_key("valyu", "search", "web"): OperationCase(
        target="graph",
        fixture="web_search.json",
        result=[
            KeywordSearchHit("https://first.example.test/", "First", "First summary"),
            KeywordSearchHit("https://second.example.test/", "Second", "Second summary"),
        ],
        method="POST",
        path="/v1/search",
        headers={"X-API-Key": "PRIVATE_AUTH"},
        baseline={**_WEB_QUERY},
        configured=Probe(
            {"max_num_results": 6, "response_length": 800},
            {**_WEB_QUERY, "max_num_results": 6, "response_length": 800},
        ),
        override=Probe(
            {"response_length": 300},
            {**_WEB_QUERY, "max_num_results": 6, "response_length": 300},
        ),
        synthetic=Probe(
            {"futureSearch": {"labels": ["news", None]}},
            {
                **_WEB_QUERY,
                "futureSearch": {"labels": ["news", None]},
            },
        ),
        protected={"search_type": "web"},
    ),
    _case_key("valyu", "contents", "fetch"): OperationCase(
        target="https://example.test/page",
        fixture="contents.json",
        result=URLFetchCandidate(
            " \n# Verified page\n\nOriginal text.\n ", " \n# Verified page\n\nOriginal text.\n "
        ),
        method="POST",
        path="/v1/contents",
        headers={"X-API-Key": "PRIVATE_AUTH"},
        baseline={**_VALYU_CONTENTS},
        configured=Probe(
            {"extract_effort": "high", "response_length": "medium"},
            {**_VALYU_CONTENTS, "extract_effort": "high", "response_length": "medium"},
        ),
        override=Probe(
            {"response_length": "long"},
            {**_VALYU_CONTENTS, "extract_effort": "high", "response_length": "long"},
        ),
        synthetic=Probe(
            {"futureFetch": [True, 2]},
            {
                **_VALYU_CONTENTS,
                "futureFetch": [True, 2],
            },
        ),
        protected={"async": False},
    ),
    _case_key("semantic_scholar", "paper_search", "academic"): OperationCase(
        target="graph",
        fixture="search.json",
        result=[
            PaperSearchHit(
                source="semantic_scholar",
                source_id="649DEF34F8BE52C8B66281AF98AE884C09AEF38B",
                title="Attention Is All You Need",
                authors=("Ashish Vaswani", "Noam Shazeer"),
                abstract="Transformer abstract.",
                doi="10.5555/3295222.3295349",
                arxiv_id="1706.03762v5",
                published_date=date(2017, 6, 12),
                url=(
                    "https://www.semanticscholar.org/paper/649DEF34F8BE52C8B66281AF98AE884C09AEF38B"
                ),
                pdf_url="https://example.test/attention.pdf",
                topics=("Computer Science", "Mathematics"),
                citation_count=12345,
                is_open_access=True,
            ),
            PaperSearchHit(
                source="semantic_scholar",
                source_id="ABCDEF123456",
                title="Minimal Paper",
                url="https://www.semanticscholar.org/paper/ABCDEF123456",
                citation_count=0,
            ),
        ],
        method="GET",
        api_url="https://api.example.test/graph/v1",
        path="/graph/v1/paper/search",
        headers={"x-api-key": "PRIVATE_AUTH"},
        baseline={**_SCHOLAR_QUERY},
        configured=Probe(
            {"limit": 20, "offset": 1},
            {**_SCHOLAR_QUERY, "limit": "20", "offset": "1"},
        ),
        override=Probe(
            {"limit": 5, "year": "2020-2024"},
            {**_SCHOLAR_QUERY, "limit": "5", "offset": "1", "year": "2020-2024"},
        ),
        synthetic=Probe(
            {"futureFilter": "图 +%&q=2", "blank": ""},
            {**_SCHOLAR_QUERY, "futureFilter": "图 +%&q=2", "blank": ""},
        ),
        protected={"fields": "title"},
    ),
    _case_key("arxiv", "query", "academic"): OperationCase(
        target="graph",
        fixture="search.xml",
        result=[
            PaperSearchHit(
                source="arxiv",
                source_id="2401.12345",
                arxiv_id="2401.12345",
                title="Example arXiv Paper",
                authors=("Alice Example", "Bob Example"),
                abstract="Example abstract.",
                doi="10.1000/arxiv.example",
                published_date=date(2024, 1, 2),
                updated_date=date(2024, 2, 3),
                topics=("cs.AI", "cs.LG"),
                url="https://arxiv.org/abs/2401.12345v2",
                pdf_url="https://arxiv.org/pdf/2401.12345v2.pdf",
            )
        ],
        method="GET",
        api_url="https://api.example.test/api/query",
        path="/api/query",
        headers={},
        baseline={"search_query": "(ti:graph OR abs:graph)"},
        configured=Probe(
            {"max_results": 8, "sortBy": "submittedDate", "sortOrder": "ascending"},
            {
                "search_query": "(ti:graph OR abs:graph)",
                "max_results": "8",
                "sortBy": "submittedDate",
                "sortOrder": "ascending",
            },
        ),
        override=Probe(
            {"max_results": 1, "sortBy": "lastUpdatedDate"},
            {
                "search_query": "(ti:graph OR abs:graph)",
                "max_results": "1",
                "sortBy": "lastUpdatedDate",
                "sortOrder": "ascending",
            },
        ),
        synthetic=Probe(
            {"futureFilter": "图 +%&q=2", "flag": False, "start": 0, "empty": "", "weight": 1.5},
            {
                "search_query": "(ti:graph OR abs:graph)",
                "futureFilter": "图 +%&q=2",
                "flag": "false",
                "start": "0",
                "empty": "",
                "weight": "1.5",
            },
        ),
        protected={"search_query": "(ti:graph OR abs:graph)"},
    ),
    _case_key("crossref", "works", "academic"): OperationCase(
        target="graph",
        fixture="search.json",
        result=[
            PaperSearchHit(
                source="crossref",
                source_id="10.1000/crossref.example",
                title="Crossref Example",
                authors=("Alice Example", "Consortium"),
                abstract="A structured abstract.",
                doi="10.1000/crossref.example",
                published_date=date(2023, 11, 9),
                url="https://publisher.example/crossref",
                pdf_url="https://publisher.example/crossref.pdf",
                venue="Example Journal",
                citation_count=42,
            ),
            PaperSearchHit(
                source="crossref",
                source_id="10.1000/no.date",
                title="No Date Paper",
                doi="10.1000/no.date",
                url="https://doi.org/10.1000/no.date",
            ),
        ],
        method="GET",
        path="/works",
        headers={},
        baseline={**_CROSSREF_QUERY},
        configured=Probe(
            {"rows": 7, "sort": "published"},
            {**_CROSSREF_QUERY, "rows": "7", "sort": "published"},
        ),
        override=Probe(
            {"order": "asc", "filter": "from-pub-date:2020-01-01"},
            {
                **_CROSSREF_QUERY,
                "rows": "7",
                "sort": "published",
                "order": "asc",
                "filter": "from-pub-date:2020-01-01",
            },
        ),
        synthetic=Probe(
            {"futureFilter": "图 +%&q=2"},
            {**_CROSSREF_QUERY, "futureFilter": "图 +%&q=2"},
        ),
        protected={"mailto": "contact@example.test"},
    ),
    _case_key("openalex", "works", "academic"): OperationCase(
        target="graph",
        fixture="search.json",
        result=[
            PaperSearchHit(
                source="openalex",
                source_id="W2741809807",
                title="OpenAlex Example",
                authors=("Alice Example", "Bob Example"),
                abstract="Hello world again",
                doi="https://doi.org/10.1000/OPENALEX.EXAMPLE",
                published_date=date(2024, 3, 4),
                url="https://publisher.example/paper",
                pdf_url="https://publisher.example/paper.pdf",
                topics=("Machine Learning", "Artificial Intelligence"),
                citation_count=77,
                is_open_access=True,
                oa_status="gold",
                license="cc-by",
            ),
            PaperSearchHit(
                source="openalex",
                source_id="W999",
                title="Fallback Landing",
                url="https://openalex.org/W999",
                is_open_access=False,
                oa_status="closed",
            ),
        ],
        method="GET",
        path="/works",
        headers={"Authorization": "Bearer PRIVATE_AUTH"},
        baseline={**_OPENALEX_QUERY},
        configured=Probe(
            {"per_page": 9, "filter": "is_oa:true"},
            {**_OPENALEX_QUERY, "per_page": "9", "filter": "is_oa:true"},
        ),
        override=Probe(
            {"per_page": 4},
            {**_OPENALEX_QUERY, "per_page": "4", "filter": "is_oa:true"},
        ),
        synthetic=Probe(
            {"futureFilter": "图 +%&q=2", "blank": ""},
            {**_OPENALEX_QUERY, "futureFilter": "图 +%&q=2", "blank": ""},
        ),
        protected={"search": "graph"},
    ),
    _case_key("core", "search_works", "academic"): OperationCase(
        target="graph",
        fixture="search.json",
        result=[
            PaperSearchHit(
                source="core",
                source_id="123456",
                title="CORE Example",
                authors=("Alice Example", "Bob Example"),
                abstract="Repository abstract.",
                doi="10.1000/CORE.EXAMPLE",
                published_date=date(2022, 5, 6),
                url="https://core.ac.uk/works/123456",
                pdf_url="https://core.ac.uk/download/pdf/123456.pdf",
                venue="Example Repository",
                topics=("Machine Learning", "Open Access"),
                citation_count=8,
            ),
            PaperSearchHit(
                source="core",
                source_id="core-2",
                title="Full Text Fallback",
                authors=("String Author",),
                url="https://core.ac.uk/works/core-2",
                pdf_url="https://repository.example/fallback.pdf",
                citation_count=0,
            ),
        ],
        method="GET",
        api_url="https://api.example.test/v3",
        path="/v3/search/works/",
        headers={"Authorization": "Bearer PRIVATE_AUTH"},
        baseline={"q": "graph"},
        configured=Probe(
            {"limit": 8, "offset": 12},
            {"q": "graph", "limit": "8", "offset": "12"},
        ),
        override=Probe(
            {"offset": 0},
            {"q": "graph", "limit": "8", "offset": "0"},
        ),
        synthetic=Probe(
            {"futureFilter": "图 +%&q=2", "flag": False},
            {"q": "graph", "futureFilter": "图 +%&q=2", "flag": "false"},
        ),
        protected={"q": "graph"},
    ),
    _case_key("dblp", "search_publ", "academic"): OperationCase(
        target="graph",
        fixture="search.xml",
        result=[
            PaperSearchHit(
                source="dblp",
                source_id="conf/example/Author24",
                title="A Structured DBLP Paper",
                authors=("Alice Example", "Bob Example"),
                doi="10.1000/dblp.example",
                published_date=date(2024, 1, 1),
                url="https://dblp.org/rec/conf/example/Author24",
                venue="ExampleConf",
            ),
        ],
        method="GET",
        api_url="https://api.example.test/search/publ/api",
        path="/search/publ/api",
        default_path="/v1/search/publ/api",
        headers={},
        baseline={"q": "graph", "format": "xml"},
        configured=Probe(
            {"h": 11, "f": 3},
            {"q": "graph", "format": "xml", "h": "11", "f": "3"},
        ),
        override=Probe(
            {"h": 2},
            {"q": "graph", "format": "xml", "h": "2", "f": "3"},
        ),
        synthetic=Probe(
            {"futureFilter": "图 +%&q=2"},
            {"q": "graph", "format": "xml", "futureFilter": "图 +%&q=2"},
        ),
        protected={"format": "xml"},
    ),
    _case_key("valyu", "search", "academic"): OperationCase(
        target="graph",
        fixture="paper_search.json",
        result=[
            PaperSearchHit(
                source="valyu",
                source_id="https://doi.org/10.1000/valyu.example",
                title="An illustrative paper",
                doi="10.1000/valyu.example",
                url="https://doi.org/10.1000/valyu.example",
            ),
        ],
        method="POST",
        path="/v1/search",
        headers={"X-API-Key": "PRIVATE_AUTH"},
        baseline={**_PAPER_QUERY},
        configured=Probe(
            {"max_num_results": 7, "response_length": 500},
            {**_PAPER_QUERY, "max_num_results": 7, "response_length": 500},
        ),
        override=Probe(
            {"max_num_results": 2},
            {**_PAPER_QUERY, "max_num_results": 2, "response_length": 500},
        ),
        synthetic=Probe(
            {"futureFilter": {"labels": ["图 +%&q=2", None, False]}},
            {
                **_PAPER_QUERY,
                "futureFilter": {"labels": ["图 +%&q=2", None, False]},
            },
        ),
        protected={"included_sources": ["academic"]},
    ),
    _case_key("tavily", "search", "web"): OperationCase(
        target="graph",
        fixture="search.json",
        result=[
            KeywordSearchHit(
                "https://example.com/a", "Example result", "Search summary", "Full raw body"
            )
        ],
        method="POST",
        path="/search",
        headers={"Authorization": "Bearer PRIVATE_AUTH"},
        baseline={"query": "graph"},
        configured=Probe(
            {"max_results": 3, "include_answer": True},
            {"query": "graph", "max_results": 3, "include_answer": True},
        ),
        override=Probe(
            {"include_answer": False},
            {"query": "graph", "max_results": 3, "include_answer": False},
        ),
        synthetic=Probe(
            {"futureFeature": {"labels": ["a", "b"], "count": 0}},
            {"query": "graph", "futureFeature": {"labels": ["a", "b"], "count": 0}},
        ),
        protected={"queries": ["redirected"]},
    ),
    _case_key("tavily", "extract", "fetch"): OperationCase(
        target="https://example.com/a",
        fixture="extract.json",
        result=URLFetchCandidate("Extracted raw body"),
        method="POST",
        path="/extract",
        headers={"Authorization": "Bearer PRIVATE_AUTH"},
        baseline={"urls": ["https://example.com/a"]},
        configured=Probe(
            {"extract_depth": "basic", "include_images": False},
            {"urls": ["https://example.com/a"], "extract_depth": "basic", "include_images": False},
        ),
        override=Probe(
            {"extract_depth": "advanced"},
            {
                "urls": ["https://example.com/a"],
                "extract_depth": "advanced",
                "include_images": False,
            },
        ),
        synthetic=Probe(
            {"futureExtract": {"values": [False, None]}},
            {"urls": ["https://example.com/a"], "futureExtract": {"values": [False, None]}},
        ),
        protected={"url": "https://other.test/"},
    ),
    _case_key("firecrawl", "search", "web"): OperationCase(
        target="query",
        fixture="search.json",
        result=[
            KeywordSearchHit("https://example.com/fire", "Firecrawl result", "Firecrawl snippet")
        ],
        method="POST",
        path="/v2/search",
        headers={"Authorization": "Bearer PRIVATE_AUTH"},
        baseline={"query": "query", "sources": ["web"]},
        configured=Probe(
            {"limit": 25, "highlights": False},
            {"query": "query", "sources": ["web"], "limit": 25, "highlights": False},
        ),
        override=Probe(
            {"limit": 1},
            {"query": "query", "sources": ["web"], "limit": 1, "highlights": False},
        ),
        synthetic=Probe(
            {"futureSearch": {"filters": ["new"]}},
            {
                "query": "query",
                "sources": ["web"],
                "futureSearch": {"filters": ["new"]},
            },
        ),
        protected={"sources": ["web"]},
    ),
    _case_key("firecrawl", "scrape", "fetch"): OperationCase(
        target="https://example.com/fire",
        fixture="scrape.json",
        result=URLFetchCandidate("<article>Fetched raw</article>", "Fetched markdown"),
        method="POST",
        path="/v2/scrape",
        headers={"Authorization": "Bearer PRIVATE_AUTH"},
        baseline={"url": "https://example.com/fire"},
        configured=Probe(
            {"formats": ["rawHtml", "markdown"], "parsers": ["image", "pdf"]},
            {
                "url": "https://example.com/fire",
                "formats": ["rawHtml", "markdown"],
                "parsers": ["image", "pdf"],
            },
        ),
        override=Probe(
            {"parsers": []},
            {
                "url": "https://example.com/fire",
                "formats": ["rawHtml", "markdown"],
                "parsers": [],
            },
        ),
        synthetic=Probe(
            {"futureScrape": {"preview": False}},
            {
                "url": "https://example.com/fire",
                "futureScrape": {"preview": False},
            },
        ),
        protected={"url": "https://example.com/fire"},
    ),
    _case_key("parallel", "search", "web"): OperationCase(
        target="retrieval",
        fixture="search.json",
        result=[
            KeywordSearchHit(
                "https://example.com/parallel",
                "Parallel result",
                "First relevant excerpt.\n\nSecond relevant excerpt.",
            )
        ],
        method="POST",
        path="/v1/search",
        headers={"x-api-key": "PRIVATE_AUTH"},
        baseline={"search_queries": ["retrieval"]},
        configured=Probe(
            {
                "mode": "turbo",
                "advanced_settings": {
                    "fetch_policy": {
                        "max_age_seconds": 3600,
                        "timeout_seconds": 15,
                        "disable_cache_fallback": True,
                    }
                },
            },
            {
                "search_queries": ["retrieval"],
                "mode": "turbo",
                "advanced_settings": {
                    "fetch_policy": {
                        "max_age_seconds": 3600,
                        "timeout_seconds": 15,
                        "disable_cache_fallback": True,
                    }
                },
            },
        ),
        override=Probe(
            {
                "objective": "Find benchmark reports",
                "advanced_settings": {
                    "fetch_policy": {"timeout_seconds": 8, "disable_cache_fallback": False}
                },
            },
            {
                "search_queries": ["retrieval"],
                "mode": "turbo",
                "objective": "Find benchmark reports",
                "advanced_settings": {
                    "fetch_policy": {
                        "max_age_seconds": 3600,
                        "timeout_seconds": 8,
                        "disable_cache_fallback": False,
                    }
                },
            },
        ),
        synthetic=Probe(
            {"futureSearch": {"labels": ["a", "b"]}},
            {"search_queries": ["retrieval"], "futureSearch": {"labels": ["a", "b"]}},
        ),
        protected={"search_queries": ["retrieval"]},
    ),
    _case_key("parallel", "extract", "fetch"): OperationCase(
        target="https://example.com/parallel",
        fixture="extract.json",
        result=URLFetchCandidate(
            raw_content="# Parallel page\n\nFull page content.",
            content="# Parallel page\n\nFull page content.",
        ),
        method="POST",
        path="/v1/extract",
        headers={"x-api-key": "PRIVATE_AUTH"},
        baseline={
            "urls": ["https://example.com/parallel"],
            "advanced_settings": {"full_content": True},
        },
        configured=Probe(
            {
                "advanced_settings": {
                    "fetch_policy": {
                        "max_age_seconds": 600,
                        "timeout_seconds": 30,
                        "disable_cache_fallback": True,
                    }
                }
            },
            PARALLEL_EXAMPLE_FETCH,
        ),
        override=Probe(
            {"advanced_settings": {"fetch_policy": {"timeout_seconds": 7.5}}},
            {
                "urls": ["https://example.com/parallel"],
                "advanced_settings": {
                    "full_content": True,
                    "fetch_policy": {
                        "max_age_seconds": 600,
                        "timeout_seconds": 7.5,
                        "disable_cache_fallback": True,
                    },
                },
            },
        ),
        synthetic=Probe(
            {"advanced_settings": {"futureExtract": [False, 0, None]}},
            {
                "urls": ["https://example.com/parallel"],
                "advanced_settings": {"full_content": True, "futureExtract": [False, 0, None]},
            },
        ),
        protected={"advanced_settings": {"full_content": True}},
    ),
    _case_key("open_websearch", "search", "web"): OperationCase(
        target="query",
        fixture="search_success.json",
        result=[
            KeywordSearchHit("https://EXAMPLE.com/one#section", "First page", "first"),
            KeywordSearchHit("https://example.com/two", "Second page", "second"),
        ],
        method="POST",
        path="/search",
        headers={},
        baseline={"query": "query"},
        configured=Probe(
            {"engines": ["bing", "duckduckgo"]},
            {"query": "query", "engines": ["bing", "duckduckgo"]},
        ),
        override=Probe(
            {"limit": 7},
            {"query": "query", "engines": ["bing", "duckduckgo"], "limit": 7},
        ),
        synthetic=Probe(
            {"futureSearch": {"include": ["a", "b"]}},
            {"query": "query", "futureSearch": {"include": ["a", "b"]}},
        ),
        protected={"query": "query"},
    ),
    _case_key("open_websearch", "fetch_web", "fetch"): OperationCase(
        target="https://example.com/page",
        fixture="fetch_success.json",
        result=URLFetchCandidate(
            "  # Synthetic page\n\nNeutral content.\n", "  # Synthetic page\n\nNeutral content.\n"
        ),
        method="POST",
        path="/fetch-web",
        headers={},
        baseline={"url": "https://example.com/page"},
        configured=Probe(
            {"timeout": 10, "render": True},
            {"url": "https://example.com/page", "timeout": 10, "render": True},
        ),
        override=Probe(
            {"render": False},
            {"url": "https://example.com/page", "timeout": 10, "render": False},
        ),
        synthetic=Probe(
            {"futureFetch": {"flags": [0, False]}},
            {"url": "https://example.com/page", "futureFetch": {"flags": [0, False]}},
        ),
        protected={"urls": ["https://example.com/other"]},
    ),
}


def operation_keys(provider: str, interface: str) -> tuple[CaseKey, ...]:
    """All wire samples behind a pre-instance configuration section."""
    return tuple(key for key in CASES if key[0] == provider and key[2] == interface)
