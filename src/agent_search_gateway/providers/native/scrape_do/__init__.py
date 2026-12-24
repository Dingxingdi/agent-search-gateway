"""ScrapeDo native endpoints."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit, URLFetchCandidate
from .google_search import ScrapeDoGoogleSearch
from .scrape import ScrapeDoScrape

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "scrape_do",
    endpoint_map(
        (
            "google_search",
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    ScrapeDoGoogleSearch,
                    ScrapeDoGoogleSearch.search_policy,
                    KeywordSearchHit,
                    bind_search=prefer_question,
                ),
            ),
        ),
        (
            "scrape",
            EndpointDefinition.single(
                "fetch",
                EndpointBinding(ScrapeDoScrape, ScrapeDoScrape.fetch_policy, URLFetchCandidate),
            ),
        ),
    ),
)
