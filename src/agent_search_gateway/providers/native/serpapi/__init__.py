"""SerpApi native endpoints."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit
from .search import SerpApiAdapter

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "serpapi",
    endpoint_map(
        (
            "search",
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    SerpApiAdapter,
                    SerpApiAdapter.search_policy,
                    KeywordSearchHit,
                    bind_search=prefer_question,
                ),
            ),
        ),
    ),
)
