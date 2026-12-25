"""TinyFish Search and Fetch."""

from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit, URLFetchCandidate
from .fetch import TinyFishFetch
from .search import TinyFishSearch, bind_search

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "tinyfish",
    endpoint_map(
        (
            "search",
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    TinyFishSearch,
                    TinyFishSearch.search_policy,
                    KeywordSearchHit,
                    bind_search=bind_search,
                ),
            ),
        ),
        (
            "fetch",
            EndpointDefinition.single(
                "fetch",
                EndpointBinding(TinyFishFetch, TinyFishFetch.fetch_policy, URLFetchCandidate),
            ),
        ),
    ),
    allowed_config_keys=frozenset({"search_api_url", "fetch_api_url"}),
    required_config_keys=frozenset({"search_api_url", "fetch_api_url"}),
)
