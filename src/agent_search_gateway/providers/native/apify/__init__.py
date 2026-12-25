"""Apify native endpoints."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit, URLFetchCandidate
from .common import validate_supplied_addresses
from .web_fetch import ApifyWebFetch
from .web_search import ApifyWebSearch

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "apify",
    endpoint_map(
        (
            "web_search",
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    ApifyWebSearch,
                    ApifyWebSearch.search_policy,
                    KeywordSearchHit,
                    bind_search=prefer_question,
                ),
            ),
        ),
        (
            "web_fetch",
            EndpointDefinition.single(
                "fetch",
                EndpointBinding(ApifyWebFetch, ApifyWebFetch.fetch_policy, URLFetchCandidate),
            ),
        ),
    ),
    allowed_config_keys=frozenset({"search_api_url", "fetch_api_url"}),
    required_config_keys=frozenset({"search_api_url", "fetch_api_url"}),
    validate_config=validate_supplied_addresses,
)
