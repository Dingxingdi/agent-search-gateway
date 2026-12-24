"""JinaReader native endpoints."""

from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import URLFetchCandidate
from .reader import JinaReaderAdapter

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "jina",
    endpoint_map(
        (
            "reader",
            EndpointDefinition.single(
                "fetch",
                EndpointBinding(
                    JinaReaderAdapter, JinaReaderAdapter.fetch_policy, URLFetchCandidate
                ),
            ),
        ),
    ),
    authentication="none",
)
