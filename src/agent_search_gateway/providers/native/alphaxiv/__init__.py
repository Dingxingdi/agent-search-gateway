"""Native alphaXiv paper tools."""

from ....contracts.inputs import require_terms
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import PaperSearchHit, URLFetchCandidate
from ...http import validate_https_config
from .discover_papers import DiscoverPapers
from .get_paper_content import AlphaXivFetchAdapter
from .lookup_paper import LookupPaper

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "alphaxiv",
    endpoint_map(
        (
            "discover_papers",
            EndpointDefinition.single(
                "academic",
                EndpointBinding(
                    DiscoverPapers,
                    DiscoverPapers.search_policy,
                    PaperSearchHit,
                    bind_search=DiscoverPapers.bind_search,
                ),
            ),
        ),
        (
            "lookup_paper",
            EndpointDefinition.single(
                "academic",
                EndpointBinding(
                    LookupPaper,
                    LookupPaper.search_policy,
                    PaperSearchHit,
                    bind_search=require_terms,
                ),
            ),
        ),
        (
            "get_paper_content",
            EndpointDefinition.single(
                "fetch",
                EndpointBinding(
                    AlphaXivFetchAdapter,
                    AlphaXivFetchAdapter.fetch_policy,
                    URLFetchCandidate,
                    supports_url=AlphaXivFetchAdapter.supports_url,
                ),
            ),
        ),
    ),
    validate_config=validate_https_config,
)
