"""Decodo native endpoints."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit, URLFetchCandidate
from .scrape import DecodoScrape
from .search import DecodoSearch

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "decodo",
    endpoint_map(
        (
            "search",
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    DecodoSearch,
                    DecodoSearch.search_policy,
                    KeywordSearchHit,
                    bind_search=prefer_question,
                ),
            ),
        ),
        (
            "scrape",
            EndpointDefinition.single(
                "fetch",
                EndpointBinding(DecodoScrape, DecodoScrape.fetch_policy, URLFetchCandidate),
            ),
        ),
    ),
)
