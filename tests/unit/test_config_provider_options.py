import tomllib
from datetime import date
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.config import (
    load_toml,
    resolve_academic_provider_config,
    resolve_config,
    resolve_oa_resolver_config,
    resolve_web_provider_config,
)
from agent_search_gateway.daemon import ForegroundDaemon
from agent_search_gateway.doctor import run_doctor
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.models import RetryPolicy
from agent_search_gateway.paths import RuntimePaths
from agent_search_gateway.provider_options import (
    NativeOptions,
    OperationPolicy,
    OptionError,
    prepare_options,
)
from agent_search_gateway.providers.academic.arxiv import ArxivProvider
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
from agent_search_gateway.providers.contracts import ProviderCapabilities
from agent_search_gateway.providers.defaults import build_default_registry
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.registry import ProviderRegistry, WebProviderRegistration
from agent_search_gateway.runtime import Runtime
from tests.support.response_decoding import wire_decode_counts


async def test_migrated_arxiv_sorting_preserves_compiled_query() -> None:
    # The v7.2.0 request for query_fields=["abs"] and the three provider-level options.
    expected = [
        ("search_query", '(abs:"graph neural networks") AND (abs:molecular)'),
        ("max_results", "8"),
        ("sortBy", "submittedDate"),
        ("sortOrder", "ascending"),
    ]
    data = tomllib.loads("""
        [academic_providers.arxiv]
        enabled = true
        query_fields = ["abs"]
        [academic_providers.arxiv.extra_body.search]
        max_results = 8
        sortBy = "submittedDate"
        sortOrder = "ascending"
        [[academic_providers.arxiv.credentials]]
        api_url = "https://arxiv.test/api/query"
    """)
    registry = build_default_academic_registry()
    [source] = resolve_academic_provider_config(data, registry, {}).providers
    [credential] = source.credentials
    assert credential.options == {
        "api_url": "https://arxiv.test/api/query",
        "query_fields": ("abs",),
    }
    registration = registry.require("arxiv")
    options = prepare_options(
        registration.operation_policies["search"], source.extra_body["search"], {}
    )
    fixture = Path(__file__).parents[1] / "fixtures/providers/academic/arxiv/search.xml"
    response = httpx.Response(200, content=fixture.read_bytes())
    transport = httpx.MockTransport(lambda request: response)
    async with httpx.AsyncClient(transport=transport) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="arxiv")
        provider = registration.factory(executor=executor, **credential.options)
        assert isinstance(provider, ArxivProvider)
        with wire_decode_counts(response) as counts:
            hits = await provider.search(
                '"graph neural networks" molecular', effective_options=options
            )

    request = response.request
    assert request.method == "GET"
    assert request.url.copy_with(query=None) == "https://arxiv.test/api/query"
    assert request.url.params.multi_items() == expected
    assert counts == [1]
    assert [(hit.source_id, hit.title) for hit in hits] == [("2401.12345", "Example arXiv Paper")]


def test_disabled_supported_operation_validates_without_credentials() -> None:
    config = {"extra_body": {"fetch": {"format": "markdown"}}}
    group = resolve_web_provider_config(
        {"web_providers": {"tavily": config}}, build_default_registry(), {}
    )
    assert group.providers[0].extra_body == {"fetch": {"format": "markdown"}}
    assert group.providers[0].credentials == ()


@pytest.mark.parametrize(
    ("name", "table"),
    [
        ("unknown", {"credentials": [{"extra_body": {}}]}),
        ("unknown", {"enable_search": True}),
        ("unknown", {"extra_body": {}}),
        ("tavily", {"credentials": [{"extra_body": {"search": {}}}]}),
        ("tavily", {"extra_body": 1}),
        ("tavily", {"extra_body": {"private-marker": {}}}),
        ("tavily", {"extra_body": {"search": []}}),
        ("tavily", {"extra_body": {"search": {"query": "private-marker"}}}),
        ("tavily", {"extra_body": {"fetch": {"url": "private-marker"}}}),
        ("tavily", {"extra_body": {"search": {"private-marker": date(2026, 1, 2)}}}),
    ],
)
def test_web_scope_and_shape_fail_safely(name: str, table: dict[str, object]) -> None:
    with pytest.raises(ConfigFailure) as caught:
        resolve_web_provider_config({"web_providers": {name: table}}, build_default_registry(), {})
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert "private-marker" not in repr(caught.value)


def test_no_policy_and_unregistered_disabled_web_providers() -> None:
    registry = ProviderRegistry()
    registry.register(
        WebProviderRegistration("custom", ProviderCapabilities(True, False), object, frozenset())
    )
    for name in ("custom", "unknown"):
        group = resolve_web_provider_config({"web_providers": {name: {}}}, registry, {})
        assert group.providers[0].extra_body == {}
        with pytest.raises(ConfigFailure, match="extra_body"):
            resolve_web_provider_config(
                {"web_providers": {name: {"extra_body": {"search": {}}}}}, registry, {}
            )


@pytest.mark.parametrize("extra", [{}, {"extra_body": {"search": {}}}])
def test_enabled_academic_search_requires_configured_default(extra: dict[str, object]) -> None:
    registry = AcademicProviderRegistry()
    policy = OperationPolicy(required_defaults=("difficulty",))
    registry.register(
        AcademicProviderRegistration("custom", object, operation_policies={"search": policy})
    )
    disabled = {"academic_providers": {"custom": extra}}
    assert not resolve_academic_provider_config(disabled, registry, {}).providers[0].enabled
    active = {"enabled": True, "credentials": [{}], **extra}
    with pytest.raises(
        ConfigFailure, match=r"academic_providers\.custom\.extra_body\.search\.difficulty"
    ) as caught:
        resolve_academic_provider_config({"academic_providers": {"custom": active}}, registry, {})
    assert caught.value.code is ErrorCode.CONFIG_ERROR


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(
    "fields",
    [
        {"difficulty": True},
        {"difficulty": 0},
        {"difficulty": 11},
        {"difficulty": 5, "prioritize": "recent"},
        {"difficulty": 5, "published_before": "2025-02-29"},
        {"difficulty": 5, "published_after": "2025-03-01", "published_before": "2025-02-28"},
        {"difficulty": 5, "keywords": []},
    ],
)
def test_invalid_discovery_settings_fail_before_activation(
    fields: dict[str, object], enabled: bool
) -> None:
    table = {"enabled": enabled, "extra_body": {"search": fields}}
    with pytest.raises(ConfigFailure, match=r"academic_providers\.alphaxiv\.extra_body\.search"):
        resolve_academic_provider_config(
            {"academic_providers": {"alphaxiv": table}}, build_default_academic_registry(), {}
        )


@pytest.mark.parametrize(
    "name, table",
    [
        ("alphaxiv", {"enable_search": True}),
        ("alphaxiv", {"extra_body": {"fetch": {"fullText": True}}}),
        ("epochal", {"extra_body": {"fetch": {"max_characters": False}}}),
        ("epochal", {"extra_body": {"search": {"include_text": False}}}),
        ("epochal", {"extra_body": {"search": {"num_results": 21}}}),
    ],
)
def test_new_web_settings_validate_before_credentials(name: str, table: dict[str, object]) -> None:
    with pytest.raises(ConfigFailure) as caught:
        resolve_web_provider_config({"web_providers": {name: table}}, build_default_registry(), {})
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert name in caught.value.message


@pytest.mark.parametrize(
    "name, operation",
    [("alphaxiv", "search"), ("alphaxiv", "fetch"), ("epochal", "search"), ("epochal", "fetch")],
)
def test_new_providers_require_https_for_every_active_credential(name: str, operation: str) -> None:
    env = {"TEST_KEY": "private-marker"}
    first = {"api_key_env": "TEST_KEY", "api_url": "https://custom.test/prefix"}
    second = {**first, "api_url": "http://other.test/private-marker"}
    members = [first, second]

    def resolve() -> None:
        if name == "alphaxiv" and operation == "search":
            academic = {
                "enabled": True,
                "extra_body": {"search": {"difficulty": 3}},
                "credentials": members,
            }
            resolve_academic_provider_config(
                {"academic_providers": {name: academic}}, build_default_academic_registry(), env
            )
        else:
            web = {f"enable_{operation}": True, "credentials": members}
            resolve_web_provider_config(
                {"web_providers": {name: web}}, build_default_registry(), env
            )

    with pytest.raises(ConfigFailure, match=r"credentials\[1\].*HTTPS") as caught:
        resolve()
    assert "private-marker" not in repr(caught.value)
    second["api_url"] = "https://other.test/custom"
    resolve()


def test_academic_and_oa_keep_native_fields_out_of_credentials() -> None:
    academic = AcademicProviderRegistry()
    oa = OAResolverRegistry()
    policy = OperationPolicy(protected=(("core",),))
    academic.register(
        AcademicProviderRegistration("custom", object, operation_policies={"search": policy})
    )
    oa.register(OAResolverRegistration("custom", object, operation_policies={"resolve": policy}))
    base = {"enabled": True, "credentials": [{}]}
    values = {"limit": 5, "filter": ["private-marker"]}
    data = {
        "academic_providers": {"custom": {**base, "extra_body": {"search": values}}},
        "oa_resolvers": {"custom": {**base, "extra_body": {"resolve": values}}},
    }
    source = resolve_academic_provider_config(data, academic, {}).providers[0]
    resolver = resolve_oa_resolver_config(data, oa, {})
    assert resolver is not None
    assert source.extra_body == {"search": values}
    assert resolver.extra_body == {"resolve": values}
    for provider in (source, resolver):
        assert provider.options == provider.credentials[0].options == {}
        assert "private-marker" not in repr(provider)
    with pytest.raises(ConfigFailure, match="extra_body"):
        resolve_academic_provider_config(
            {"academic_providers": {"custom": {"extra_body": {"resolve": {}}}}}, academic, {}
        )
    with pytest.raises(ConfigFailure, match="extra_body.resolve"):
        resolve_oa_resolver_config(
            {"oa_resolvers": {"custom": {"extra_body": {"resolve": {"core": "x"}}}}}, oa, {}
        )


@pytest.mark.parametrize(
    "bad_toml",
    [b"private-marker = [\xff", b"x = { private-marker = 1, private-marker = 2 }"],
)
async def test_toml_errors_do_not_retain_source(tmp_path: Path, bad_toml: bytes) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_bytes(bad_toml)
    with pytest.raises(ConfigFailure) as caught:
        load_toml(paths.config_file)
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert "private-marker" not in repr(caught.value)
    assert caught.value.__context__ is None
    report = await run_doctor(paths, environ={})
    assert report.exit_code == 1
    assert "private-marker" not in repr(report)
    assert any("directory is creatable" in check.message for check in report.checks)


def test_parallel_legacy_mode_names_the_new_path() -> None:
    with pytest.raises(ConfigFailure) as caught:
        resolve_web_provider_config(
            {"web_providers": {"parallel": {"mode": "private-marker"}}},
            build_default_registry(),
            {},
        )
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert caught.value.message == (
        "web_providers.parallel.mode was removed. "
        "Move it to web_providers.parallel.extra_body.search.mode."
    )


def test_migrations_precede_other_errors_even_when_disabled() -> None:
    policy = OperationPolicy(removed_config_keys={"legacy": "settings.new"})
    registry = ProviderRegistry()
    registry.register(
        WebProviderRegistration(
            "custom",
            ProviderCapabilities(True, False),
            object,
            frozenset(),
            operation_policies={"search": policy},
        )
    )
    table = {"other": 1, "legacy": "private-marker", "extra_body": {"unsupported": {}}}
    with pytest.raises(ConfigFailure) as caught:
        resolve_web_provider_config({"web_providers": {"custom": table}}, registry, {})
    assert caught.value.message == (
        "web_providers.custom.legacy was removed. "
        "Move it to web_providers.custom.extra_body.search.settings.new."
    )


def test_registered_policy_cannot_expand_capabilities() -> None:
    registry = ProviderRegistry()
    registry.register(
        WebProviderRegistration(
            "custom",
            ProviderCapabilities(True, False),
            object,
            frozenset(),
            operation_policies={"fetch": OperationPolicy()},
        )
    )
    with pytest.raises(ConfigFailure, match="extra_body"):
        resolve_web_provider_config(
            {"web_providers": {"custom": {"extra_body": {"fetch": {}}}}}, registry, {}
        )


def test_query_defaults_cannot_override_another_members_endpoint() -> None:
    config = {
        "enable_search": True,
        "credentials": [
            {
                "api_key_env": "A",
                "search_api_url": "https://a.test/search",
                "fetch_api_url": "https://a.test/fetch",
            },
            {
                "api_key_env": "B",
                "search_api_url": "https://b.test/search?ten%61nt=bound",
                "fetch_api_url": "https://b.test/fetch",
            },
        ],
        "extra_body": {"search": {"tenant": "private-value"}},
    }
    with pytest.raises(ConfigFailure, match="web_providers.tinyfish.extra_body.search") as error:
        resolve_web_provider_config(
            {"web_providers": {"tinyfish": config}}, build_default_registry(), {"A": "a", "B": "b"}
        )
    assert "tenant" not in str(error.value)
    assert "private-value" not in str(error.value)
    assert "bound" not in str(error.value)


@pytest.mark.parametrize(
    ("name", "operation", "fields"),
    [
        ("brave", "search", {"tenant": 1}),
        ("scrape_do", "fetch", {"tenant": 1}),
        ("zhihu", "search", {"global_search": {"tenant": 1}}),
        ("zhihu", "search", {"zhihu_search": {"tenant": 1}}),
        ("keenable", "fetch", {"tenant": 1}),
    ],
)
def test_query_protection_is_scoped_to_the_wire_destination(
    name: str, operation: str, fields: NativeOptions
) -> None:
    entry = {
        f"enable_{operation}": True,
        "credentials": [{"api_url": "https://a.test/root?tenant=one", "api_key_env": "A"}],
        "extra_body": {operation: fields},
    }
    with pytest.raises(ConfigFailure, match=f"web_providers.{name}.extra_body.{operation}"):
        resolve_web_provider_config(
            {"web_providers": {name: entry}}, build_default_registry(), {"A": "test"}
        )


def test_oversized_query_defaults_are_configuration_errors() -> None:
    data = {"web_providers": {"brave": {"extra_body": {"search": {"filter": "雪" * 7300}}}}}
    with pytest.raises(ConfigFailure, match="web_providers.brave.extra_body.search"):
        resolve_web_provider_config(data, build_default_registry(), {})


def test_academic_and_oa_defaults_respect_endpoint_queries() -> None:
    endpoint = {"api_url": "https://a.test/root?tenant=one"}
    settings = {
        "enabled": True,
        "credentials": [endpoint],
        "extra_body": {"search": {"tenant": 1}},
    }
    with pytest.raises(ConfigFailure, match="academic_providers.arxiv.extra_body.search"):
        resolve_academic_provider_config(
            {"academic_providers": {"arxiv": settings}}, build_default_academic_registry(), {}
        )
    resolver = {
        "enabled": True,
        "credentials": [{**endpoint, "contact_email_env": "CONTACT"}],
        "extra_body": {"resolve": {"tenant": 1}},
    }
    with pytest.raises(ConfigFailure, match="oa_resolvers.unpaywall.extra_body.resolve"):
        resolve_oa_resolver_config(
            {"oa_resolvers": {"unpaywall": resolver}},
            build_default_oa_resolver_registry(),
            {"CONTACT": "someone@example.test"},
        )


def test_validate_options_against_all_eligible_credential_transports() -> None:
    seen: list[str] = []

    def validate(fields: NativeOptions, kind: str) -> None:
        seen.append(kind)
        if kind == "guest" and "feature" in fields:
            raise OptionError("Unsupported feature")

    registry = ProviderRegistry()
    registry.register(
        WebProviderRegistration(
            "custom",
            ProviderCapabilities(True, False),
            object,
            frozenset(),
            requires_api_key=False,
            supports_optional_api_key=True,
            operation_policies={"search": OperationPolicy(validate_transport=validate)},
            transport_kind=lambda settings, authenticated: "paid" if authenticated else "guest",
        )
    )
    table = {
        "enable_search": True,
        "credentials": [{"api_key_env": "KEY"}, {}],
        "extra_body": {"search": {"feature": "private-marker"}},
    }
    with pytest.raises(ConfigFailure, match="web_providers.custom.extra_body.search"):
        resolve_web_provider_config({"web_providers": {"custom": table}}, registry, {"KEY": "k"})
    assert seen == ["paid", "guest"]


_ZENROWS_CONFIG = """\
[llm_providers.chat]
protocol = "openai"
api_endpoint = "chat_completions"
credentials = [{{ api_url = "https://chat.test", api_key_env = "KEY" }}]
[fetch_llm]
providers = [{{ provider = "chat", model = "test" }}]
[web_providers.zenrows]
enable_search = true
enable_fetch = true
[[web_providers.zenrows.credentials]]
api_url = "https://first.test"
api_key_env = "KEY"
[[web_providers.zenrows.credentials]]
api_url = "https://second.test?tenant=private-marker&{query}"
api_key_env = "KEY"
[web_providers.zenrows.extra_body.{operation}]
{fields}
"""


@pytest.mark.parametrize(
    "query", ["mode=auto&js_render=", "premium_proxy&mo%64e=auto", "mode=bad&mode=auto", "mode"]
)
def test_zenrows_invalid_fixed_query_needs_no_native_fields(query: str) -> None:
    source = _ZENROWS_CONFIG.format(query=query, operation="search", fields="")
    with pytest.raises(ConfigFailure) as invalid:
        resolve_config(tomllib.loads(source), build_default_registry(), {"KEY": "synthetic"})
    assert invalid.value.message == (
        "Invalid provider options at web_providers.zenrows.extra_body.search"
    )


@pytest.mark.parametrize(
    ("source", "path"),
    [
        (
            '[web_providers.tavily.extra_body.search]\nquery = "private-marker"\n',
            "web_providers.tavily.extra_body.search",
        ),
        *[
            (
                _ZENROWS_CONFIG.format(operation=operation, query=query, fields=fields),
                f"web_providers.zenrows.extra_body.{operation}",
            )
            for operation in ("search", "fetch")
            for query, fields in (
                ("js%5Frender=false", 'mode = "auto"'),
                ("mo%64e=auto", "premium_proxy = false"),
                ("premium_proxy=", "premium_proxy = true"),
            )
        ],
    ],
    ids=[
        "tavily",
        "search-auto",
        "search-manual",
        "search-bound",
        "fetch-auto",
        "fetch-manual",
        "fetch-bound",
    ],
)
async def test_invalid_defaults_stop_doctor_and_start_before_assembly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, path: str
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(source)
    environ = {"KEY": "synthetic"}
    with pytest.raises(ConfigFailure) as invalid:
        resolve_config(tomllib.loads(source), build_default_registry(), environ)
    assert invalid.value.message == f"Invalid provider options at {path}"
    assert "private-marker" not in repr(invalid.value.__context__)

    def unexpected_build(*args: object, **kwargs: object) -> None:
        pytest.fail("Runtime assembly must not start")

    monkeypatch.setattr(Runtime, "build", unexpected_build)
    doctor = await run_doctor(paths, environ=environ)
    assert doctor.exit_code == 1
    assert path in doctor.checks[0].message
    assert "private-marker" not in repr(doctor)
    assert any("directory is creatable" in check.message for check in doctor.checks)
    with pytest.raises(ConfigFailure) as startup:
        await ForegroundDaemon(paths, environ=environ).start()
    assert startup.value.message == invalid.value.message
    assert not paths.socket_file.exists()
