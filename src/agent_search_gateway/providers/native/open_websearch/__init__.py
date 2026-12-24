"""OpenWebSearch native endpoints."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit, URLFetchCandidate
from .fetch_web import OpenWebFetch
from .search import OpenWebSearch

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "open_websearch",
    endpoint_map(
        (
            "search",
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    OpenWebSearch,
                    OpenWebSearch.search_policy,
                    KeywordSearchHit,
                    bind_search=prefer_question,
                ),
            ),
        ),
        (
            "fetch_web",
            EndpointDefinition.single(
                "fetch",
                EndpointBinding(OpenWebFetch, OpenWebFetch.fetch_policy, URLFetchCandidate),
            ),
        ),
    ),
    authentication="none",
    required_config_keys=frozenset(),
)
