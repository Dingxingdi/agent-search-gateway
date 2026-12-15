"""Independent fixture, option and wire expectations by registered operation."""

from dataclasses import dataclass

from agent_search_gateway.providers.contracts import KeywordSearchHit, URLFetchCandidate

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
    result: list[KeywordSearchHit] | URLFetchCandidate
    method: str
    path: str
    headers: dict[str, str]
    baseline: dict[str, object]
    configured: Probe
    override: Probe
    synthetic: Probe
    protected: dict[str, object]


CASES: dict[CaseKey, OperationCase] = {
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
}
