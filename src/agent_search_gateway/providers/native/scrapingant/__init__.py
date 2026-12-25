"""ScrapingAnt native endpoints."""

from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import URLFetchCandidate
from .markdown import ScrapingAntAdapter

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "scrapingant",
    endpoint_map(
        (
            "markdown",
            EndpointDefinition.single(
                "fetch",
                EndpointBinding(
                    ScrapingAntAdapter, ScrapingAntAdapter.fetch_policy, URLFetchCandidate
                ),
            ),
        ),
    ),
)
