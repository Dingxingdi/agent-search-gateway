"""ScrapingDog native endpoints."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit, URLFetchCandidate
from .google import ScrapingDogGoogle
from .scrape import ScrapingDogScrape

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "scrapingdog",
    endpoint_map(
        (
            "google",
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    ScrapingDogGoogle,
                    ScrapingDogGoogle.search_policy,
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
                    ScrapingDogScrape, ScrapingDogScrape.fetch_policy, URLFetchCandidate
                ),
            ),
        ),
    ),
)
