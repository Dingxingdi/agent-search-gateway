"""Unpaywall DOI resolution."""

from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import OAResolution
from ..paper_common import validate_paper_config
from .doi import UnpaywallResolver

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "unpaywall",
    endpoint_map(
        (
            "doi",
            EndpointDefinition.single(
                "resolve",
                EndpointBinding(
                    UnpaywallResolver,
                    UnpaywallResolver.resolve_policy,
                    OAResolution,
                ),
            ),
        ),
    ),
    authentication="none",
    contact="required",
    validate_defaults=UnpaywallResolver.validate_defaults,
    required_config_keys=frozenset(),
    validate_config=validate_paper_config,
)
