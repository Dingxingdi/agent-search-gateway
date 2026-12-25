"""Epochal native endpoints."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit, URLFetchCandidate
from ...http import validate_https_config
from .fetch import EpochalFetch
from .search import EpochalSearch

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "epochal",
    endpoint_map(
        (
            "search",
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    EpochalSearch,
                    EpochalSearch.search_policy,
                    KeywordSearchHit,
                    bind_search=prefer_question,
                ),
            ),
        ),
        (
            "fetch",
            EndpointDefinition.single(
                "fetch",
                EndpointBinding(EpochalFetch, EpochalFetch.fetch_policy, URLFetchCandidate),
            ),
        ),
    ),
    validate_config=validate_https_config,
)
