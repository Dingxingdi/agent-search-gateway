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


CASES: dict[CaseKey, OperationCase] = {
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
