"""Semantic Scholar paper search."""

from ....contracts.inputs import prefer_terms
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import PaperSearchHit
from ..paper_common import validate_paper_config
from .paper_search import SemanticScholarProvider

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "semantic_scholar",
    endpoint_map(
        (
            "paper_search",
            EndpointDefinition.single(
                "academic",
                EndpointBinding(
                    SemanticScholarProvider,
                    SemanticScholarProvider.search_policy,
                    PaperSearchHit,
                    bind_search=prefer_terms,
                ),
            ),
        ),
    ),
    authentication="optional",
    required_config_keys=frozenset(),
    validate_config=validate_paper_config,
)
