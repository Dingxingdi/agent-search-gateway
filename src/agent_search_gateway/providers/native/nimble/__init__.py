"""Nimble native endpoints."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit, URLFetchCandidate
from .extract import NimbleExtract
from .search import NimbleSearch

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "nimble",
    endpoint_map(
        (
            "search",
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    NimbleSearch,
                    NimbleSearch.search_policy,
                    KeywordSearchHit,
                    bind_search=prefer_question,
                ),
            ),
        ),
        (
            "extract",
            EndpointDefinition.single(
                "fetch",
                EndpointBinding(NimbleExtract, NimbleExtract.fetch_policy, URLFetchCandidate),
            ),
        ),
    ),
)
