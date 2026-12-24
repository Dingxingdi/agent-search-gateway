"""LangSearch native endpoints."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit
from .web_search import LangSearchAdapter

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "langsearch",
    endpoint_map(
        (
            "web_search",
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    LangSearchAdapter,
                    LangSearchAdapter.search_policy,
                    KeywordSearchHit,
                    bind_search=prefer_question,
                ),
            ),
        ),
    ),
)
