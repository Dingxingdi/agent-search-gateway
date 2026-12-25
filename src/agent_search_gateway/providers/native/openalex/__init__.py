"""OpenAlex paper search."""

from ....contracts.inputs import prefer_terms
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import PaperSearchHit
from ..paper_common import validate_paper_config
from .works import OpenAlexProvider

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "openalex",
    endpoint_map(
        (
            "works",
            EndpointDefinition.single(
                "academic",
                EndpointBinding(
                    OpenAlexProvider,
                    OpenAlexProvider.search_policy,
                    PaperSearchHit,
                    bind_search=prefer_terms,
                ),
            ),
        ),
    ),
    contact="optional",
    required_config_keys=frozenset(),
    validate_config=validate_paper_config,
)
