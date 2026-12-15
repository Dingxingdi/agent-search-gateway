"""Independent fixture, option and wire expectations by registered operation."""

from dataclasses import dataclass
from datetime import date

from agent_search_gateway.providers.contracts import (
    KeywordSearchHit,
    PaperSearchHit,
    URLFetchCandidate,
)

CaseKey = tuple[str, str, str]


@dataclass(frozen=True)
class MigrationCase:
    provider: str
    legacy: str
    replacement: str
    original: str
    conflict: str

    @property
    def hint(self) -> str:
        return (
            f"{self.provider}.{self.legacy} was removed. "
            f"Move it to {self.provider}.extra_body.{self.replacement}."
        )

    def toml(self, variant: str) -> bytes:
        enabled = "enabled" if self.provider.startswith("academic_providers.") else "enable_search"
        lines = [f"[{self.provider}]"]
        if variant == "disabled":
            lines.append(f'{self.legacy} = "private-marker"')
        else:
            lines.extend([f"{enabled} = true", f"{self.legacy} = {self.original}"])
            if variant in ("equal", "conflict"):
                new = self.original if variant == "equal" else self.conflict
                lines.append(f"extra_body.{self.replacement} = {new}")
        return "\n".join(lines).encode()


MIGRATIONS = (
    MigrationCase("academic_providers.arxiv", "max_results", "search.max_results", "8", "25"),
    MigrationCase(
        "academic_providers.arxiv", "sort_by", "search.sortBy", '"submittedDate"', '"relevance"'
    ),
    MigrationCase(
        "academic_providers.arxiv", "sort_order", "search.sortOrder", '"ascending"', '"descending"'
    ),
    MigrationCase("web_providers.firecrawl", "search_limit", "search.limit", "25", "10"),
    MigrationCase(
        "web_providers.firecrawl", "search_highlights", "search.highlights", "false", "true"
    ),
    MigrationCase(
        "web_providers.firecrawl", "scrape_formats", "fetch.formats", '["rawHtml"]', '["markdown"]'
    ),
    MigrationCase(
        "web_providers.firecrawl", "scrape_parsers", "fetch.parsers", '["pdf"]', '["image"]'
    ),
    MigrationCase("web_providers.parallel", "mode", "search.mode", '"turbo"', '"advanced"'),
    MigrationCase(
        "web_providers.parallel",
        "search_fetch_policy",
        "search.advanced_settings.fetch_policy",
        "{ max_age_seconds = 3600 }",
        "{ max_age_seconds = 600 }",
    ),
    MigrationCase(
        "web_providers.parallel",
        "extract_fetch_policy",
        "fetch.advanced_settings.fetch_policy",
        "{ timeout_seconds = 30 }",
        "{ timeout_seconds = 15 }",
    ),
    MigrationCase(
        "web_providers.open_websearch", "engines", "search.engines", '["bing"]', '["duckduckgo"]'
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
    fixture: str
    result: list[KeywordSearchHit] | list[PaperSearchHit] | URLFetchCandidate
    method: str
    path: str
    headers: dict[str, str]
    baseline: dict[str, object]
    configured: Probe
    override: Probe
    synthetic: Probe
    protected: dict[str, object]
    api_url: str = "https://api.example.test"


_SCHOLAR_QUERY = {
    "query": "graph",
    "fields": (
        "title,abstract,citationCount,authors,url,publicationDate,"
        "externalIds,fieldsOfStudy,openAccessPdf"
    ),
}
_CROSSREF_QUERY = {"query": "graph", "mailto": "contact@example.test"}
_OPENALEX_QUERY = {"search": "graph", "mailto": "contact@example.test"}
_PAPER_QUERY = {"query": "graph", "search_type": "proprietary", "included_sources": ["academic"]}


CASES: dict[CaseKey, OperationCase] = {
    ("academic", "semantic_scholar", "search"): OperationCase(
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
        baseline={**_SCHOLAR_QUERY, "limit": "10"},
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
            {**_SCHOLAR_QUERY, "limit": "10", "futureFilter": "图 +%&q=2", "blank": ""},
        ),
        protected={"fields": "title"},
    ),
    ("academic", "arxiv", "search"): OperationCase(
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
        baseline={
            "search_query": "(ti:graph OR abs:graph)",
            "max_results": "10",
            "sortBy": "relevance",
            "sortOrder": "descending",
        },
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
                "max_results": "10",
                "sortBy": "relevance",
                "sortOrder": "descending",
                "futureFilter": "图 +%&q=2",
                "flag": "false",
                "start": "0",
                "empty": "",
                "weight": "1.5",
            },
        ),
        protected={"search_query": "(ti:graph OR abs:graph)"},
    ),
    ("academic", "crossref", "search"): OperationCase(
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
        baseline={**_CROSSREF_QUERY, "rows": "10", "sort": "relevance", "order": "desc"},
        configured=Probe(
            {"rows": 7, "sort": "published"},
            {**_CROSSREF_QUERY, "rows": "7", "sort": "published", "order": "desc"},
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
            {
                **_CROSSREF_QUERY,
                "rows": "10",
                "sort": "relevance",
                "order": "desc",
                "futureFilter": "图 +%&q=2",
            },
        ),
        protected={"mailto": "contact@example.test"},
    ),
    ("academic", "openalex", "search"): OperationCase(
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
        baseline={**_OPENALEX_QUERY, "per_page": "10"},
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
            {**_OPENALEX_QUERY, "per_page": "10", "futureFilter": "图 +%&q=2", "blank": ""},
        ),
        protected={"search": "graph"},
    ),
    ("academic", "core", "search"): OperationCase(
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
        baseline={"q": "graph", "limit": "10", "offset": "0"},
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
            {
                "q": "graph",
                "limit": "10",
                "offset": "0",
                "futureFilter": "图 +%&q=2",
                "flag": "false",
            },
        ),
        protected={"q": "graph"},
    ),
    ("academic", "dblp", "search"): OperationCase(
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
        headers={},
        baseline={"q": "graph", "format": "xml", "h": "10"},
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
            {"q": "graph", "format": "xml", "h": "10", "futureFilter": "图 +%&q=2"},
        ),
        protected={"format": "xml"},
    ),
    ("academic", "valyu", "search"): OperationCase(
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
        baseline={**_PAPER_QUERY, "max_num_results": 10, "response_length": 1000},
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
                "max_num_results": 10,
                "response_length": 1000,
                "futureFilter": {"labels": ["图 +%&q=2", None, False]},
            },
        ),
        protected={"included_sources": ["academic"]},
    ),
    ("web", "tavily", "search"): OperationCase(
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
    ("web", "tavily", "fetch"): OperationCase(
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
    ("web", "firecrawl", "search"): OperationCase(
        target="query",
        fixture="search.json",
        result=[
            KeywordSearchHit("https://example.com/fire", "Firecrawl result", "Firecrawl snippet")
        ],
        method="POST",
        path="/v2/search",
        headers={"Authorization": "Bearer PRIVATE_AUTH"},
        baseline={"query": "query", "sources": ["web"], "limit": 10, "highlights": True},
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
                "limit": 10,
                "highlights": True,
                "futureSearch": {"filters": ["new"]},
            },
        ),
        protected={"sources": ["web"]},
    ),
    ("web", "firecrawl", "fetch"): OperationCase(
        target="https://example.com/fire",
        fixture="scrape.json",
        result=URLFetchCandidate("<article>Fetched raw</article>", "Fetched markdown"),
        method="POST",
        path="/v2/scrape",
        headers={"Authorization": "Bearer PRIVATE_AUTH"},
        baseline={"url": "https://example.com/fire", "formats": ["markdown"], "parsers": []},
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
                "formats": ["markdown"],
                "parsers": [],
                "futureScrape": {"preview": False},
            },
        ),
        protected={"url": "https://example.com/fire"},
    ),
    ("web", "parallel", "search"): OperationCase(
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
    ("web", "parallel", "fetch"): OperationCase(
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
    ("web", "open_websearch", "search"): OperationCase(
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
            {"query": "query", "engines": ["bing", "duckduckgo"], "limit": 50},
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
    ("web", "open_websearch", "fetch"): OperationCase(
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
