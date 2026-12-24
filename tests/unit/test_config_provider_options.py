import tomllib
from datetime import date
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.config import (
    load_toml,
    resolve_config,
)
from agent_search_gateway.contracts.instances import ProviderCapabilities
from agent_search_gateway.contracts.options import (
    NativeOptions,
    OperationPolicy,
    OptionError,
    prepare_options,
)
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.doctor import run_doctor
from agent_search_gateway.errors import ConfigFailure, ErrorCode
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
from agent_search_gateway.providers.defaults import build_default_registry
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.arxiv.query import ArxivProvider
from agent_search_gateway.providers.registry import ProviderRegistry, WebProviderRegistration
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from tests.support.instance_config import native
from tests.support.native_config import resolve_with_postprocessor
from tests.support.response_decoding import wire_decode_counts


def test_native_declaration_owns_each_default_tree() -> None:
    source = {"settings": {"tags": ["first"]}}
    (instance,) = native("tavily", "search", extra_body=source).instances
    source["settings"]["tags"].append("changed")
    settings = instance.defaults["settings"]
    assert isinstance(settings, dict)
    settings["tags"].append("changed")
    assert instance.defaults == {"settings": {"tags": ["first"]}}


@pytest.mark.parametrize(
    ("provider", "endpoint", "body"),
    [
        ("tavily", "search", {"query": "private"}),
        ("tavily", "search", {"search": {"nested": "private"}}),
        ("tavily", "search", {"nested": {"api_key_env": "private"}}),
        ("tavily", "search", []),
        ("zhihu", "global_search", {"zhihu_search": {}}),
        ("baiduqianfan", "web_search", {"agentic_search": {}}),
    ],
)
def test_native_declaration_checks_disabled_options(
    provider: str, endpoint: str, body: object
) -> None:
    with pytest.raises(ConfigFailure) as caught:
        native(provider, endpoint, extra_body=body)
    assert f"providers.{provider}.{endpoint}[0].extra_body" in str(caught.value)
    assert "private" not in str(caught.value)


async def test_migrated_arxiv_sorting_preserves_compiled_query() -> None:
    # The v7.2.0 request for query_fields=["abs"] and the three provider-level options.
    expected = [
        ("search_query", '(abs:"graph neural networks") AND (abs:molecular)'),
        ("max_results", "8"),
        ("sortBy", "submittedDate"),
        ("sortOrder", "ascending"),
    ]
    data = tomllib.loads("""
        [providers.arxiv]
        academic.enabled = true
        query_fields = ["abs"]
        [providers.arxiv.academic.extra_body]
        max_results = 8
        sortBy = "submittedDate"
        sortOrder = "ascending"
        [[providers.arxiv.credentials]]
        api_url = "https://arxiv.test/api/query"
    """)
    registry = build_default_academic_registry()
    [source, _] = resolve_with_postprocessor(data, {}, academic_registry=registry).providers
    [credential] = source.credentials
    assert credential.options == {
        "api_url": "https://arxiv.test/api/query",
        "query_fields": ("abs",),
    }
    registration = registry.require("arxiv")
    options = prepare_options(
        registration.operation_policies["search"], source.interfaces["academic"].extra_body, {}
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
    config = {"fetch": {"extra_body": {"format": "markdown"}}}
    group = resolve_with_postprocessor({"providers": {"tavily": config}}, {})
    assert not group.providers[0].interfaces and not group.providers[0].active
    assert group.providers[0].credentials == ()


@pytest.mark.parametrize(
    ("name", "table"),
    [
        ("unknown", {"credentials": [{"extra_body": {}}]}),
        ("unknown", {"web": {"enabled": True}}),
        ("unknown", {"extra_body": {}}),
        ("tavily", {"credentials": [{"extra_body": {}}]}),
        ("tavily", {"web": {"extra_body": 1}}),
        ("tavily", {"web": {"private-marker": {}}}),
        ("tavily", {"web": {"extra_body": []}}),
        ("tavily", {"web": {"extra_body": {"query": "private-marker"}}}),
        ("tavily", {"fetch": {"extra_body": {"url": "private-marker"}}}),
        ("tavily", {"web": {"extra_body": {"private-marker": date(2026, 1, 2)}}}),
    ],
)
def test_web_scope_and_shape_fail_safely(name: str, table: dict[str, object]) -> None:
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor({"providers": {name: table}}, {})
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert "private-marker" not in repr(caught.value)


def test_no_policy_and_unregistered_disabled_providers() -> None:
    registry = ProviderRegistry()
    registry.register(
        WebProviderRegistration("custom", ProviderCapabilities(True, False), object, frozenset())
    )
    group = resolve_with_postprocessor({"providers": {"custom": {}}}, {}, registry=registry)
    assert not group.providers[0].interfaces
    with pytest.raises(ConfigFailure, match="custom.web.extra_body"):
        resolve_with_postprocessor(
            {"providers": {"custom": {"web": {"extra_body": {}}}}}, {}, registry=registry
        )
    tables: tuple[dict[str, object], ...] = ({}, {"web": {"extra_body": {}}})
    for table in tables:
        with pytest.raises(ConfigFailure, match="providers.unknown.type"):
            resolve_with_postprocessor({"providers": {"unknown": table}}, {}, registry=registry)


@pytest.mark.parametrize("extra", [{}, {"extra_body": {}}])
def test_enabled_academic_search_requires_configured_default(extra: dict[str, object]) -> None:
    registry = AcademicProviderRegistry()
    policy = OperationPolicy(required_defaults=("difficulty",))
    registry.register(
        AcademicProviderRegistration("custom", object, operation_policies={"search": policy})
    )
    disabled = {"providers": {"custom": {"academic": extra}}}
    assert (
        not resolve_with_postprocessor(disabled, {}, academic_registry=registry).providers[0].active
    )
    active = {"academic": {"enabled": True, **extra}, "credentials": [{}]}
    with pytest.raises(
        ConfigFailure, match=r"providers\.custom\.academic\.extra_body\.difficulty"
    ) as caught:
        resolve_with_postprocessor(
            {"providers": {"custom": active}}, {}, academic_registry=registry
        )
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
    table = {"academic": {"enabled": enabled, "extra_body": fields}}
    with pytest.raises(ConfigFailure, match=r"providers\.alphaxiv\.academic\.extra_body"):
        resolve_with_postprocessor(
            {"providers": {"alphaxiv": table}},
            {},
            academic_registry=build_default_academic_registry(),
        )


@pytest.mark.parametrize(
    "name, table",
    [
        ("alphaxiv", {"web": {"enabled": True}}),
        ("alphaxiv", {"fetch": {"extra_body": {"fullText": True}}}),
        ("epochal", {"fetch": {"extra_body": {"max_characters": False}}}),
        ("epochal", {"web": {"extra_body": {"include_text": False}}}),
        ("epochal", {"web": {"extra_body": {"num_results": 21}}}),
    ],
)
def test_new_web_settings_validate_before_credentials(name: str, table: dict[str, object]) -> None:
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor({"providers": {name: table}}, {})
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
                "academic": {"enabled": True, "extra_body": {"difficulty": 3}},
                "credentials": members,
            }
            resolve_with_postprocessor(
                {"providers": {name: academic}},
                env,
                academic_registry=build_default_academic_registry(),
            )
        else:
            web = {
                "web" if operation == "search" else "fetch": {"enabled": True},
                "credentials": members,
            }
            resolve_with_postprocessor({"providers": {name: web}}, env)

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
    values = {"limit": 5, "filter": ["private-marker"]}
    table = {
        "credentials": [{}],
        "academic": {"enabled": True, "extra_body": values},
        "resolve": {"enabled": True, "extra_body": values},
    }
    data = {"providers": {"custom": table}}
    source, _ = resolve_with_postprocessor(
        data, {}, academic_registry=academic, oa_resolver_registry=oa
    ).providers
    assert source.interfaces["academic"].extra_body == values
    assert source.interfaces["resolve"].extra_body == values
    assert source.credentials[0].options == {}
    assert "private-marker" not in repr(source)
    with pytest.raises(ConfigFailure, match="providers.custom.resolve"):
        resolve_with_postprocessor(data, {}, academic_registry=academic)
    with pytest.raises(ConfigFailure, match="resolve.extra_body"):
        resolve_with_postprocessor(
            {"providers": {"custom": {"resolve": {"extra_body": {"core": "x"}}}}},
            {},
            oa_resolver_registry=oa,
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
        resolve_with_postprocessor({"providers": {"parallel": {"mode": "private-marker"}}}, {})
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert caught.value.message == (
        "providers.parallel.mode was removed. Move it to providers.parallel.web.extra_body.mode."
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
        resolve_with_postprocessor({"providers": {"custom": table}}, {}, registry=registry)
    assert caught.value.message == (
        "providers.custom.legacy was removed. "
        "Move it to providers.custom.web.extra_body.settings.new."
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
    with pytest.raises(ConfigFailure, match="custom.fetch is not supported"):
        resolve_with_postprocessor(
            {"providers": {"custom": {"fetch": {"extra_body": {}}}}}, {}, registry=registry
        )


def test_query_defaults_cannot_override_another_members_endpoint() -> None:
    config = {
        "web": {"enabled": True, "extra_body": {"tenant": "private-value"}},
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
    }
    with pytest.raises(ConfigFailure, match="providers.tinyfish.web.extra_body") as error:
        resolve_with_postprocessor({"providers": {"tinyfish": config}}, {"A": "a", "B": "b"})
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
    interface = "web" if operation == "search" else "fetch"
    entry = {
        interface: {"enabled": True, "extra_body": fields},
        "credentials": [{"api_url": "https://a.test/root?tenant=one", "api_key_env": "A"}],
    }
    with pytest.raises(ConfigFailure, match=f"providers.{name}.{interface}.extra_body"):
        resolve_with_postprocessor({"providers": {name: entry}}, {"A": "test"})


def test_oversized_query_defaults_are_configuration_errors() -> None:
    data = {"providers": {"brave": {"web": {"extra_body": {"filter": "雪" * 7300}}}}}
    with pytest.raises(ConfigFailure, match="providers.brave.web.extra_body"):
        resolve_with_postprocessor(data, {})


def test_academic_and_oa_defaults_respect_endpoint_queries() -> None:
    endpoint = {"api_url": "https://a.test/root?tenant=one"}
    settings = {
        "academic": {"enabled": True, "extra_body": {"tenant": 1}},
        "credentials": [endpoint],
    }
    with pytest.raises(ConfigFailure, match="providers.arxiv.academic.extra_body"):
        resolve_with_postprocessor(
            {"providers": {"arxiv": settings}},
            {},
            academic_registry=build_default_academic_registry(),
        )
    resolver = {
        "resolve": {"enabled": True, "extra_body": {"tenant": 1}},
        "credentials": [{**endpoint, "contact_email_env": "CONTACT"}],
    }
    with pytest.raises(ConfigFailure, match="providers.unpaywall.resolve.extra_body"):
        resolve_with_postprocessor(
            {"providers": {"unpaywall": resolver}},
            {"CONTACT": "someone@example.test"},
            oa_resolver_registry=build_default_oa_resolver_registry(),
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
        "web": {"enabled": True, "extra_body": {"feature": "private-marker"}},
        "credentials": [{"api_key_env": "KEY"}, {}],
    }
    with pytest.raises(ConfigFailure, match="providers.custom.web.extra_body"):
        resolve_with_postprocessor(
            {"providers": {"custom": table}}, {"KEY": "k"}, registry=registry
        )
    assert seen == ["paid", "guest"]


_ZENROWS_CONFIG = """\
[providers.chat]
type = "llm"
protocol = "openai"
api_endpoint = "chat_completions"
credentials = [{{ api_url = "https://chat.test", api_key_env = "KEY" }}]
[fetch_llm]
providers = [{{ provider = "chat", model = "test" }}]
[providers.zenrows]
web.enabled = true
fetch.enabled = true
[[providers.zenrows.credentials]]
api_url = "https://first.test"
api_key_env = "KEY"
[[providers.zenrows.credentials]]
api_url = "https://second.test?tenant=private-marker&{query}"
api_key_env = "KEY"
[providers.zenrows.{operation}.extra_body]
{fields}
"""


@pytest.mark.parametrize(
    "query", ["mode=auto&js_render=", "premium_proxy&mo%64e=auto", "mode=bad&mode=auto", "mode"]
)
def test_zenrows_invalid_fixed_query_needs_no_native_fields(query: str) -> None:
    source = _ZENROWS_CONFIG.format(query=query, operation="web", fields="")
    with pytest.raises(ConfigFailure) as invalid:
        resolve_config(tomllib.loads(source), build_default_registry(), {"KEY": "synthetic"})
    assert invalid.value.message == (
        "Invalid provider options at providers.zenrows.web.extra_body "
        "for providers.zenrows.credentials[1]"
    )


@pytest.mark.parametrize(
    ("source", "path"),
    [
        (
            '[providers.tavily.web.extra_body]\nquery = "private-marker"\n',
            "providers.tavily.web.extra_body",
        ),
        *[
            (
                _ZENROWS_CONFIG.format(operation=operation, query=query, fields=fields),
                f"providers.zenrows.{operation}.extra_body",
            )
            for operation in ("web", "fetch")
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
    suffix = " for providers.zenrows.credentials[1]" if "zenrows" in path else ""
    assert invalid.value.message == f"Invalid provider options at {path}{suffix}"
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


@pytest.mark.parametrize(
    ("name", "search", "fetch", "first", "second", "extra", "kinds"),
    [
        (
            "youcom",
            "search",
            "contents",
            {"api_key_env": "A"},
            {"api_url": "https://api.you.com/mcp/free"},
            {"mcp-method": "PRIVATE"},
            ("rest", "free_mcp"),
        ),
        (
            "deepseek",
            "search",
            "fetch",
            {"api_url": "https://direct.test", "api_key_env": "A"},
            {"api_url": "https://ai-gateway.vercel.sh", "api_key_env": "B"},
            {"custom": "PRIVATE"},
            ("native", "vercel"),
        ),
        (
            "zenrows",
            "scrape",
            "scrape",
            {"api_url": "https://direct.test", "api_key_env": "A"},
            {"api_url": "https://second.test?mode=auto", "api_key_env": "B"},
            {"js_render": True},
            ("plain", "automatic"),
        ),
    ],
)
def test_instance_transports_stay_indexed_by_member(
    name: str,
    search: str,
    fetch: str,
    first: dict[str, str],
    second: dict[str, str],
    extra: NativeOptions,
    kinds: tuple[str, ...],
) -> None:
    from tests.support.instance_config import connect

    fetch_row: NativeOptions = {"name": "body", "interface": "fetch", "enabled": True}
    rows: dict[str, list[NativeOptions]] = {search: [{"name": "query", "enabled": True}]}
    rows.setdefault(fetch, []).append(fetch_row)
    data = {"providers": {name: {**rows, "credentials": [first, second]}}}
    env = {"A": "PRIVATE", "B": "PRIVATE2"}
    (provider,) = connect(data, env)
    assert provider.transport_kinds == kinds
    assert len(provider.credentials) == 2
    fetch_row["extra_body"] = extra
    with pytest.raises(ConfigFailure) as failure:
        connect(data, env)
    assert f"{fetch}[{int(search == fetch)}].extra_body" in failure.value.message
    assert "credentials[1]" in failure.value.message
    assert "PRIVATE" not in failure.value.message
    assert failure.value.__context__ is None


def test_instance_query_keys_reserve_all_search_members_but_no_fetch_fields() -> None:
    from tests.support.instance_config import connect

    members = [
        {
            "api_key_env": "A",
            "search_api_url": f"https://one.test?{query}",
            "fetch_api_url": "https://fetch.test?other=sensitive",
        }
        for query in ("region=", "ten%61nt=sensitive")
    ]
    table = {
        "search": [{"name": "a", "enabled": True}, {"name": "b", "enabled": True}],
        "credentials": members,
    }
    (provider,) = connect({"providers": {"tinyfish": table}}, {"A": "PRIVATE"})
    for instance in provider.instances:
        policy = instance.policy
        assert policy is not None and policy.endpoint_query_keys == {"region", "tenant"}
        for key in ("region", "tenant"):
            with pytest.raises(OptionError):
                prepare_options(policy, {}, {key: "override"})
        assert prepare_options(policy, {}, {"other": True}).values == {"other": True}
    assert "sensitive" not in repr(provider) and "PRIVATE" not in repr(provider)


def test_instance_resolver_validates_defaults_with_each_contact() -> None:
    from tests.support.instance_config import connect

    table = {
        "doi": [{"enabled": True, "extra_body": {"custom": "value"}}],
        "credentials": [{"contact_email_env": "A"}, {"contact_email_env": "B"}],
    }
    data = {"providers": {"unpaywall": table}}
    env = {"A": "a@example.test", "B": "b@example.test"}
    (provider,) = connect(data, env)
    assert [c.contact_email.reveal() for c in provider.credentials if c.contact_email] == [
        env["A"],
        env["B"],
    ]
    env["B"] = "PRIVATE" * 10_000
    with pytest.raises(ConfigFailure) as failure:
        connect(data, env)
    assert "providers.unpaywall.doi[0].extra_body" in failure.value.message
    assert "credentials[1]" in failure.value.message
    assert "PRIVATE" not in failure.value.message
    assert failure.value.__context__ is None
