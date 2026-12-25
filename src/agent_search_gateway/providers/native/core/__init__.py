"""CORE paper search."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import PaperSearchHit
from ..paper_common import validate_paper_config
from .search_works import CoreProvider

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "core",
    endpoint_map(
        (
            "search_works",
            EndpointDefinition.single(
                "academic",
                EndpointBinding(
                    CoreProvider,
                    CoreProvider.search_policy,
                    PaperSearchHit,
                    bind_search=prefer_question,
                ),
            ),
        ),
    ),
    required_config_keys=frozenset(),
    validate_config=validate_paper_config,
)
