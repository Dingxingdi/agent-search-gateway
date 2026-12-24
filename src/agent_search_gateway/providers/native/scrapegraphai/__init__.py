"""ScrapeGraphAI native endpoints."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit, URLFetchCandidate
from .scrape import ScrapeGraphAIScrape
from .search import ScrapeGraphAISearch

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "scrapegraphai",
    endpoint_map(
        (
            "search",
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    ScrapeGraphAISearch,
                    ScrapeGraphAISearch.search_policy,
                    KeywordSearchHit,
                    bind_search=prefer_question,
                ),
            ),
        ),
        (
            "scrape",
            EndpointDefinition.single(
                "fetch",
                EndpointBinding(
                    ScrapeGraphAIScrape, ScrapeGraphAIScrape.fetch_policy, URLFetchCandidate
                ),
            ),
        ),
    ),
)
