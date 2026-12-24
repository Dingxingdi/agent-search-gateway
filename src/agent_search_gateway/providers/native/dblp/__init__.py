"""dblp paper search."""

from ....contracts.inputs import prefer_terms
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import PaperSearchHit
from ..paper_common import validate_paper_config
from .search_publ import DblpProvider

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "dblp",
    endpoint_map(
        (
            "search_publ",
            EndpointDefinition.single(
                "academic",
                EndpointBinding(
                    DblpProvider,
                    DblpProvider.search_policy,
                    PaperSearchHit,
                    bind_search=prefer_terms,
                ),
            ),
        ),
    ),
    authentication="none",
    required_config_keys=frozenset(),
    validate_config=validate_paper_config,
)
