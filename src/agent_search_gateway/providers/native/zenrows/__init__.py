"""ZenRows scrape bindings."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit, URLFetchCandidate
from .scrape import ZenRowsFetch, ZenRowsSearch

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "zenrows",
    endpoint_map(
        (
            "scrape",
            EndpointDefinition(
                "fetch",
                {
                    "web": EndpointBinding(
                        ZenRowsSearch,
                        ZenRowsSearch.search_policy,
                        KeywordSearchHit,
                        bind_search=prefer_question,
                    ),
                    "fetch": EndpointBinding(
                        ZenRowsFetch, ZenRowsFetch.fetch_policy, URLFetchCandidate
                    ),
                },
            ),
        ),
    ),
    transport_kind=ZenRowsSearch.transport_kind,
)
