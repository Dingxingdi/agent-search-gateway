"""Built-in academic discovery and open-access resolver registrations."""

from ...contracts.inputs import prefer_terms, require_terms
from ..http import validate_https_config
from ..native.arxiv.query import ArxivProvider
from ..native.core.search_works import CoreProvider
from ..native.crossref.works import CrossrefProvider
from ..native.dblp.search_publ import DblpProvider
from ..native.openalex.works import OpenAlexProvider
from ..native.semantic_scholar.paper_search import SemanticScholarProvider
from ..native.unpaywall.doi import UnpaywallResolver
from ..native.valyu.search import ValyuProvider
from .alphaxiv import AlphaXivProvider
from .registry import (
    AcademicProviderRegistration,
    AcademicProviderRegistry,
    OAResolverRegistration,
    OAResolverRegistry,
)

_ALLOWED_OPTIONS = frozenset({"api_url"})


def build_default_academic_registry() -> AcademicProviderRegistry:
    registry = AcademicProviderRegistry()
    registrations = (
        AcademicProviderRegistration(
            "arxiv",
            ArxivProvider,
            _ALLOWED_OPTIONS | {"query_fields"},
            "none",
            "none",
            operation_policies={"search": ArxivProvider.search_policy},
            bind_search=require_terms,
        ),
        AcademicProviderRegistration(
            "semantic_scholar",
            SemanticScholarProvider,
            _ALLOWED_OPTIONS,
            "optional",
            "none",
            operation_policies={"search": SemanticScholarProvider.search_policy},
            bind_search=prefer_terms,
        ),
        AcademicProviderRegistration(
            "openalex",
            OpenAlexProvider,
            _ALLOWED_OPTIONS,
            "required",
            "optional",
            operation_policies={"search": OpenAlexProvider.search_policy},
            bind_search=prefer_terms,
        ),
        AcademicProviderRegistration(
            "dblp",
            DblpProvider,
            _ALLOWED_OPTIONS,
            "none",
            "none",
            operation_policies={"search": DblpProvider.search_policy},
            bind_search=prefer_terms,
        ),
        AcademicProviderRegistration(
            "crossref",
            CrossrefProvider,
            _ALLOWED_OPTIONS,
            "none",
            "optional",
            operation_policies={"search": CrossrefProvider.search_policy},
        ),
        AcademicProviderRegistration(
            "core",
            CoreProvider,
            _ALLOWED_OPTIONS,
            "required",
            "none",
            operation_policies={"search": CoreProvider.search_policy},
        ),
        AcademicProviderRegistration(
            "valyu",
            ValyuProvider,
            _ALLOWED_OPTIONS,
            "required",
            "none",
            operation_policies={"search": ValyuProvider.search_policy},
            bind_search=prefer_terms,
        ),
        AcademicProviderRegistration(
            "alphaxiv",
            AlphaXivProvider,
            _ALLOWED_OPTIONS,
            "required",
            "none",
            operation_policies={"search": AlphaXivProvider.search_policy},
            bind_search=AlphaXivProvider.bind_search,
            validate_config=validate_https_config,
            required_config_keys=_ALLOWED_OPTIONS,
        ),
    )
    for registration in registrations:
        registry.register(registration)
    return registry


def build_default_oa_resolver_registry() -> OAResolverRegistry:
    registry = OAResolverRegistry()
    registry.register(
        OAResolverRegistration(
            "unpaywall",
            UnpaywallResolver,
            _ALLOWED_OPTIONS,
            "none",
            "required",
            operation_policies={"resolve": UnpaywallResolver.resolve_policy},
            validate_defaults=UnpaywallResolver.validate_defaults,
        )
    )
    return registry
