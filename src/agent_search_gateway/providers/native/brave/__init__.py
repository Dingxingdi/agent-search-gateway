"""Brave native endpoints."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit
from .web_search import BraveWebSearch

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "brave",
    endpoint_map(
        (
            "web_search",
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    BraveWebSearch,
                    BraveWebSearch.search_policy,
                    KeywordSearchHit,
                    bind_search=prefer_question,
                ),
            ),
        ),
    ),
)
