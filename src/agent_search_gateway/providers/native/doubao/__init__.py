"""Doubao native endpoints."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit, URLFetchCandidate
from .fetch import DoubaoFetch
from .web_search import DoubaoWebSearch

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "doubao",
    endpoint_map(
        (
            "web_search",
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    DoubaoWebSearch,
                    DoubaoWebSearch.search_policy,
                    KeywordSearchHit,
                    bind_search=prefer_question,
                ),
            ),
        ),
        (
            "fetch",
            EndpointDefinition.single(
                "fetch",
                EndpointBinding(DoubaoFetch, DoubaoFetch.fetch_policy, URLFetchCandidate),
            ),
        ),
    ),
    required_config_keys=frozenset(),
)
