"""YouCom native endpoints."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit, URLFetchCandidate
from .contents import YouComContents
from .search import YouComSearch

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "youcom",
    endpoint_map(
        (
            "search",
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    YouComSearch,
                    YouComSearch.search_policy,
                    KeywordSearchHit,
                    bind_search=prefer_question,
                ),
            ),
        ),
        (
            "contents",
            EndpointDefinition.single(
                "fetch",
                EndpointBinding(YouComContents, YouComContents.fetch_policy, URLFetchCandidate),
            ),
        ),
    ),
    authentication="optional",
    required_config_keys=frozenset(),
    transport_kind=YouComSearch.transport_kind,
)
