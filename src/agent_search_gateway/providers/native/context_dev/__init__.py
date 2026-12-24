"""ContextDev native endpoints."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit, URLFetchCandidate
from .web_scrape import ContextDevWebScrape
from .web_search import ContextDevWebSearch

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "context_dev",
    endpoint_map(
        (
            "web_search",
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    ContextDevWebSearch,
                    ContextDevWebSearch.search_policy,
                    KeywordSearchHit,
                    bind_search=prefer_question,
                ),
            ),
        ),
        (
            "web_scrape",
            EndpointDefinition.single(
                "fetch",
                EndpointBinding(
                    ContextDevWebScrape, ContextDevWebScrape.fetch_policy, URLFetchCandidate
                ),
            ),
        ),
    ),
)
