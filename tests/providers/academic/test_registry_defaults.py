from pathlib import Path

import httpx
import pytest

from agent_search_gateway.contracts.execution import AcademicSearchProvider
from agent_search_gateway.contracts.inputs import (
    BoundSearch,
    SearchBinder,
    SearchInputs,
    prefer_question,
    prefer_terms,
    require_terms,
)
from agent_search_gateway.contracts.options import OptionError, prepare_options
from agent_search_gateway.contracts.results import OAResolution, PaperSearchHit
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ConfigFailure, ExecutionFailure
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.alphaxiv.discover_papers import DiscoverPapers
from agent_search_gateway.providers.native.alphaxiv.lookup_paper import LookupPaper
from agent_search_gateway.providers.native.arxiv.query import ArxivProvider
from agent_search_gateway.providers.native.core.search_works import CoreProvider
from agent_search_gateway.providers.native.crossref.works import CrossrefProvider
from agent_search_gateway.providers.native.dblp.search_publ import DblpProvider
from agent_search_gateway.providers.native.openalex.works import OpenAlexProvider
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.providers.native.semantic_scholar.paper_search import (
    SemanticScholarProvider,
)
from agent_search_gateway.providers.native.unpaywall.doi import UnpaywallResolver
from agent_search_gateway.providers.native.valyu.search import ValyuProvider
from tests.support.endpoint_cases import ENDPOINT_CASES
from tests.support.http import RecordingJsonExecutor


def test_default_academic_registry_has_exact_order_factories_and_requirements() -> None:
    registrations = [
        (provider, name, endpoint.bindings["academic"])
        for provider in builtin_definitions().values()
        for name, endpoint in provider.endpoints.items()
        if "academic" in endpoint.bindings
    ]
    assert [
        (item.name, endpoint, binding.factory, item.authentication, item.contact)
        for item, endpoint, binding in registrations
    ] == [
        ("alphaxiv", "discover_papers", DiscoverPapers, "required", "none"),
        ("alphaxiv", "lookup_paper", LookupPaper, "required", "none"),
        ("valyu", "search", ValyuProvider, "required", "none"),
        ("arxiv", "query", ArxivProvider, "none", "none"),
        ("semantic_scholar", "paper_search", SemanticScholarProvider, "optional", "none"),
        ("openalex", "works", OpenAlexProvider, "required", "optional"),
        ("dblp", "search_publ", DblpProvider, "none", "none"),
        ("crossref", "works", CrossrefProvider, "none", "optional"),
        ("core", "search_works", CoreProvider, "required", "none"),
    ]
    discover = registrations[0][2]
    lookup = registrations[1][2]
    assert discover.bind_search is DiscoverPapers.bind_search
    assert discover.policy == DiscoverPapers.search_policy
    assert lookup.bind_search is require_terms
    assert lookup.policy == LookupPaper.search_policy
    for item, _, binding in registrations:
        assert binding.policy is not None
        expected = {"api_url", "query_fields"} if item.name == "arxiv" else {"api_url"}
        assert item.allowed_config_keys == expected
        assert item.credential_option_keys == {"api_url"}


def test_default_oa_registry_registers_unpaywall_with_required_contact() -> None:
    [(item, name, binding)] = [
        (provider, name, endpoint.bindings["resolve"])
        for provider in builtin_definitions().values()
        for name, endpoint in provider.endpoints.items()
        if "resolve" in endpoint.bindings
    ]
    assert (item.name, name) == ("unpaywall", "doi")
    assert binding.factory is UnpaywallResolver
    assert item.authentication == "none"
    assert item.contact == "required"
    assert item.allowed_config_keys == frozenset({"api_url"})
    assert item.credential_option_keys == frozenset({"api_url"})


async def test_arxiv_query_requires_terms_and_preserves_query_fields() -> None:
    catalog = builtin_definitions()
    assert "arxiv" in catalog
    definition = catalog["arxiv"]
    assert definition.allowed_config_keys == {"api_url", "query_fields"}
    binding = definition.endpoints["query"].bindings["academic"]
    assert binding.bind_search is not None and binding.policy is not None
    options = prepare_options(binding.policy, {}, {"max_results": 5})
    assert binding.bind_search(SearchInputs(None, "Q"), options, binding.policy) is None
    bound = binding.bind_search(SearchInputs('"graph models" AI', "Q"), options, binding.policy)
    assert bound is not None

    sample = Path(__file__).parents[2] / "fixtures/providers/academic/arxiv/search.xml"
    executor = RecordingJsonExecutor([sample.read_text()])
    provider = binding.factory(executor, query_fields=["abs", "ti"])
    assert isinstance(provider, ArxivProvider)
    [hit] = await provider.search(bound.query, effective_options=bound.options)
    assert hit.source_id == "2401.12345"
    assert hit.url == "https://arxiv.org/abs/2401.12345v2"
    [request] = executor.requests
    assert request.params == {
        "search_query": '(abs:"graph models" OR ti:"graph models") AND (abs:AI OR ti:AI)',
        "max_results": 5,
    }


@pytest.mark.parametrize("fields", ["ti", [], ["ti", "ti"], ["all"], [["ti"]]])
def test_arxiv_rejects_invalid_connection_fields(fields: object) -> None:
    validate = builtin_definitions()["arxiv"].validate_config
    assert validate is not None
    validate({"query_fields": ["ti"]}, False)
    with pytest.raises(ConfigFailure, match="query_fields"):
        validate({"query_fields": fields}, False)


@pytest.mark.parametrize(
    ("name", "authentication", "contact", "factory", "binder", "protected"),
    [
        ("arxiv", "none", "none", ArxivProvider, require_terms, "search_query"),
        ("semantic_scholar", "optional", "none", SemanticScholarProvider, prefer_terms, "fields"),
        ("openalex", "required", "optional", OpenAlexProvider, prefer_terms, "search"),
        ("dblp", "none", "none", DblpProvider, prefer_terms, "q"),
        ("crossref", "none", "optional", CrossrefProvider, prefer_question, "mailto"),
        ("core", "required", "none", CoreProvider, prefer_question, "q"),
        ("unpaywall", "none", "required", UnpaywallResolver, None, "email"),
    ],
)
def test_native_paper_endpoint(
    name: str,
    authentication: str,
    contact: str,
    factory: type,
    binder: SearchBinder | None,
    protected: str,
) -> None:
    catalog = builtin_definitions()
    assert name in catalog
    definition = catalog[name]
    assert (definition.authentication, definition.contact) == (authentication, contact)
    assert definition.credential_option_keys == {"api_url"}
    assert not definition.required_config_keys
    assert definition.validate_config is not None
    authenticated = authentication == "required"
    definition.validate_config({}, authenticated)
    definition.validate_config({"api_url": "https://example.test/api"}, authenticated)
    for invalid in ("http://example.test", "https://user@example.test", "https://"):
        with pytest.raises(ConfigFailure):
            definition.validate_config({"api_url": invalid}, authenticated)

    [case] = [entry for entry in ENDPOINT_CASES if entry.provider == name]
    assert tuple(definition.endpoints) == (case.endpoint,)
    endpoint = definition.endpoints[case.endpoint]
    assert endpoint.default_interface == case.default_interface
    assert tuple(endpoint.bindings) == case.interfaces
    [binding] = endpoint.bindings.values()
    assert binding.factory is factory
    assert binding.supports_url is None
    assert binding.policy is not None
    assert binding.bind_search is binder
    for field in (protected, "format"):
        with pytest.raises(OptionError):
            prepare_options(binding.policy, {field: "override"}, {})
        with pytest.raises(OptionError):
            prepare_options(binding.policy, {}, {field: "override"})

    if binder is None:
        assert binding.result_type is OAResolution
        assert binding.policy is UnpaywallResolver.resolve_policy
        assert definition.validate_defaults is UnpaywallResolver.validate_defaults
        with pytest.raises(OptionError):
            definition.validate_defaults({}, None, {})
        return

    assert binding.result_type is PaperSearchHit
    assert definition.validate_defaults is None
    options = prepare_options(binding.policy, {}, {})
    assert binding.policy is getattr(factory, "search_policy", None)
    both = "Q" if binder is prefer_question else "K"
    for terms, question, expected in (
        ("K", None, "K"),
        (None, "Q", None if binder is require_terms else "Q"),
        ("K", "Q", both),
    ):
        result = binder(SearchInputs(terms, question), options, binding.policy)
        assert result == (None if expected is None else BoundSearch(expected, options))


@pytest.mark.parametrize(
    "name", ["arxiv", "semantic_scholar", "openalex", "dblp", "crossref", "core", "unpaywall"]
)
async def test_native_paper_timeout_is_one_failed_call(name: str) -> None:
    requests: list[httpx.Request] = []

    def timeout(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise httpx.ReadTimeout("timeout", request=request)

    catalog = builtin_definitions()
    assert name in catalog
    [endpoint] = catalog[name].endpoints.values()
    [binding] = endpoint.bindings.values()
    credentials = {}
    if name in ("openalex", "core"):
        credentials["api_key"] = SecretValue("synthetic")
    if name == "unpaywall":
        credentials["contact_email"] = SecretValue("contact@example.test")
    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name=name)
        provider = binding.factory(executor, **credentials)
        with pytest.raises(ExecutionFailure):
            if isinstance(provider, UnpaywallResolver):
                await provider.resolve("10.1000/closed")
            else:
                assert isinstance(provider, AcademicSearchProvider)
                await provider.search("AI")
    [request] = requests
    assert request.url.scheme == "https"


async def test_explicit_alphaxiv_fetch_skips_inapplicable_urls_before_sending(
    tmp_path: Path,
) -> None:
    from contextlib import aclosing

    from agent_search_gateway.contracts.requests import URLFetchRequest
    from agent_search_gateway.errors import ErrorCode
    from agent_search_gateway.runtime.assembly import Runtime
    from agent_search_gateway.storage.paths import RuntimePaths
    from tests.support.http import recording_response_transport
    from tests.support.native_config import resolve_with_postprocessor

    provider = {
        "credentials": [{"api_url": "https://example.test/mcp/v1", "api_key_env": "KEY"}],
        "instances": [{"name": "paper", "endpoint": "get_paper_content", "interface": "fetch"}],
    }
    config = resolve_with_postprocessor({"providers": {"alphaxiv": provider}}, {"KEY": "synthetic"})
    transport, requests = recording_response_transport(500, b"unexpected request")
    runtime = await Runtime.build(
        config,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=transport),
    )
    async with aclosing(runtime):
        [key] = runtime.bindings.fetch_view
        assert (key.provider, key.instance) == ("alphaxiv", "paper")
        with pytest.raises(ExecutionFailure) as failure:
            await runtime.fetch_orchestrator.url_fetch(URLFetchRequest("https://example.test/page"))
        assert failure.value.code is ErrorCode.NO_URL_FETCH_PROVIDERS
        assert not requests
