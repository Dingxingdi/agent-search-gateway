"""Independent fixture, option and wire expectations by registered operation."""

from dataclasses import dataclass

from agent_search_gateway.providers.contracts import KeywordSearchHit, URLFetchCandidate

CaseKey = tuple[str, str, str]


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
}
