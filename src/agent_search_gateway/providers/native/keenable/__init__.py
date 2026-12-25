"""Keenable native endpoints."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit, URLFetchCandidate
from .fetch import KeenableFetch
from .search import KeenableSearch

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "keenable",
    endpoint_map(
        (
            "search",
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    KeenableSearch,
                    KeenableSearch.search_policy,
                    KeywordSearchHit,
                    bind_search=prefer_question,
                ),
            ),
        ),
        (
            "fetch",
            EndpointDefinition.single(
                "fetch",
                EndpointBinding(KeenableFetch, KeenableFetch.fetch_policy, URLFetchCandidate),
            ),
        ),
    ),
    required_config_keys=frozenset(),
)
