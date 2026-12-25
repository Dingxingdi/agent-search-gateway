"""Linkup Search and Fetch."""

from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit, URLFetchCandidate
from .fetch import LinkupFetch
from .search import LinkupSearch, bind_search

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "linkup",
    endpoint_map(
        (
            "search",
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    LinkupSearch,
                    LinkupSearch.search_policy,
                    KeywordSearchHit,
                    bind_search=bind_search,
                ),
            ),
        ),
        (
            "fetch",
            EndpointDefinition.single(
                "fetch",
                EndpointBinding(LinkupFetch, LinkupFetch.fetch_policy, URLFetchCandidate),
            ),
        ),
    ),
)
