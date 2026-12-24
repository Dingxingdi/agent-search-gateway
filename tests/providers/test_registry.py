import pytest

from agent_search_gateway.contracts.instances import NativeInterface, ProviderCapabilities
from agent_search_gateway.contracts.results import KeywordSearchHit, URLFetchCandidate
from agent_search_gateway.providers.academic.defaults import (
    build_default_academic_registry,
    build_default_oa_resolver_registry,
)
from agent_search_gateway.providers.academic.registry import (
    AcademicProviderRegistration,
    AcademicProviderRegistry,
    OAResolverRegistration,
    OAResolverRegistry,
)
from agent_search_gateway.providers.catalog import (
    ANTIGRAVITY,
    ProviderCatalog,
    build_provider_catalog,
    validate_custom_llm,
)
from agent_search_gateway.providers.defaults import (
    ApifyAdapter,
    BrightDataAdapter,
    ContextDevAdapter,
    DecodoAdapter,
    DoubaoAdapter,
    KeenableAdapter,
    NimbleAdapter,
    OpenWebSearchAdapter,
    ScrapeDoAdapter,
    ScrapeGraphAIAdapter,
    ScraperAPIAdapter,
    ScrapingDogAdapter,
    ValyuAdapter,
    YouComAdapter,
    ZenRowsAdapter,
    build_default_registry,
)
from agent_search_gateway.providers.native.jina.reader import JinaReaderAdapter
from agent_search_gateway.providers.native.langsearch.web_search import LangSearchAdapter
from agent_search_gateway.providers.native.scrapingant.markdown import ScrapingAntAdapter
from agent_search_gateway.providers.native.serpapi.search import SerpApiAdapter
from agent_search_gateway.providers.native.yuanbao.search_pro import YuanbaoAdapter
from agent_search_gateway.providers.registry import ProviderRegistry, WebProviderRegistration
from agent_search_gateway.providers.web.baiduqianfan import BaiduQianfanAdapter
from agent_search_gateway.providers.web.zhihu import ZhihuAdapter
from tests.support.fakes import FakeKeywordSearchProvider, FakeURLFetchProvider


def test_web_registration_limits_member_options_to_endpoints_and_account_zones() -> None:
    for registration in build_default_registry().list_in_registration_order():
        expected = {"api_url"}
        if registration.name in {"tinyfish", "apify"}:
            expected = {"search_api_url", "fetch_api_url"}
        elif registration.name == "brightdata":
            expected.update({"search_zone", "fetch_zone"})
        assert registration.credential_option_keys == expected


def _factory() -> object:
    return object()


def test_web_provider_registration_requires_api_key_by_default() -> None:
    registration = WebProviderRegistration(
        "custom",
        ProviderCapabilities(search=True, fetch=False),
        _factory,
        frozenset({"api_url"}),
    )

    assert registration.requires_api_key is True
    assert registration.supports_optional_api_key is False


def test_registry_exposes_exact_capabilities_and_contract_types() -> None:
    registry = ProviderRegistry()
    search_only = WebProviderRegistration(
        name="search",
        capabilities=ProviderCapabilities(search=True, fetch=False),
        factory=_factory,
        allowed_config_keys=frozenset({"api_url"}),
    )
    fetch_only = WebProviderRegistration(
        name="fetch",
        capabilities=ProviderCapabilities(search=False, fetch=True),
        factory=_factory,
        allowed_config_keys=frozenset(),
    )
    dual = WebProviderRegistration(
        name="dual",
        capabilities=ProviderCapabilities(search=True, fetch=True),
        factory=_factory,
        allowed_config_keys=frozenset({"api_url"}),
    )
    for registration in (search_only, fetch_only, dual):
        registry.register(registration)

    assert registry.capabilities("dual") == ProviderCapabilities(search=True, fetch=True)
    assert [item.name for item in registry.for_stage("search")] == ["search", "dual"]
    assert [item.name for item in registry.for_stage("fetch")] == ["fetch", "dual"]
    assert [item.name for item in registry.list_in_registration_order()] == [
        "search",
        "fetch",
        "dual",
    ]

    hit = KeywordSearchHit("https://example.com", "title", "snippet", "raw", "clean")
    candidate = URLFetchCandidate("raw", "clean")
    assert hit.url == "https://example.com"
    assert candidate.raw_content == "raw"

    search_fake = FakeKeywordSearchProvider("fake-search", [hit])
    fetch_fake = FakeURLFetchProvider("fake-fetch", candidate)
    assert search_fake.calls == []
    assert fetch_fake.calls == []

    assert "URLStore" not in str(search_fake.search.__annotations__)
    assert "URLStore" not in str(fetch_fake.fetch.__annotations__)


def test_default_registry_preserves_existing_provider_contracts() -> None:
    registry = build_default_registry()
    assert [item.name for item in registry.list_in_registration_order()[:20]] == [
        "tavily",
        "firecrawl",
        "exa",
        "linkup",
        "brave",
        "anysearch",
        "tinyfish",
        "parallel",
        "brightdata",
        "scrape_do",
        "zenrows",
        "decodo",
        "scrapingdog",
        "scrapegraphai",
        "scraperapi",
        "scrapingant",
        "serpapi",
        "jina",
        "yuanbao",
        "zhihu",
    ]
    for name in ("parallel", "firecrawl"):
        registration = registry.require(name)
        assert registration.allowed_config_keys == {"api_url"}
        assert set(registration.operation_policies) == {"search", "fetch"}
    registrations = registry.list_in_registration_order()[8:20]

    expected = [
        (
            "brightdata",
            ProviderCapabilities(True, True),
            BrightDataAdapter,
            frozenset({"api_url", "search_zone", "fetch_zone"}),
        ),
        ("scrape_do", ProviderCapabilities(True, True), ScrapeDoAdapter, frozenset({"api_url"})),
        ("zenrows", ProviderCapabilities(True, True), ZenRowsAdapter, frozenset({"api_url"})),
        ("decodo", ProviderCapabilities(True, True), DecodoAdapter, frozenset({"api_url"})),
        (
            "scrapingdog",
            ProviderCapabilities(True, True),
            ScrapingDogAdapter,
            frozenset({"api_url"}),
        ),
        (
            "scrapegraphai",
            ProviderCapabilities(True, True),
            ScrapeGraphAIAdapter,
            frozenset({"api_url"}),
        ),
        ("scraperapi", ProviderCapabilities(True, True), ScraperAPIAdapter, frozenset({"api_url"})),
        (
            "scrapingant",
            ProviderCapabilities(False, True),
            ScrapingAntAdapter,
            frozenset({"api_url"}),
        ),
        ("serpapi", ProviderCapabilities(True, False), SerpApiAdapter, frozenset({"api_url"})),
        ("jina", ProviderCapabilities(False, True), JinaReaderAdapter, frozenset({"api_url"})),
        ("yuanbao", ProviderCapabilities(True, False), YuanbaoAdapter, frozenset({"api_url"})),
        ("zhihu", ProviderCapabilities(True, False), ZhihuAdapter, frozenset({"api_url"})),
    ]

    assert [
        (item.name, item.capabilities, item.factory, item.allowed_config_keys)
        for item in registrations
    ] == expected
    for name in ("zenrows", "decodo"):
        registration = registry.require(name)
        assert registration.requires_api_key is True
        assert registration.supports_optional_api_key is False
        assert registration.validate_config is None


@pytest.mark.parametrize(
    ("provider_name", "adapter_type"),
    [("yuanbao", YuanbaoAdapter), ("zhihu", ZhihuAdapter)],
)
def test_service_key_search_registration_contract(
    provider_name: str,
    adapter_type: type[YuanbaoAdapter] | type[ZhihuAdapter],
) -> None:
    registration = build_default_registry().require(provider_name)

    assert registration.factory is adapter_type
    assert registration.capabilities == ProviderCapabilities(search=True, fetch=False)
    assert registration.requires_api_key is True
    assert registration.allowed_config_keys == frozenset({"api_url"})


def test_default_registry_marks_jina_and_open_websearch_credentialless() -> None:
    registry = build_default_registry()

    jina = registry.require("jina")
    assert jina.name == "jina"
    assert jina.capabilities == ProviderCapabilities(search=False, fetch=True)
    assert jina.factory is JinaReaderAdapter
    assert jina.allowed_config_keys == frozenset({"api_url"})
    assert jina.requires_api_key is False
    assert {
        item.name
        for item in registry.list_in_registration_order()
        if not item.requires_api_key and not item.supports_optional_api_key
    } == {"jina", "open_websearch"}


def test_default_registry_adds_four_dual_capability_providers() -> None:
    registrations = build_default_registry().list_in_registration_order()
    expected = [
        ("doubao", DoubaoAdapter, frozenset({"api_url"}), True),
        ("youcom", YouComAdapter, frozenset({"api_url"}), False),
        ("keenable", KeenableAdapter, frozenset({"api_url"}), True),
        ("open_websearch", OpenWebSearchAdapter, frozenset({"api_url"}), False),
    ]
    for name, factory, allowed_keys, requires_key in expected:
        matches = [item for item in registrations if item.name == name]
        assert len(matches) == 1, f"{name} must be registered exactly once"
        [registration] = matches
        assert registration.factory is factory
        assert registration.capabilities == ProviderCapabilities(search=True, fetch=True)
        assert registration.allowed_config_keys == allowed_keys
        assert registration.requires_api_key is requires_key
    assert [item.name for item in registrations[20:24]] == [name for name, _, _, _ in expected]
    assert {item.name for item in registrations if item.supports_optional_api_key} == {"youcom"}


def test_default_registry_adds_one_baiduqianfan_search_only_provider() -> None:
    registrations = build_default_registry().list_in_registration_order()
    assert [item.name for item in registrations[24:26]] == ["baiduqianfan", "langsearch"]
    [registration] = [item for item in registrations if item.name == "baiduqianfan"]
    assert registration.factory is BaiduQianfanAdapter
    assert registration.capabilities == ProviderCapabilities(search=True, fetch=False)
    assert registration.requires_api_key is True
    assert registration.allowed_config_keys == frozenset({"api_url"})


def test_langsearch_registration_contract() -> None:
    registrations = build_default_registry().list_in_registration_order()
    [registration] = [item for item in registrations if item.name == "langsearch"]
    assert registration.factory is LangSearchAdapter
    assert registration.capabilities == ProviderCapabilities(search=True, fetch=False)
    assert registration.requires_api_key is True
    assert registration.supports_optional_api_key is False
    assert registration.allowed_config_keys == registration.credential_option_keys == {"api_url"}


def test_apify_registration_contract() -> None:
    registry = build_default_registry()
    registration = registry.get("apify")
    assert registration is not None
    names = [item.name for item in registry.list_in_registration_order()]
    assert names.count("apify") == 1 and names[28:31] == ["valyu", "apify", "deepseek"]
    assert registration.factory is ApifyAdapter
    assert registration.capabilities == ProviderCapabilities(search=True, fetch=True)
    assert registration.requires_api_key and not registration.supports_optional_api_key
    assert (
        registration.allowed_config_keys
        == registration.credential_option_keys
        == {
            "search_api_url",
            "fetch_api_url",
        }
    )


def test_deepseek_registration_contract() -> None:
    registry = build_default_registry()
    registration = registry.get("deepseek")
    assert registration is not None

    from agent_search_gateway.providers.defaults import DeepSeekAdapter

    names = [item.name for item in registry.list_in_registration_order()]
    assert names.count("deepseek") == 1
    assert names[30] == "deepseek"
    assert registration.factory is DeepSeekAdapter
    assert registration.capabilities == ProviderCapabilities(search=True, fetch=True)
    assert registration.requires_api_key is True
    assert registration.supports_optional_api_key is False
    assert registration.allowed_config_keys == registration.credential_option_keys == {"api_url"}
    assert registration.validate_config is None


def test_alphaxiv_fetch_only_registration() -> None:
    registry = build_default_registry()
    registration = registry.require("alphaxiv")
    from agent_search_gateway.providers.native.alphaxiv.get_paper_content import (
        AlphaXivFetchAdapter,
    )

    assert registration.factory is AlphaXivFetchAdapter
    assert registration.capabilities == ProviderCapabilities(False, True)
    assert registration.requires_api_key and not registration.supports_optional_api_key
    assert registration.allowed_config_keys == registration.credential_option_keys == {"api_url"}
    assert registration.operation_policies == {"fetch": AlphaXivFetchAdapter.fetch_policy}
    assert registration.supports_url is AlphaXivFetchAdapter.supports_url


def test_epochal_appends_one_dual_capability_registration() -> None:
    registry = build_default_registry()
    registration = registry.require("epochal")
    from agent_search_gateway.contracts.inputs import prefer_question
    from agent_search_gateway.providers.defaults import EpochalAdapter

    assert registration.factory is EpochalAdapter
    assert registration.capabilities == ProviderCapabilities(True, True)
    assert registration.requires_api_key and not registration.supports_optional_api_key
    assert registration.allowed_config_keys == registration.credential_option_keys == {"api_url"}
    assert registration.supports_url is None
    assert registration.bind_search is prefer_question
    assert registration.operation_policies == {
        "search": EpochalAdapter.search_policy,
        "fetch": EpochalAdapter.fetch_policy,
    }


def test_new_rest_providers_are_registered_in_approved_order() -> None:
    registrations = build_default_registry().list_in_registration_order()
    names = [item.name for item in registrations]
    factories = {"nimble": NimbleAdapter, "context_dev": ContextDevAdapter, "valyu": ValyuAdapter}
    assert not (missing := factories.keys() - set(names)), f"missing registrations: {missing}"
    assert len(names) == 33
    assert names[24:] == [
        "baiduqianfan",
        "langsearch",
        "nimble",
        "context_dev",
        "valyu",
        "apify",
        "deepseek",
        "alphaxiv",
        "epochal",
    ]
    for entry in registrations[26:29]:
        assert entry.factory is factories[entry.name]
        assert entry.capabilities == ProviderCapabilities(search=True, fetch=True)
        assert entry.requires_api_key
        assert entry.allowed_config_keys == entry.credential_option_keys == frozenset({"api_url"})


@pytest.fixture
def builtin_catalog() -> ProviderCatalog:
    return build_provider_catalog(
        build_default_registry(),
        build_default_academic_registry(),
        build_default_oa_resolver_registry(),
    )


def test_catalog_keeps_both_valyu_search_registrations() -> None:
    from agent_search_gateway.contracts.inputs import prefer_terms

    web_registry = build_default_registry()
    academic_registry = build_default_academic_registry()
    catalog = build_provider_catalog(
        web_registry, academic_registry, build_default_oa_resolver_registry()
    )
    assert list(catalog).count("valyu") == 1

    capabilities = catalog["valyu"]
    assert {interface: cap.operation for interface, cap in capabilities.items()} == {
        "web": "search",
        "academic": "search",
        "fetch": "fetch",
    }

    web = web_registry.require("valyu")
    academic = academic_registry.require("valyu")
    assert capabilities["web"].registration is web
    assert capabilities["academic"].registration is academic
    assert capabilities["fetch"].registration is web
    assert web.factory is ValyuAdapter
    assert web.factory is not academic.factory
    assert web.bind_search is academic.bind_search is prefer_terms
    assert web.operation_policies["search"] is not academic.operation_policies["search"]


@pytest.mark.parametrize(
    ("name", "operations"),
    [
        ("alphaxiv", {"academic": "search", "fetch": "fetch"}),
        ("epochal", {"web": "search", "fetch": "fetch"}),
        ("unpaywall", {"resolve": "resolve"}),
        ("antigravity", {"web": "search", "academic": "search", "fetch": "fetch"}),
    ],
)
def test_catalog_exposes_exact_provider_operations(
    builtin_catalog: ProviderCatalog, name: str, operations: dict[str, str]
) -> None:
    assert name in builtin_catalog
    assert {
        interface: cap.operation for interface, cap in builtin_catalog[name].items()
    } == operations


@pytest.mark.parametrize(
    ("name", "provider_type", "error"),
    [
        ("", "llm", "provider name"),
        ("  ", "llm", "provider name"),
        ("llm:custom", "llm", "provider name"),
        ("valyu", "llm", "reserved"),
        ("arxiv", "llm", "reserved"),
        ("unpaywall", "llm", "reserved"),
        ("antigravity", "llm", "reserved"),
        ("custom", None, r"providers\.custom\.type"),
        ("custom", "LLM", r"providers\.custom\.type"),
        ("custom", True, r"providers\.custom\.type"),
        ("Valyu", "llm", None),
        ("Antigravity", "llm", None),
    ],
)
def test_catalog_validates_custom_llm_declarations(
    builtin_catalog: ProviderCatalog, name: str, provider_type: object, error: str | None
) -> None:
    if error is None:
        validate_custom_llm(name, provider_type, builtin_catalog)
    else:
        with pytest.raises(ValueError, match=error):
            validate_custom_llm(name, provider_type, builtin_catalog)


def test_catalog_is_a_read_only_snapshot_of_injected_registries() -> None:
    registry = ProviderRegistry()
    academic_registry = AcademicProviderRegistry()
    oa_resolver_registry = OAResolverRegistry()
    web = WebProviderRegistration(
        "shared", ProviderCapabilities(True, False), _factory, frozenset()
    )
    academic = AcademicProviderRegistration("shared", _factory)
    resolver = OAResolverRegistration("resolver", _factory)
    registry.register(web)
    academic_registry.register(academic)
    oa_resolver_registry.register(resolver)

    catalog = build_provider_catalog(registry, academic_registry, oa_resolver_registry)
    oa_resolver_registry.register(OAResolverRegistration("new", _factory))

    assert list(catalog) == ["shared", "resolver", ANTIGRAVITY]
    assert list(catalog["shared"]) == ["web", "academic"]
    assert catalog["shared"]["web"].registration is web
    assert catalog["shared"]["academic"].registration is academic
    assert catalog["resolver"]["resolve"].registration is resolver
    assert all(cap.registration is None for cap in catalog[ANTIGRAVITY].values())
    with pytest.raises(TypeError):
        catalog["replacement"] = catalog["shared"]  # type: ignore[index]
    with pytest.raises(TypeError):
        catalog["shared"]["web"] = catalog["resolver"]["resolve"]  # type: ignore[index]


async def test_tavily_exposes_only_search_and_extract() -> None:
    from agent_search_gateway.contracts.execution import KeywordSearchProvider, URLFetchProvider
    from agent_search_gateway.contracts.inputs import SearchInputs, prefer_question
    from agent_search_gateway.contracts.options import prepare_options
    from agent_search_gateway.observability import SecretValue
    from agent_search_gateway.providers.native.registry import builtin_definitions
    from agent_search_gateway.url_normalization import normalize_url
    from tests.support.endpoint_cases import ENDPOINT_CASES
    from tests.support.http import RecordingJsonExecutor

    provider = builtin_definitions()["tavily"]
    assert provider.name == "tavily"
    assert provider.authentication == "required"
    assert provider.contact == "none"
    assert provider.allowed_config_keys == provider.credential_option_keys == {"api_url"}
    assert provider.required_config_keys == {"api_url"}
    assert {
        name: (endpoint.default_interface, tuple(endpoint.bindings))
        for name, endpoint in provider.endpoints.items()
    } == {
        case.endpoint: (case.default_interface, case.interfaces)
        for case in ENDPOINT_CASES
        if case.provider == "tavily"
    }
    with pytest.raises(KeyError):
        provider.endpoints["research"]

    search = provider.endpoints["search"].bindings["web"]
    extract = provider.endpoints["extract"].bindings["fetch"]
    assert search.result_type is KeywordSearchHit
    assert extract.result_type is URLFetchCandidate
    assert search.bind_search is prefer_question
    assert extract.bind_search is None and extract.supports_url is None
    assert search.policy is not None and extract.policy is not None

    target = normalize_url("https://example.test/article")
    executor = RecordingJsonExecutor(
        [
            {"results": [{"url": target}]},
            {"results": [{"url": "https://EXAMPLE.test/article", "raw_content": " body "}]},
        ]
    )
    settings = dict(
        name=provider.name,
        api_url="https://tavily.example.test/",
        secret=SecretValue("synthetic"),
        http_executor=executor,
    )
    web = search.factory(**settings)
    fetch = extract.factory(**settings)
    assert isinstance(web, KeywordSearchProvider) and not isinstance(web, URLFetchProvider)
    assert isinstance(fetch, URLFetchProvider) and not isinstance(fetch, KeywordSearchProvider)
    bound = search.bind_search(
        SearchInputs("keywords", "question"),
        prepare_options(search.policy, {"search_depth": "advanced"}, {"max_results": 5}),
        search.policy,
    )
    assert bound is not None
    assert await web.search(bound.query, effective_options=bound.options) == [
        KeywordSearchHit(target)
    ]
    assert len(executor.requests) == 1
    options = prepare_options(extract.policy, {}, {"format": "text"})
    assert await fetch.fetch(target, effective_options=options) == URLFetchCandidate(" body ")
    first, second = executor.requests
    assert first.method == second.method == "POST"
    assert first.headers == second.headers == {"Authorization": "Bearer synthetic"}
    assert first.url == "https://tavily.example.test/search"
    assert first.json_body == {"query": "question", "search_depth": "advanced", "max_results": 5}
    assert second.url == "https://tavily.example.test/extract"
    assert second.json_body == {"urls": [target], "format": "text"}
    assert first.private_options and second.private_options


def test_native_definitions_are_read_only_and_open_to_injection() -> None:
    from dataclasses import replace

    from agent_search_gateway.contracts.instances import EndpointDefinition, ProviderDefinition
    from agent_search_gateway.providers.native.registry import builtin_definitions, definition_map

    builtins = builtin_definitions()
    tavily = builtins["tavily"]
    bindings = dict(tavily.endpoints["search"].bindings)
    endpoints = {"lookup": EndpointDefinition("web", bindings)}
    provider = ProviderDefinition("unfamiliar", endpoints)
    catalog = definition_map(provider, tavily)
    endpoints.clear()
    bindings.clear()

    assert list(catalog) == ["unfamiliar", "tavily"]
    assert "unfamiliar" not in builtin_definitions()
    lookup = catalog["unfamiliar"].endpoints["lookup"]
    assert tuple(lookup.bindings) == ("web",)
    with pytest.raises(TypeError):
        builtins["other"] = provider  # type: ignore[index]
    with pytest.raises(TypeError):
        provider.endpoints["extra"] = lookup  # type: ignore[index]
    with pytest.raises(TypeError):
        lookup.bindings["web"] = lookup.bindings["web"]  # type: ignore[index]
    with pytest.raises(ValueError, match="duplicate provider"):
        definition_map(provider, replace(provider))
    with pytest.raises(ValueError, match="reserved"):
        definition_map(replace(provider, name="antigravity"))


def test_native_endpoints_reject_empty_duplicate_and_inconsistent_bindings() -> None:
    from dataclasses import replace

    from agent_search_gateway.contracts.instances import (
        EndpointDefinition,
        ProviderDefinition,
        endpoint_map,
    )
    from agent_search_gateway.providers.native.registry import builtin_definitions

    endpoints = builtin_definitions()["tavily"].endpoints
    web = endpoints["search"].bindings["web"]
    with pytest.raises(ValueError, match="no endpoints"):
        ProviderDefinition("empty", {})
    with pytest.raises(ValueError, match="duplicate endpoint"):
        endpoint_map(("lookup", endpoints["search"]), ("lookup", endpoints["extract"]))
    with pytest.raises(ValueError, match="no bindings"):
        EndpointDefinition("web", {})
    with pytest.raises(ValueError, match="default interface"):
        EndpointDefinition("fetch", {"web": web})
    with pytest.raises(ValueError, match="result type"):
        EndpointDefinition("fetch", {"fetch": web})
    with pytest.raises(ValueError, match="search binder"):
        EndpointDefinition("web", {"web": replace(web, bind_search=None)})
    with pytest.raises(ValueError, match="URL predicate"):
        EndpointDefinition("web", {"web": replace(web, supports_url=lambda url: True)})


@pytest.mark.parametrize(
    ("endpoint", "interface", "keys"),
    [
        ("search", "web", ("query", "queries")),
        ("extract", "fetch", ("url", "urls")),
    ],
)
def test_tavily_both_option_layers_protect_input_and_callbacks(
    endpoint: str, interface: NativeInterface, keys: tuple[str, ...]
) -> None:
    from agent_search_gateway.contracts.options import OptionError, prepare_options
    from agent_search_gateway.providers.native.registry import builtin_definitions

    target = builtin_definitions()["tavily"].endpoints[endpoint]
    policy = target.bindings[interface].policy
    assert policy is not None
    for key in (*keys, "callback", "actions", "webhook"):
        with pytest.raises(OptionError, match="Protected"):
            prepare_options(policy, {key: []}, {})
        with pytest.raises(OptionError, match="Protected"):
            prepare_options(policy, {}, {key: []})


def test_native_binding_does_not_retain_mutable_policy_metadata() -> None:
    from dataclasses import replace

    from agent_search_gateway.contracts.options import OperationPolicy
    from agent_search_gateway.providers.native.registry import builtin_definitions

    search = builtin_definitions()["tavily"].endpoints["search"].bindings["web"]
    keys = {"old": "new"}
    binding = replace(search, policy=OperationPolicy(removed_config_keys=keys))
    keys.clear()
    assert binding.policy is not None
    with pytest.raises(TypeError):
        binding.policy.removed_config_keys["extra"] = "key"  # type: ignore[index]
    assert binding.policy.removed_config_keys == {"old": "new"}


async def test_valyu_search_uses_two_bindings_in_one_endpoint() -> None:
    from agent_search_gateway.contracts.execution import (
        AcademicSearchProvider,
        KeywordSearchProvider,
    )
    from agent_search_gateway.contracts.inputs import SearchInputs, prefer_terms
    from agent_search_gateway.contracts.options import OptionError, prepare_options
    from agent_search_gateway.contracts.results import PaperSearchHit
    from agent_search_gateway.errors import ProtocolFailure
    from agent_search_gateway.observability import SecretValue
    from agent_search_gateway.providers.native.registry import builtin_definitions
    from tests.support.http import RecordingJsonExecutor

    catalog = builtin_definitions()
    assert "valyu" in catalog
    endpoint = catalog["valyu"].endpoints["search"]
    assert endpoint.default_interface == "web"
    general = endpoint.bindings[endpoint.default_interface]
    papers = endpoint.bindings["academic"]
    assert general.result_type is KeywordSearchHit
    assert papers.result_type is PaperSearchHit
    for binding in (general, papers):
        assert binding.bind_search is prefer_terms
        assert binding.policy is not None
        for key in (
            "query",
            "queries",
            "search_type",
            "sources",
            "included_sources",
            "excluded_sources",
        ):
            with pytest.raises(OptionError, match="Protected"):
                prepare_options(binding.policy, {key: []}, {})
            with pytest.raises(OptionError, match="Protected"):
                prepare_options(binding.policy, {}, {key: []})

    url = "https://example.test/paper"
    paper = {"source_type": "paper", "id": "42", "title": "Study", "url": url}
    executor = RecordingJsonExecutor(
        [
            {"success": True, "results": [{"url": url}]},
            {"success": True, "results": [paper, {"url": url}]},
            {"success": True, "results": {}},
        ]
    )
    secret = SecretValue("synthetic")
    api_url = "https://valyu.example.test"
    web = general.factory(name="valyu", api_url=api_url, secret=secret, http_executor=executor)
    academic = papers.factory(executor, api_url=api_url, api_key=secret)
    assert isinstance(web, KeywordSearchProvider)
    assert isinstance(academic, AcademicSearchProvider)
    assert general.bind_search is not None and papers.bind_search is not None
    terms = general.bind_search(SearchInputs("K", "Q"), None, general.policy)
    question = papers.bind_search(SearchInputs(None, "Q"), None, papers.policy)
    assert terms and question
    assert await web.search(terms.query) == [KeywordSearchHit(url)]
    assert await academic.search(question.query) == [
        PaperSearchHit("valyu", "42", "Study", url=url)
    ]
    with pytest.raises(ProtocolFailure):
        await academic.search("bad envelope")
    first, second, failed = executor.requests
    assert first.url == second.url == api_url + "/v1/search"
    assert first.headers == second.headers == {"X-API-Key": "synthetic"}
    assert first.stage == "search" and second.stage == failed.stage == "paper_search"
    assert first.json_body == {"query": "K", "search_type": "web"}
    assert second.json_body == {
        "query": "Q",
        "search_type": "proprietary",
        "included_sources": ["academic"],
    }


@pytest.mark.parametrize("name", ["valyu", "brightdata", "zenrows"])
def test_shared_native_endpoint_inventory(name: str) -> None:
    from agent_search_gateway.contracts.inputs import prefer_question, prefer_terms
    from agent_search_gateway.providers.native.registry import builtin_definitions
    from tests.support.endpoint_cases import ENDPOINT_CASES

    catalog = builtin_definitions()
    assert name in catalog
    provider = catalog[name]
    assert provider.authentication == "required" and provider.contact == "none"
    keys = {"api_url"}
    if name == "brightdata":
        keys.update({"search_zone", "fetch_zone"})
    assert provider.allowed_config_keys == provider.required_config_keys == keys
    assert provider.credential_option_keys == keys
    assert {
        operation: (endpoint.default_interface, tuple(endpoint.bindings))
        for operation, endpoint in provider.endpoints.items()
    } == {
        case.endpoint: (case.default_interface, case.interfaces)
        for case in ENDPOINT_CASES
        if case.provider == name
    }
    for endpoint in provider.endpoints.values():
        for interface, binding in endpoint.bindings.items():
            assert binding.supports_url is None and binding.policy is not None
            if interface == "fetch":
                assert binding.result_type is URLFetchCandidate and binding.bind_search is None
            else:
                assert binding.bind_search is (prefer_terms if name == "valyu" else prefer_question)


async def test_valyu_contents_only_accepts_synchronous_fetch() -> None:
    from agent_search_gateway.contracts.execution import KeywordSearchProvider, URLFetchProvider
    from agent_search_gateway.contracts.options import OptionError, prepare_options
    from agent_search_gateway.observability import SecretValue
    from agent_search_gateway.providers.native.registry import builtin_definitions
    from agent_search_gateway.url_normalization import normalize_url
    from tests.support.http import RecordingJsonExecutor

    provider = builtin_definitions()["valyu"]
    assert "contents" in provider.endpoints
    binding = provider.endpoints["contents"].bindings["fetch"]
    assert binding.policy is not None
    for key in ("urls", "url", "async", "summary", "screenshot"):
        with pytest.raises(OptionError, match="Protected"):
            prepare_options(binding.policy, {}, {key: True})
    url = normalize_url("https://example.test/paper")
    item = {"status": "success", "url": url, "content": "text"}
    executor = RecordingJsonExecutor([{"success": True, "results": [item]}])
    member = binding.factory(
        name="valyu",
        secret=SecretValue("synthetic"),
        api_url="https://valyu.test",
        http_executor=executor,
    )
    assert isinstance(member, URLFetchProvider) and not isinstance(member, KeywordSearchProvider)
    assert await member.fetch(url) == URLFetchCandidate("text", "text")
    (request,) = executor.requests
    assert request.url == "https://valyu.test/v1/contents"
    assert request.json_body == {
        "urls": [url],
        "summary": False,
        "screenshot": False,
        "async": False,
    }


@pytest.mark.parametrize(
    ("name", "empty", "protected"),
    [
        ("firecrawl", {"success": True, "data": {"web": []}}, "scrapeOptions"),
        ("exa", {"results": []}, "additionalQueries"),
        ("anysearch", {"code": 0, "data": {"results": []}}, "format"),
        ("brave", {"web": {"results": []}}, "q"),
        ("epochal", {"results": []}, "include_text"),
        ("decodo", {"status": "done", "organic": []}, "markdown"),
    ],
)
async def test_web_endpoint_bindings(name: str, empty: object, protected: str) -> None:
    from agent_search_gateway.contracts.execution import KeywordSearchProvider, URLFetchProvider
    from agent_search_gateway.contracts.inputs import SearchInputs, prefer_question
    from agent_search_gateway.contracts.options import OptionError, prepare_options
    from agent_search_gateway.errors import ExecutionFailure
    from agent_search_gateway.observability import SecretValue
    from agent_search_gateway.providers.http import validate_https_config
    from agent_search_gateway.providers.native.registry import builtin_definitions
    from tests.support.endpoint_cases import ENDPOINT_CASES
    from tests.support.http import RecordingJsonExecutor

    catalog = builtin_definitions()
    assert name in catalog
    provider = catalog[name]
    assert provider.authentication == "required" and provider.contact == "none"
    assert provider.allowed_config_keys == provider.required_config_keys == {"api_url"}
    assert provider.credential_option_keys == {"api_url"}
    assert provider.validate_config is (validate_https_config if name == "epochal" else None)
    assert {
        operation: (endpoint.default_interface, tuple(endpoint.bindings))
        for operation, endpoint in provider.endpoints.items()
    } == {
        case.endpoint: (case.default_interface, case.interfaces)
        for case in ENDPOINT_CASES
        if case.provider == name
    }

    executor = RecordingJsonExecutor([empty, []])
    for endpoint in provider.endpoints.values():
        binding = endpoint.bindings[endpoint.default_interface]
        assert binding.policy is not None and binding.supports_url is None
        member = binding.factory(
            name=name,
            api_url="https://api.test",
            secret=SecretValue("fixture"),
            http_executor=executor,
        )
        if endpoint.default_interface == "fetch":
            assert binding.result_type is URLFetchCandidate and binding.bind_search is None
            assert isinstance(member, URLFetchProvider) and not isinstance(
                member, KeywordSearchProvider
            )
            with pytest.raises(OptionError, match="Protected"):
                prepare_options(binding.policy, {}, {"url": "https://other.test/"})
            continue
        assert binding.result_type is KeywordSearchHit and binding.bind_search is prefer_question
        assert isinstance(member, KeywordSearchProvider) and not isinstance(
            member, URLFetchProvider
        )
        with pytest.raises(OptionError, match="Protected"):
            prepare_options(binding.policy, {}, {protected: True})
        options = prepare_options(binding.policy, {}, {})
        bound = binding.bind_search(SearchInputs("terms", "question"), options, binding.policy)
        assert bound is not None and bound.query == "question"
        assert await member.search(bound.query, effective_options=bound.options) == []
        with pytest.raises(ExecutionFailure):
            await member.search(bound.query, effective_options=bound.options)
    assert [request.stage for request in executor.requests] == ["search", "search"]


@pytest.mark.parametrize(
    ("name", "operation", "path", "payload", "body"),
    [
        (
            "exa",
            "contents",
            "/contents",
            {
                "statuses": [{"id": "https://page.test/a", "status": "success"}],
                "results": [{"url": "https://page.test/a", "text": "page"}],
            },
            {"urls": ["https://page.test/a"], "text": True},
        ),
        (
            "epochal",
            "fetch",
            "/v1/fetch",
            {"status": "success", "content": "page"},
            {"url": "https://page.test/a"},
        ),
        (
            "decodo",
            "scrape",
            "/v1/scrape",
            {"results": [{"task_id": "1", "status_code": 200, "content": "page"}]},
            {"url": "https://page.test/a", "markdown": True},
        ),
    ],
)
async def test_fetch_bindings_send_one_request_to_the_selected_endpoint(
    name: str, operation: str, path: str, payload: object, body: dict[str, object]
) -> None:
    import json

    import httpx

    from agent_search_gateway.contracts.execution import URLFetchProvider
    from agent_search_gateway.credentials.retry import RetryPolicy
    from agent_search_gateway.observability import SecretValue
    from agent_search_gateway.providers.http import HttpExecutor
    from agent_search_gateway.providers.native.registry import builtin_definitions
    from agent_search_gateway.url_normalization import normalize_url
    from tests.support.http import recording_response_transport

    binding = builtin_definitions()[name].endpoints[operation].bindings["fetch"]
    transport, requests = recording_response_transport(200, json.dumps(payload).encode())
    async with httpx.AsyncClient(transport=transport) as client:
        member = binding.factory(
            name=name,
            api_url="https://api.test",
            secret=SecretValue("fixture"),
            http_executor=HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name=name),
        )
        assert isinstance(member, URLFetchProvider)
        candidate = await member.fetch(normalize_url("https://page.test/a"))
    assert candidate == URLFetchCandidate("page", "page")
    [request] = requests
    assert request.method == "POST" and str(request.url) == "https://api.test" + path
    assert json.loads(request.content) == body


@pytest.mark.parametrize(
    "name",
    [
        "scrape_do",
        "scraperapi",
        "scrapingant",
        "scrapingdog",
        "scrapegraphai",
        "serpapi",
        "jina",
        "context_dev",
        "doubao",
        "keenable",
        "langsearch",
        "nimble",
        "open_websearch",
        "yuanbao",
    ],
)
async def test_web_endpoint_requests_match_fixtures(name: str) -> None:
    import httpx

    from agent_search_gateway.contracts.execution import KeywordSearchProvider, URLFetchProvider
    from agent_search_gateway.contracts.inputs import SearchInputs, prefer_question
    from agent_search_gateway.contracts.options import OptionError, prepare_options
    from agent_search_gateway.credentials.retry import RetryPolicy
    from agent_search_gateway.observability import SecretValue
    from agent_search_gateway.providers.http import HttpExecutor
    from agent_search_gateway.providers.native.registry import builtin_definitions
    from agent_search_gateway.url_normalization import normalize_url
    from tests.support.endpoint_cases import ENDPOINT_CASES
    from tests.support.http import recording_response_transport
    from tests.support.provider_option_cases import CASES
    from tests.support.search_input_cases import FIXTURES, assert_request

    catalog = builtin_definitions()
    assert name in catalog
    provider = catalog[name]
    anonymous = name in {"jina", "open_websearch"}
    optional_url = name in {"doubao", "keenable", "open_websearch", "yuanbao"}
    assert provider.authentication == ("none" if anonymous else "required")
    assert provider.contact == "none"
    assert provider.allowed_config_keys == {"api_url"}
    assert provider.required_config_keys == (set() if optional_url else {"api_url"})
    assert provider.credential_option_keys == {"api_url"}
    assert {
        operation: (endpoint.default_interface, tuple(endpoint.bindings))
        for operation, endpoint in provider.endpoints.items()
    } == {
        case.endpoint: (case.default_interface, case.interfaces)
        for case in ENDPOINT_CASES
        if case.provider == name
    }

    for operation, endpoint in provider.endpoints.items():
        binding = endpoint.bindings[endpoint.default_interface]
        assert binding.policy is not None and binding.supports_url is None
        search = endpoint.default_interface == "web"
        case = CASES[name, operation, endpoint.default_interface]
        transport, requests = recording_response_transport(
            200, case.response_bytes(FIXTURES / name)
        )
        async with httpx.AsyncClient(transport=transport) as client:
            credentials = {} if anonymous else {"secret": SecretValue("PRIVATE_AUTH")}
            member = binding.factory(
                name=name,
                api_url=case.api_url,
                http_executor=HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name=name),
                **credentials,
            )
            error = "Restricted" if name == "serpapi" else "Protected"
            with pytest.raises(OptionError, match=error):
                prepare_options(binding.policy, {}, case.protected)
            if name == "serpapi":
                with pytest.raises(OptionError, match="Protected"):
                    prepare_options(binding.policy, {"engine": "other"}, {})
            assert not requests
            options = prepare_options(binding.policy, {}, {})
            if search:
                assert binding.result_type is KeywordSearchHit
                assert binding.bind_search is prefer_question
                assert isinstance(member, KeywordSearchProvider)
                assert not isinstance(member, URLFetchProvider)
                inputs = SearchInputs("other", case.target)
                bound = binding.bind_search(inputs, options, binding.policy)
                assert bound is not None and bound.query == case.target
                assert (
                    await member.search(bound.query, effective_options=bound.options) == case.result
                )
            else:
                assert binding.result_type is URLFetchCandidate and binding.bind_search is None
                assert isinstance(member, URLFetchProvider)
                assert not isinstance(member, KeywordSearchProvider)
                target = normalize_url(case.target)
                assert await member.fetch(target, effective_options=options) == case.result
        [request] = requests
        assert_request(request, case, case.baseline)


def test_native_bindings_match_handwritten_inventory_and_wire_cases() -> None:
    from collections import Counter

    from agent_search_gateway.providers.native.registry import builtin_definitions
    from tests.support.endpoint_cases import BINDING_KEYS, ENDPOINT_CASES
    from tests.support.provider_option_cases import CASES

    catalog = builtin_definitions()
    assert len(catalog) == 40
    assert (
        len({(case.provider, case.endpoint) for case in ENDPOINT_CASES})
        == len(ENDPOINT_CASES)
        == 65
    )
    assert len(set(BINDING_KEYS)) == len(BINDING_KEYS) == 68
    assert Counter(interface for _, _, interface in BINDING_KEYS) == {
        "web": 32,
        "academic": 9,
        "fetch": 26,
        "resolve": 1,
    }
    registered = {
        (name, operation, interface)
        for name, provider in catalog.items()
        for operation, endpoint in provider.endpoints.items()
        for interface in endpoint.bindings
    }
    assert set(BINDING_KEYS) == registered == set(CASES)
    for case in ENDPOINT_CASES:
        endpoint = catalog[case.provider].endpoints[case.endpoint]
        assert endpoint.default_interface == case.default_interface
        assert set(endpoint.bindings) == set(case.interfaces)
