"""BrightData request bindings."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit, URLFetchCandidate
from .request import BrightDataFetch, BrightDataSearch

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "brightdata",
    endpoint_map(
        (
            "request",
            EndpointDefinition(
                "web",
                {
                    "web": EndpointBinding(
                        BrightDataSearch,
                        BrightDataSearch.search_policy,
                        KeywordSearchHit,
                        bind_search=prefer_question,
                    ),
                    "fetch": EndpointBinding(
                        BrightDataFetch, BrightDataFetch.fetch_policy, URLFetchCandidate
                    ),
                },
            ),
        ),
    ),
    allowed_config_keys=frozenset({"api_url", "search_zone", "fetch_zone"}),
    required_config_keys=frozenset({"api_url", "search_zone", "fetch_zone"}),
    credential_override_keys=frozenset({"search_zone", "fetch_zone"}),
)
