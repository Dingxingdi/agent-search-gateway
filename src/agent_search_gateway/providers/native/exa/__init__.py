"""Exa native endpoints."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit, URLFetchCandidate
from .contents import ExaContents
from .search import ExaSearch

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "exa",
    endpoint_map(
        (
            "search",
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    ExaSearch,
                    ExaSearch.search_policy,
                    KeywordSearchHit,
                    bind_search=prefer_question,
                ),
            ),
        ),
        (
            "contents",
            EndpointDefinition.single(
                "fetch",
                EndpointBinding(ExaContents, ExaContents.fetch_policy, URLFetchCandidate),
            ),
        ),
    ),
)
