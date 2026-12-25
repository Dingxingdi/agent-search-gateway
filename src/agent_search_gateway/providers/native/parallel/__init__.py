"""Parallel Search and Extract."""

from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit, URLFetchCandidate
from .extract import ParallelExtract
from .search import ParallelSearch, bind_search

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "parallel",
    endpoint_map(
        (
            "search",
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    ParallelSearch,
                    ParallelSearch.search_policy,
                    KeywordSearchHit,
                    bind_search=bind_search,
                ),
            ),
        ),
        (
            "extract",
            EndpointDefinition.single(
                "fetch",
                EndpointBinding(ParallelExtract, ParallelExtract.fetch_policy, URLFetchCandidate),
            ),
        ),
    ),
)
