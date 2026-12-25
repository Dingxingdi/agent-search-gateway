"""Tavily Search and Extract."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit, URLFetchCandidate
from .extract import TavilyExtract
from .search import TavilySearch

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "tavily",
    endpoint_map(
        (
            "search",
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    TavilySearch,
                    TavilySearch.search_policy,
                    KeywordSearchHit,
                    bind_search=prefer_question,
                ),
            ),
        ),
        (
            "extract",
            EndpointDefinition.single(
                "fetch",
                EndpointBinding(TavilyExtract, TavilyExtract.fetch_policy, URLFetchCandidate),
            ),
        ),
    ),
)
