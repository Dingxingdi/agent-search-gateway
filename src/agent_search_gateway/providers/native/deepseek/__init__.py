"""DeepSeek native endpoints."""

from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit, URLFetchCandidate
from .fetch import DeepSeekFetch
from .search import DeepSeekSearch

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "deepseek",
    endpoint_map(
        (
            "search",
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    DeepSeekSearch,
                    DeepSeekSearch.search_policy,
                    KeywordSearchHit,
                    bind_search=DeepSeekSearch.bind_search,
                ),
            ),
        ),
        (
            "fetch",
            EndpointDefinition.single(
                "fetch",
                EndpointBinding(DeepSeekFetch, DeepSeekFetch.fetch_policy, URLFetchCandidate),
            ),
        ),
    ),
    transport_kind=DeepSeekSearch.transport_kind,
)
