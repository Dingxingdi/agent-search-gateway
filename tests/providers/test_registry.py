import pytest

from agent_search_gateway.contracts.instances import ProviderCapabilities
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
from agent_search_gateway.providers.defaults import build_default_registry
from agent_search_gateway.providers.registry import ProviderRegistry, WebProviderRegistration
from agent_search_gateway.providers.web.apify import ApifyAdapter
from agent_search_gateway.providers.web.baiduqianfan import BaiduQianfanAdapter
from agent_search_gateway.providers.web.brightdata import BrightDataAdapter
from agent_search_gateway.providers.web.context_dev import ContextDevAdapter
from agent_search_gateway.providers.web.decodo import DecodoAdapter
from agent_search_gateway.providers.web.doubao import DoubaoAdapter
from agent_search_gateway.providers.web.jina import JinaReaderAdapter
from agent_search_gateway.providers.web.keenable import KeenableAdapter
from agent_search_gateway.providers.web.langsearch import LangSearchAdapter
from agent_search_gateway.providers.web.nimble import NimbleAdapter
from agent_search_gateway.providers.web.open_websearch import OpenWebSearchAdapter
from agent_search_gateway.providers.web.scrape_do import ScrapeDoAdapter
from agent_search_gateway.providers.web.scrapegraphai import ScrapeGraphAIAdapter
from agent_search_gateway.providers.web.scraperapi import ScraperAPIAdapter
from agent_search_gateway.providers.web.scrapingant import ScrapingAntAdapter
from agent_search_gateway.providers.web.scrapingdog import ScrapingDogAdapter
from agent_search_gateway.providers.web.serpapi import SerpApiAdapter
from agent_search_gateway.providers.web.valyu import ValyuAdapter
from agent_search_gateway.providers.web.youcom import YouComAdapter
from agent_search_gateway.providers.web.yuanbao import YuanbaoAdapter
from agent_search_gateway.providers.web.zenrows import ZenRowsAdapter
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

    from agent_search_gateway.providers.web.deepseek import DeepSeekAdapter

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
    from agent_search_gateway.providers.web.alphaxiv import AlphaXivFetchAdapter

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
    from agent_search_gateway.providers.web.epochal import EpochalAdapter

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
