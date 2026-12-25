"""AnySearch native endpoints."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit
from .search import AnySearchAdapter

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "anysearch",
    endpoint_map(
        (
            "search",
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    AnySearchAdapter,
                    AnySearchAdapter.search_policy,
                    KeywordSearchHit,
                    bind_search=prefer_question,
                ),
            ),
        ),
    ),
)
