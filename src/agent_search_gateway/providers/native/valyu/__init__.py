"""Valyu Search and Contents."""

from ....contracts.inputs import prefer_terms
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit, PaperSearchHit, URLFetchCandidate
from .contents import ValyuContents
from .search import ValyuProvider, ValyuSearch

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "valyu",
    endpoint_map(
        (
            "search",
            EndpointDefinition(
                "web",
                {
                    "web": EndpointBinding(
                        ValyuSearch,
                        ValyuSearch.search_policy,
                        KeywordSearchHit,
                        bind_search=prefer_terms,
                    ),
                    "academic": EndpointBinding(
                        ValyuProvider,
                        ValyuProvider.search_policy,
                        PaperSearchHit,
                        bind_search=prefer_terms,
                    ),
                },
            ),
        ),
        (
            "contents",
            EndpointDefinition.single(
                "fetch",
                EndpointBinding(ValyuContents, ValyuContents.fetch_policy, URLFetchCandidate),
            ),
        ),
    ),
)
