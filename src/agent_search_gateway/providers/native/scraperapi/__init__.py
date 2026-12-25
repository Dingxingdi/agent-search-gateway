"""ScraperAPI native endpoints."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit, URLFetchCandidate
from .google_search import ScraperAPIGoogleSearch
from .scrape import ScraperAPIScrape

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "scraperapi",
    endpoint_map(
        (
            "google_search",
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    ScraperAPIGoogleSearch,
                    ScraperAPIGoogleSearch.search_policy,
                    KeywordSearchHit,
                    bind_search=prefer_question,
                ),
            ),
        ),
        (
            "scrape",
            EndpointDefinition.single(
                "fetch",
                EndpointBinding(ScraperAPIScrape, ScraperAPIScrape.fetch_policy, URLFetchCandidate),
            ),
        ),
    ),
)
