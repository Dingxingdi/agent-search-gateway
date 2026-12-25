"""Crossref paper search."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import PaperSearchHit
from ..paper_common import validate_paper_config
from .works import CrossrefProvider

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "crossref",
    endpoint_map(
        (
            "works",
            EndpointDefinition.single(
                "academic",
                EndpointBinding(
                    CrossrefProvider,
                    CrossrefProvider.search_policy,
                    PaperSearchHit,
                    bind_search=prefer_question,
                ),
            ),
        ),
    ),
    authentication="none",
    contact="optional",
    required_config_keys=frozenset(),
    validate_config=validate_paper_config,
)
