"""Firecrawl native endpoints."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit, URLFetchCandidate
from .scrape import FirecrawlScrape
from .search import FirecrawlSearch

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "firecrawl",
    endpoint_map(
        (
            "search",
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    FirecrawlSearch,
                    FirecrawlSearch.search_policy,
                    KeywordSearchHit,
                    bind_search=prefer_question,
                ),
            ),
        ),
        (
            "scrape",
            EndpointDefinition.single(
                "fetch",
                EndpointBinding(FirecrawlScrape, FirecrawlScrape.fetch_policy, URLFetchCandidate),
            ),
        ),
    ),
)
