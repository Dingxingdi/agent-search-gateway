"""arXiv paper search."""

from ....contracts.inputs import require_terms
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import PaperSearchHit
from .query import ArxivProvider, validate_config

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "arxiv",
    endpoint_map(
        (
            "query",
            EndpointDefinition.single(
                "academic",
                EndpointBinding(
                    ArxivProvider,
                    ArxivProvider.search_policy,
                    PaperSearchHit,
                    bind_search=require_terms,
                ),
            ),
        ),
    ),
    authentication="none",
    allowed_config_keys=frozenset({"api_url", "query_fields"}),
    required_config_keys=frozenset(),
    validate_config=validate_config,
)
